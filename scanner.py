"""Multi-source automated open-source & crypto bounty scanner.

Sources (live-verified 2026-12-30):
  1. GitHub GraphQL search (general bounty, Expensify/App, gem Bounty, USD/USDC bounty)
     + real PR merge-rate verification to sink zero-merge bait repos
  2. Opire public API (https://api.opire.dev/rewards) with live GitHub issue state verification
  3. Superteam Earn API + details endpoint (Solana USDC/USDG; code vs content classification)
  4. Cantina public API (EVM USDC competitions & live continuous bug bounties)
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import sys
from typing import Any
import urllib.error
import urllib.request

from bounty_lib import (
    BountyItem,
    detect_volume_gate,
    load_config,
    parse_reward,
    run_gh_json,
    save_json,
    score_bounty,
    update_seen_state,
)

BASE_DIR = Path(__file__).resolve().parent
STATE_PATH = BASE_DIR / "state" / "seen.json"
REPORTS_DIR = BASE_DIR / "reports"

ALLOWED_CANTINA_CURRENCIES = {"USDC", "USDT", "USDG", "DAI", "ETH", "SOL", "USD"}
CODE_SKILLS = {"frontend", "backend", "blockchain", "rust", "smart contracts", "fullstack", "security", "mobile"}
CONTENT_ONLY_SKILLS = {"content", "social media", "video", "writing", "operations", "marketing", "design", "other"}

GQL_SEARCH_TEMPLATE = """
query($q: String!, $n: Int!) {
  search(query: $q, type: ISSUE, first: $n) {
    issueCount
    nodes {
      ... on Issue {
        number
        title
        url
        state
        body
        createdAt
        updatedAt
        comments { totalCount }
        assignees(first: 1) { totalCount }
        repository {
          nameWithOwner
          stargazerCount
          isArchived
          pushedAt
          primaryLanguage { name }
        }
        labels(first: 10) {
          nodes { name }
        }
        timelineItems(itemTypes: [CROSS_REFERENCED_EVENT], first: 20) {
          nodes {
            ... on CrossReferencedEvent {
              source {
                ... on PullRequest {
                  state
                  number
                  url
                }
              }
            }
          }
        }
      }
    }
  }
}
"""


def _http_get_json(url: str, timeout: int = 10) -> Any:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "bounty-hunter/1.1 (read-only scanner)",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def _count_open_prs(node: dict[str, Any]) -> int:
    tl = node.get("timelineItems") or {}
    seen_pr_urls: set[str] = set()
    for ev in tl.get("nodes") or []:
        if not ev:
            continue
        src = ev.get("source") or {}
        if src.get("state") == "OPEN" and src.get("url"):
            seen_pr_urls.add(src["url"])
    return len(seen_pr_urls)


def _node_to_item(node: dict[str, Any], source: str, payout_rail: str) -> BountyItem | None:
    if not node or "repository" not in node or not node.get("url"):
        return None
    repo_info = node.get("repository") or {}
    repo_name = repo_info.get("nameWithOwner") or ""
    if not repo_name:
        return None

    labels = [
        lbl["name"]
        for lbl in ((node.get("labels") or {}).get("nodes") or [])
        if lbl and lbl.get("name")
    ]
    title = (node.get("title") or "").strip()
    body = (node.get("body") or "")[:1600]
    amount, currency = parse_reward(title, labels)
    if amount is None and currency == "UNKNOWN":
        amount, currency = parse_reward(body, labels)

    lang = ((repo_info.get("primaryLanguage") or {}).get("name")) or "Unknown"
    issue_num = node.get("number")
    return BountyItem(
        id=f"{source}:{repo_name}#{issue_num}",
        source=source,
        repo=repo_name,
        issue_number=issue_num,
        title=title,
        url=node["url"],
        amount_usd=amount,
        currency=currency,
        payout_rail=payout_rail,
        stars=int(repo_info.get("stargazerCount") or 0),
        language=lang,
        comments=int(((node.get("comments") or {}).get("totalCount")) or 0),
        open_prs=_count_open_prs(node),
        assignees=int(((node.get("assignees") or {}).get("totalCount")) or 0),
        created_at=str(node.get("createdAt") or ""),
        updated_at=str(node.get("updatedAt") or ""),
        labels=labels,
        state=(node.get("state") or "OPEN").lower(),
        is_archived=bool(repo_info.get("isArchived")),
        body_snippet=body[:600],
        category="code",
    )


def fetch_github_graphql(
    config: dict[str, Any],
    now: datetime,
    warnings: list[str],
) -> list[BountyItem]:
    lookback = int(config.get("lookback_days", 45))
    since = (now - timedelta(days=lookback)).strftime("%Y-%m-%d")
    per_query = int((config.get("scan_limits") or {}).get("github_per_query", 30))
    blacklist_clause = " ".join(f"-repo:{r}" for r in config.get("blacklisted_repos", []))
    gem = "\U0001f48e Bounty"

    queries: list[tuple[str, str, str, str]] = [
        (
            "gh_general",
            f"is:issue is:open label:bounty no:assignee created:>{since} {blacklist_clause} sort:created-desc".strip(),
            "github",
            "github_direct",
        ),
        (
            "expensify",
            'repo:Expensify/App is:issue is:open label:"Help Wanted" label:"External" sort:created-desc',
            "expensify",
            "expensify_upwork",
        ),
        (
            "gh_gem",
            f'is:issue is:open label:"{gem}" {blacklist_clause} sort:updated-desc'.strip(),
            "github",
            "github_direct",
        ),
        (
            "gh_cash",
            f'is:issue is:open label:bounty ("USDC" OR "USD") no:assignee created:>{since} {blacklist_clause} sort:updated-desc'.strip(),
            "github",
            "github_direct",
        ),
    ]

    by_url: dict[str, BountyItem] = {}
    for name, q, src, rail in queries:
        try:
            data = run_gh_json(
                [
                    "api",
                    "graphql",
                    "-f",
                    f"query={GQL_SEARCH_TEMPLATE}",
                    "-f",
                    f"q={q}",
                    "-F",
                    f"n={per_query}",
                ],
                timeout=35,
            )
            nodes = ((data.get("data") or {}).get("search") or {}).get("nodes") or []
            for node in nodes:
                item = _node_to_item(node, src, rail)
                if not item:
                    continue
                if item.url not in by_url or src == "expensify":
                    by_url[item.url] = item
        except Exception as exc:
            warnings.append(f"GitHub GraphQL query '{name}' failed: {exc}")

    return list(by_url.values())


def verify_github_repo_merges(
    items: list[BountyItem],
    config: dict[str, Any],
    warnings: list[str],
) -> None:
    """Check recent closed PR merge rate for top candidate GitHub repos to flag zero-merge bait repos."""
    max_repos = int((config.get("scan_limits") or {}).get("merge_check_max_repos", 10))
    min_stars = int(config.get("min_stars", 20))
    blacklisted = {r.lower() for r in config.get("blacklisted_repos", [])}

    # Prioritize repos with explicit stars & non-blacklisted github items.
    candidate_repos: list[str] = []
    seen_repos: set[str] = set()
    sorted_items = sorted(items, key=lambda x: (x.amount_usd or 0.0, x.stars), reverse=True)
    for it in sorted_items:
        if it.source != "github" or not it.repo or "/" not in it.repo:
            continue
        rl = it.repo.lower()
        if rl in blacklisted or rl in seen_repos or it.stars < min_stars:
            continue
        seen_repos.add(rl)
        candidate_repos.append(it.repo)
        if len(candidate_repos) >= max_repos:
            break

    zero_merge_repos: set[str] = set()
    for repo in candidate_repos:
        try:
            pulls = run_gh_json(["api", f"repos/{repo}/pulls?state=closed&per_page=10"], timeout=15)
            if not isinstance(pulls, list):
                continue
            closed_cnt = len(pulls)
            merged_cnt = sum(1 for p in pulls if isinstance(p, dict) and p.get("merged_at"))
            if closed_cnt >= 5 and merged_cnt == 0:
                zero_merge_repos.add(repo.lower())
                warnings.append(f"Zero-merge repo flagged & sunk: {repo} (0/{closed_cnt} closed PRs merged)")
        except Exception as exc:
            warnings.append(f"Merge-rate check skipped for {repo}: {exc}")

    if zero_merge_repos:
        for it in items:
            if it.repo.lower() in zero_merge_repos and "ZERO_MERGE_REPO" not in it.extra_flags:
                it.extra_flags.append("ZERO_MERGE_REPO")


def _extract_opire_amount(raw: dict[str, Any]) -> tuple[float | None, str]:
    pending = raw.get("pendingPrice")
    if isinstance(pending, (int, float)) and pending > 0:
        return round(float(pending), 2), "USD"
    if isinstance(pending, dict):
        amt = pending.get("amount") or pending.get("value")
        curr = str(pending.get("currency") or "USD").upper()
        if isinstance(amt, (int, float)) and amt > 0:
            return round(float(amt), 2), curr
        if isinstance(amt, str):
            parsed, pcurr = parse_reward(f"{amt} {curr}")
            if parsed is not None:
                return parsed, pcurr
    if isinstance(pending, str) and pending.strip():
        parsed, pcurr = parse_reward(pending)
        if parsed is not None:
            return parsed, pcurr
    return parse_reward(raw.get("title") or "")


def fetch_opire(config: dict[str, Any], warnings: list[str]) -> list[BountyItem]:
    timeout = int((config.get("scan_limits") or {}).get("opire_timeout_sec", 10))
    url = "https://api.opire.dev/rewards"
    try:
        payload = _http_get_json(url, timeout=timeout)
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        warnings.append(f"Opire API unavailable: {exc}")
        return []

    records = payload if isinstance(payload, list) else payload.get("items", []) if isinstance(payload, dict) else []
    items: list[BountyItem] = []

    for raw in records:
        if not isinstance(raw, dict):
            continue
        gh_url = (raw.get("url") or "").strip()
        if not gh_url:
            continue

        repo = ""
        issue_num: int | None = None
        gh_state = "open"
        gh_comments = len(raw.get("tryingUsers") or [])
        stars = 0
        language = "Unknown"
        assignees = 0
        updated_at = raw.get("createdAt") or ""
        m = re.match(r"https?://github\.com/([^/]+)/([^/]+)/issues/(\d+)", gh_url)
        if m:
            owner, repo_short, num_str = m.group(1), m.group(2), m.group(3)
            repo = f"{owner}/{repo_short}"
            issue_num = int(num_str)
            try:
                issue = run_gh_json(["api", f"repos/{repo}/issues/{issue_num}"], timeout=15)
                gh_state = (issue.get("state") or "closed").lower()
                if gh_state != "open":
                    continue
                gh_comments = int(issue.get("comments") or 0)
                assignees = len(issue.get("assignees") or [])
                updated_at = issue.get("updated_at") or updated_at
                repo_meta = run_gh_json(["api", f"repos/{repo}"], timeout=15)
                stars = int(repo_meta.get("stargazers_count") or 0)
                language = repo_meta.get("language") or "Unknown"
            except Exception as exc:
                warnings.append(f"Opire issue check failed for {repo}#{issue_num}: {exc}")
                continue

        langs = raw.get("programmingLanguages") or []
        if language == "Unknown" and isinstance(langs, list) and langs:
            language = str(langs[0])

        amount, currency = _extract_opire_amount(raw)
        items.append(
            BountyItem(
                id=f"opire:{raw.get('id') or gh_url}",
                source="opire",
                repo=repo or str(raw.get("organization") or "opire"),
                issue_number=issue_num,
                title=(raw.get("title") or "").strip(),
                url=gh_url,
                amount_usd=amount,
                currency=currency,
                payout_rail="opire_crypto",
                stars=stars,
                language=language,
                comments=gh_comments,
                open_prs=len(raw.get("claimerUsers") or []),
                assignees=assignees,
                created_at=str(raw.get("createdAt") or ""),
                updated_at=str(updated_at or ""),
                labels=["opire"],
                state=gh_state,
                category="code",
            )
        )
    return items


def _classify_superteam_skills(skills_raw: Any, title: str) -> tuple[str, str, list[str]]:
    """Return (category, guessed_language, extra_flags)."""
    names: list[str] = []
    subskills: list[str] = []
    if isinstance(skills_raw, list):
        for entry in skills_raw:
            if isinstance(entry, dict):
                sk = str(entry.get("skills") or "").strip()
                if sk:
                    names.append(sk.lower())
                for sub in entry.get("subskills") or []:
                    if sub:
                        subskills.append(str(sub).strip())
            elif isinstance(entry, str):
                names.append(entry.strip().lower())

    all_lower = set(names) | {s.lower() for s in subskills}
    has_code = bool(all_lower & CODE_SKILLS)
    title_l = title.lower()
    is_creator_title = any(k in title_l for k in ("creator", "internship", "share your workflows", "race updates", "video"))
    only_content = bool(names) and all(n in CONTENT_ONLY_SKILLS for n in names)

    lang = "Unknown"
    for candidate in ("Rust", "TypeScript", "Solidity", "Python"):
        if candidate.lower() in all_lower:
            lang = candidate
            break
    if lang == "Unknown" and has_code and not is_creator_title:
        lang = "TypeScript"

    if only_content or (is_creator_title and not any(k in title_l for k in ("route", "build &", "sdk", "contract"))):
        return "content", lang, ["CONTENT_OR_OFFLINE"]
    if has_code:
        return "code", lang, []
    return "content", lang, ["CONTENT_OR_OFFLINE"]


def _format_reward_tiers(rewards: Any) -> str:
    if not isinstance(rewards, dict) or not rewards:
        return ""
    parts: list[str] = []
    for k in sorted(rewards.keys(), key=lambda x: int(x) if str(x).isdigit() else 999):
        label = "其余入围" if str(k) == "99" else f"#{k}"
        parts.append(f"{label} ${rewards[k]}")
        if len(parts) >= 4:
            break
    return "奖金分配: " + " / ".join(parts)


def fetch_superteam(config: dict[str, Any], warnings: list[str]) -> list[BountyItem]:
    timeout = int((config.get("scan_limits") or {}).get("superteam_timeout_sec", 10))
    url = "https://earn.superteam.fun/api/listings/?status=open&type=bounty"
    try:
        payload = _http_get_json(url, timeout=timeout)
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        warnings.append(f"Superteam API unavailable: {exc}")
        return []

    records = payload if isinstance(payload, list) else payload.get("data", []) if isinstance(payload, dict) else []
    items: list[BountyItem] = []

    for raw in records:
        if not isinstance(raw, dict):
            continue
        slug = (raw.get("slug") or "").strip()
        if not slug:
            continue
        title = (raw.get("title") or "").strip()
        amt_raw = raw.get("rewardAmount")
        amount: float | None = None
        if isinstance(amt_raw, (int, float)) and amt_raw > 0:
            amount = round(float(amt_raw), 2)
        currency = str(raw.get("token") or "USDC").upper()
        listing_url = f"https://earn.superteam.fun/listings/bounty/{slug}"

        category = "code" if any(k in title.lower() for k in ("route", "build &", "sdk")) else "content"
        lang = "TypeScript" if category == "code" else "Unknown"
        extra_flags: list[str] = [] if category == "code" else ["CONTENT_OR_OFFLINE"]
        body_snippet = ""

        # Enrich with Superteam details endpoint to separate real coding tasks from creator/content contests.
        try:
            detail = _http_get_json(f"https://earn.superteam.fun/api/listings/details/{slug}", timeout=8)
            if isinstance(detail, dict):
                category, lang, extra_flags = _classify_superteam_skills(detail.get("skills"), title)
                tier_str = _format_reward_tiers(detail.get("rewards"))
                if tier_str:
                    body_snippet = tier_str
                plain_desc = re.sub(r"<[^>]+>", " ", str(detail.get("description") or ""))
                plain_desc = re.sub(r"\s+", " ", plain_desc).strip()[:1800]
                if detect_volume_gate(plain_desc) and "VOLUME_GATE_REQUIRED" not in extra_flags:
                    extra_flags.append("VOLUME_GATE_REQUIRED")
        except Exception as exc:
            warnings.append(f"Superteam detail fetch skipped for {slug}: {exc}")

        items.append(
            BountyItem(
                id=f"superteam:{raw.get('id') or slug}",
                source="superteam",
                repo="Superteam Earn",
                issue_number=None,
                title=title,
                url=listing_url,
                amount_usd=amount,
                currency=currency,
                payout_rail="superteam_usdc",
                stars=0,
                language=lang,
                comments=0,
                open_prs=0,
                assignees=0,
                created_at="",
                updated_at="",
                deadline=str(raw.get("deadline") or ""),
                labels=["superteam", currency, category],
                state="open",
                body_snippet=body_snippet,
                category=category,
                extra_flags=extra_flags,
            )
        )
    return items


def _parse_cantina_pot(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        num = float(str(val).replace(",", "").strip())
        return round(num, 2) if num > 0 else None
    except ValueError:
        return None


def _normalize_cantina_currency(raw_curr: Any) -> str | None:
    txt = str(raw_curr or "").strip().upper()
    if not txt:
        return None
    # Filter out custom token bounties such as "USD (in Mezo)"
    if "(" in txt and "IN " in txt:
        return None
    if txt in ALLOWED_CANTINA_CURRENCIES:
        return txt
    return None


def fetch_cantina(config: dict[str, Any], warnings: list[str]) -> list[BountyItem]:
    limits = config.get("scan_limits") or {}
    timeout = int(limits.get("cantina_timeout_sec", 15))
    max_bounties = int(limits.get("cantina_max_bounties", 10))
    items: list[BountyItem] = []

    # 1. Timed audit competitions (highest signal when live/upcoming)
    try:
        comps = _http_get_json("https://api.cantina.xyz/api/v0/competitions", timeout=timeout)
        if isinstance(comps, list):
            for c in comps:
                if not isinstance(c, dict):
                    continue
                status = str(c.get("status") or "").lower()
                if status not in {"live", "upcoming", "open", "active"}:
                    continue
                curr = _normalize_cantina_currency(c.get("currencyCode"))
                if not curr:
                    continue
                tf = c.get("timeframe") or {}
                co = c.get("company") or {}
                gh = co.get("github") or ""
                name = str(c.get("name") or co.get("name") or "Cantina Competition").strip()
                items.append(
                    BountyItem(
                        id=f"cantina_comp:{c.get('id') or name}",
                        source="cantina_competition",
                        repo=f"Cantina/{gh}" if gh else name,
                        issue_number=None,
                        title=f"[审计竞赛] {name}",
                        url=str(c.get("url") or f"https://cantina.xyz/competitions/{c.get('id')}"),
                        amount_usd=_parse_cantina_pot(c.get("totalRewardPot")),
                        currency=curr,
                        payout_rail="cantina_usdc",
                        stars=0,
                        language="Solidity",
                        comments=0,
                        open_prs=0,
                        assignees=0,
                        created_at=str(tf.get("start") or ""),
                        updated_at=str(tf.get("start") or ""),
                        deadline=str(tf.get("end") or ""),
                        labels=["cantina", "competition", curr],
                        state="open",
                        category="security_audit",
                    )
                )
    except Exception as exc:
        warnings.append(f"Cantina competitions API unavailable: {exc}")

    # 2. Live continuous bug bounties (free or refundable anti-spam deposit <= cantina_max_deposit_usd)
    max_deposit = float(limits.get("cantina_max_deposit_usd", 50))
    try:
        bounties = _http_get_json("https://api.cantina.xyz/api/v0/bounties", timeout=timeout)
        if isinstance(bounties, list):
            live_list: list[tuple[dict[str, Any], float]] = []
            for b in bounties:
                if not isinstance(b, dict):
                    continue
                if str(b.get("status") or "").lower() != "live":
                    continue
                fee_raw = b.get("submissionFee")
                fee_val = 0.0
                if fee_raw not in (None, "", 0, "0"):
                    try:
                        fee_val = float(str(fee_raw).replace(",", "").strip())
                    except ValueError:
                        continue
                if fee_val > max_deposit:
                    continue
                curr = _normalize_cantina_currency(b.get("currencyCode"))
                if not curr:
                    continue
                live_list.append((b, fee_val))

            # Prioritize newer programs with lower historical submission counts.
            live_list.sort(
                key=lambda pair: (
                    (pair[0].get("timeframe") or {}).get("start") or "",
                    -int(pair[0].get("totalFindings") or 0),
                ),
                reverse=True,
            )
            for b, fee_val in live_list[:max_bounties]:
                tf = b.get("timeframe") or {}
                co = b.get("company") or {}
                gh = co.get("github") or ""
                name = str(b.get("name") or co.get("name") or "Cantina Bounty").strip()
                curr = _normalize_cantina_currency(b.get("currencyCode")) or "USDC"
                extra: list[str] = []
                if b.get("kycRequired"):
                    extra.append("KYC_REQUIRED")
                if fee_val > 0:
                    extra.append(f"DEPOSIT:${fee_val:g}")
                items.append(
                    BountyItem(
                        id=f"cantina:{b.get('id') or name}",
                        source="cantina",
                        repo=f"Cantina/{gh}" if gh else name,
                        issue_number=None,
                        title=f"[漏洞赏金] {name}",
                        url=str(b.get("url") or f"https://cantina.xyz/bounties/{b.get('id')}"),
                        amount_usd=_parse_cantina_pot(b.get("totalRewardPot")),
                        currency=curr,
                        payout_rail="cantina_usdc",
                        stars=0,
                        language="Solidity",
                        comments=int(b.get("totalFindings") or 0),
                        open_prs=0,
                        assignees=0,
                        created_at=str(tf.get("start") or ""),
                        updated_at=str(tf.get("start") or ""),
                        deadline=str(tf.get("end") or ""),
                        labels=["cantina", "bug-bounty", curr],
                        state="open",
                        category="security_audit",
                        extra_flags=extra,
                        body_snippet=f"totalFindings={b.get('totalFindings', 0)}; kycRequired={b.get('kycRequired', False)}; deposit=${fee_val:g}",
                    )
                )
    except Exception as exc:
        warnings.append(f"Cantina bounties API unavailable: {exc}")

    return items


def _fmt_reward(item: BountyItem) -> str:
    if item.amount_usd is not None:
        if item.amount_usd >= 1000 and item.currency in {"USD", "USDC", "USDT", "USDG", "DAI", "EUR"}:
            return f"${item.amount_usd:,.0f} {item.currency}"
        return f"{item.amount_usd:g} {item.currency}" if item.currency in {"ETH", "SOL"} else f"${item.amount_usd:g} {item.currency}"
    if item.currency == "NON_CASH_TOKEN":
        return "非现金代币"
    return "待核实"


def _fmt_rail(rail: str) -> str:
    return {
        "cantina_usdc": "Cantina/EVM-USDC",
        "superteam_usdc": "Superteam/Solana-USDC",
        "opire_crypto": "Opire/Crypto",
        "expensify_upwork": "Expensify/Upwork",
        "github_direct": "GitHub/待确认",
    }.get(rail, rail)


def _fmt_category(cat: str) -> str:
    return {
        "code": "代码",
        "security_audit": "安全审计",
        "content": "内容",
    }.get(cat, cat)


def render_markdown(
    selected: list[BountyItem],
    all_items: list[BountyItem],
    warnings: list[str],
    now: datetime,
    top_n: int,
) -> str:
    ts = now.strftime("%Y-%m-%d %H:%M UTC")
    by_src: dict[str, int] = {}
    new_cnt = sum(1 for x in all_items if x.is_new)
    risky_cnt = sum(1 for x in all_items if x.risk_flags)
    for x in all_items:
        by_src[x.source] = by_src.get(x.source, 0) + 1

    lines: list[str] = [
        "# 开源与加密赏金自动扫描报告（EVM + Solana 钱包通道）",
        "",
        f"- 扫描时间：{ts}",
        f"- 去重总候选：{len(all_items)} 条（增量新单 {new_cnt} 条，带风险/提示标记 {risky_cnt} 条）",
        f"- 来源分布：" + " / ".join(f"{k}: {v}" for k, v in sorted(by_src.items())),
        f"- 本次展示：Top {min(top_n, len(selected))} 条",
        "",
    ]

    if warnings:
        lines.append("## 采集与排雷告警")
        for w in warnings:
            lines.append(f"- {w}")
        lines.append("")

    lines.append("## 高胜率可打赏金排行榜")
    lines.append("")
    lines.append("| # | 评分 | 类型 | 来源 | 仓库 / 标题 | 金额 | 开放PR | 语言 | 收款通道 | 新单 | 标记 |")
    lines.append("|---:|---:|---|---|---|---|---:|---|---|---|---|")

    for idx, it in enumerate(selected[:top_n], 1):
        safe_title = it.title.replace("|", "/").replace("\n", " ").strip()
        if len(safe_title) > 54:
            safe_title = safe_title[:51] + "..."
        label = f"[{it.repo}#{it.issue_number}]({it.url})" if it.issue_number else f"[{it.repo}]({it.url})"
        risk = ", ".join(it.risk_flags) if it.risk_flags else "-"
        new_mark = "NEW" if it.is_new else "-"
        lines.append(
            f"| {idx} | **{it.score}** | {_fmt_category(it.category)} | {it.source} | {label}<br>{safe_title} | {_fmt_reward(it)} | {it.open_prs} | {it.language} | {_fmt_rail(it.payout_rail)} | {new_mark} | {risk} |"
        )

    lines.extend(["", "## Top 5 详情与建议", ""])
    for idx, it in enumerate(selected[:5], 1):
        lines.append(f"### #{idx} [{it.score}分][{_fmt_category(it.category)}] {it.title}")
        lines.append(f"- 链接：{it.url}")
        lines.append(f"- 金额 / 通道：{_fmt_reward(it)}（{_fmt_rail(it.payout_rail)}）")
        if it.source in {"cantina", "cantina_competition"}:
            lines.append(f"- 项目详情：历史提交 {it.comments} 个 / 栈：{it.language}")
        else:
            lines.append(f"- 竞争态势：{it.open_prs} 个开放 PR / {it.comments} 条评论 / 仓库 ★{it.stars}（{it.language}）")
        if it.deadline:
            lines.append(f"- 截止日期：{it.deadline[:10]}")
        if it.body_snippet and it.source == "superteam":
            lines.append(f"- {it.body_snippet}")
        lines.append(f"- 推荐理由：{'；'.join(it.reasons)}")
        lines.append(f"- 提示/风险：{'；'.join(it.risk_flags) if it.risk_flags else '无明显硬伤'}")
        lines.append("")

    lines.extend(
        [
            "---",
            "> 安全门禁提醒：本工具仅做只读扫描与本地准备，绝不自动对外公布钱包地址、发评论或提 PR。",
        ]
    )
    return "\n".join(lines) + "\n"


def run_scan(
    top_n: int = 15,
    min_score: int = 35,
    only_new: bool = False,
    include_risky: bool = False,
) -> tuple[list[BountyItem], list[BountyItem], list[str]]:
    config = load_config(BASE_DIR)
    now = datetime.now(timezone.utc)
    warnings: list[str] = []

    raw_items: list[BountyItem] = []
    raw_items.extend(fetch_github_graphql(config, now, warnings))
    raw_items.extend(fetch_opire(config, warnings))
    raw_items.extend(fetch_superteam(config, warnings))
    raw_items.extend(fetch_cantina(config, warnings))

    # Deduplicate by URL, preferring richer source records.
    priority = {"cantina_competition": 5, "cantina": 4, "expensify": 4, "opire": 3, "superteam": 3, "github": 1}
    dedup: dict[str, BountyItem] = {}
    for item in raw_items:
        prev = dedup.get(item.url)
        if prev is None or priority.get(item.source, 0) > priority.get(prev.source, 0):
            dedup[item.url] = item

    items_list = list(dedup.values())
    verify_github_repo_merges(items_list, config, warnings)

    scored = [score_bounty(it, config, now=now) for it in items_list]
    scored.sort(key=lambda x: (x.score, x.amount_usd or 0.0, -x.open_prs), reverse=True)

    update_seen_state(STATE_PATH, scored, now=now)

    selected = scored
    if not include_risky:
        severe_prefixes = (
            "CLOSED",
            "ARCHIVED_REPO",
            "BLACKLISTED_REPO",
            "NON_CASH_TOKEN",
            "ZERO_REWARD",
            "UNESCROWED_PROMISE",
            "ZERO_MERGE_REPO",
            "SUSPECTED_HONEYPOT",
            "DEADLINE_PASSED",
            "LOW_STARS",
            "PAYOUT_DISABLED",
        )
        selected = [
            it
            for it in selected
            if not any(f.startswith(severe_prefixes) for f in it.risk_flags)
        ]
    if only_new:
        selected = [it for it in selected if it.is_new]
    selected = [it for it in selected if it.score >= min_score]

    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    save_json(
        REPORTS_DIR / "latest.json",
        {
            "scanned_at": now.isoformat().replace("+00:00", "Z"),
            "warnings": warnings,
            "total_candidates": len(scored),
            "selected_count": len(selected),
            "selected": [it.to_dict() for it in selected],
            "all_items": [it.to_dict() for it in scored],
        },
    )
    md = render_markdown(selected, scored, warnings, now, top_n)
    (REPORTS_DIR / "latest.md").write_text(md, encoding="utf-8")

    return selected, scored, warnings


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="Multi-source open-source & crypto bounty scanner")
    parser.add_argument("--top", type=int, default=15, help="Max rows to show in report")
    parser.add_argument("--min-score", type=int, default=35, help="Minimum score filter")
    parser.add_argument("--only-new", action="store_true", help="Only include newly discovered bounties")
    parser.add_argument("--include-risky", action="store_true", help="Include flagged/risky bounties")
    args = parser.parse_args()

    selected, all_items, warnings = run_scan(
        top_n=args.top,
        min_score=args.min_score,
        only_new=args.only_new,
        include_risky=args.include_risky,
    )

    print(f"Scanned {len(all_items)} unique bounties; {len(selected)} passed filter (min_score={args.min_score}).")
    if warnings:
        print(f"Warnings ({len(warnings)}):")
        for w in warnings:
            print(f"  - {w}")
    print(f"Report written to: {REPORTS_DIR / 'latest.md'}")
    print("\n--- TOP RESULTS ---")
    for idx, it in enumerate(selected[: args.top], 1):
        print(
            f"{idx:2d}. [{it.score:2d}] [{_fmt_category(it.category):4s}] {it.source:9s} | {_fmt_reward(it):15s} | PR={it.open_prs} | {it.repo}#{it.issue_number or '-'} | {it.title[:52]}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
