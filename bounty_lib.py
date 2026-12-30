"""Core data models, reward parsing, risk filtering, scoring, and state helpers."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import subprocess
from typing import Any

# Non-cash / meme / internal point markers to avoid wasting effort on.
NON_CASH_TOKEN_RE = re.compile(
    r"\b(?:RTC|POINTS?|PTS|XP|KARMA|TOKENS?|CREDITS?|BADGES?|NFT|SWAG|SHARES?|COINS?)\b",
    re.IGNORECASE,
)

# Unescrowed / verbal commitment phrases that indicate unreliable payouts.
UNESCROWED_PROMISE_RE = re.compile(
    r"\b(?:not\s+escrowed(?:\s+or\s+paid)?|no\s+escrow|unfunded\s+commitment|not\s+funded\s+yet|unpaid\s+promise)\b",
    re.IGNORECASE,
)

# Production volume gates that make solo short-term entry unrealistic.
VOLUME_GATE_RE = re.compile(
    r"(?:only\s+production\s+volume|at\s+least\s+\$\s*[0-9,]+\s+of\s+transaction\s+volume|transaction\s+volume.{0,80}(?:not\s+qualify|qualifying))",
    re.IGNORECASE | re.DOTALL,
)

# High-confidence cash / stablecoin / major crypto reward patterns.
# Order matters: check explicit currency codes and k-suffix before bare "$100".
EXPLICIT_AMOUNT_PATTERNS: list[tuple[re.Pattern[str], str, float]] = [
    (
        re.compile(r"(?<![A-Za-z0-9])[$]\s*(\d+(?:\.\d+)?)\s*([kK])\b"),
        "USD",
        1000.0,
    ),
    (
        re.compile(r"\b(\d+(?:,\d{3})*(?:\.\d+)?)\s*(USDC|USDT|USDG|DAI|ETH|SOL|USD)\b", re.IGNORECASE),
        "MATCH_GROUP_2",
        1.0,
    ),
    (
        re.compile(r"\b(USDC|USDT|USDG|DAI|ETH|SOL|USD)\s*[:$]?\s*(\d+(?:,\d{3})*(?:\.\d+)?)\b", re.IGNORECASE),
        "MATCH_GROUP_1_REV",
        1.0,
    ),
    (
        re.compile(r"[€]\s*(\d+(?:,\d{3})*(?:\.\d+)?)\s*([kK])?\b"),
        "EUR",
        1.0,
    ),
    (
        re.compile(r"\b(\d+(?:,\d{3})*(?:\.\d+)?)\s*EUR\b", re.IGNORECASE),
        "EUR",
        1.0,
    ),
    (
        re.compile(r"(?<![A-Za-z0-9])[$]\s*(\d+(?:,\d{3})*(?:\.\d+)?)(?!\s*[kK]\b)(?!\s*[A-Za-z]{2,})"),
        "USD",
        1.0,
    ),
]

# Non-cash amount pattern such as "35 RTC" or "500 points"
NON_CASH_AMOUNT_RE = re.compile(
    r"\b\d+(?:,\d{3})*(?:\.\d+)?\s*(RTC|POINTS?|PTS|XP|KARMA|TOKENS?|CREDITS?)\b",
    re.IGNORECASE,
)


@dataclass
class BountyItem:
    id: str
    source: str
    repo: str
    issue_number: int | None
    title: str
    url: str
    amount_usd: float | None = None
    currency: str = "UNKNOWN"
    payout_rail: str = "github_direct"
    stars: int = 0
    language: str = "Unknown"
    comments: int = 0
    open_prs: int = 0
    assignees: int = 0
    created_at: str = ""
    updated_at: str = ""
    deadline: str = ""
    labels: list[str] = field(default_factory=list)
    score: int = 0
    reasons: list[str] = field(default_factory=list)
    risk_flags: list[str] = field(default_factory=list)
    state: str = "open"
    is_archived: bool = False
    is_new: bool = False
    body_snippet: str = ""
    category: str = "code"
    extra_flags: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def parse_number(raw: str) -> float:
    return float(raw.replace(",", "").strip())


def detect_unescrowed_promise(text: str) -> bool:
    """Return True if text explicitly states the bounty is unescrowed or unfunded."""
    if not text:
        return False
    return bool(UNESCROWED_PROMISE_RE.search(text))


def detect_volume_gate(text: str) -> bool:
    """Return True if text requires a production transaction-volume threshold to qualify."""
    if not text:
        return False
    return bool(VOLUME_GATE_RE.search(text))


def parse_reward(text: str, labels: list[str] | None = None) -> tuple[float | None, str]:
    """Extract a cash/stablecoin/major-crypto reward amount and normalized currency.

    Returns (None, "NON_CASH_TOKEN") when only non-cash tokens/points are detected,
    (0.0, "USD") when explicitly zero, or (None, "UNKNOWN") when unparseable.
    """
    combined_parts: list[str] = []
    if labels:
        combined_parts.extend(str(lbl) for lbl in labels if lbl)
    if text:
        combined_parts.append(text)
    combined = " | ".join(combined_parts)
    if not combined.strip():
        return None, "UNKNOWN"

    candidates: list[tuple[float, str]] = []

    for pat, mode, mult in EXPLICIT_AMOUNT_PATTERNS:
        for m in pat.finditer(combined):
            if mode == "USD" and mult == 1000.0:
                val = parse_number(m.group(1)) * 1000.0
                curr = "USD"
            elif mode == "MATCH_GROUP_2":
                val = parse_number(m.group(1))
                curr = m.group(2).upper()
            elif mode == "MATCH_GROUP_1_REV":
                curr = m.group(1).upper()
                val = parse_number(m.group(2))
            elif mode == "EUR":
                val = parse_number(m.group(1))
                if m.lastindex and m.lastindex >= 2 and m.group(2):
                    val *= 1000.0
                curr = "EUR"
            else:
                val = parse_number(m.group(1))
                curr = mode
            # Allow fractional major crypto like 0.05 ETH / 0.25 SOL; keep >= 5 for fiat/stables.
            min_val = 0.01 if curr in {"ETH", "SOL"} else 5.0
            if min_val <= val <= 100_000_000.0:
                candidates.append((val, curr))

    if candidates:
        val, curr = candidates[0]
        return round(val, 4 if curr in {"ETH", "SOL"} else 2), curr

    # Detect explicit zero-dollar bounties such as "[$0]" or "0 USD" so they are filtered out.
    if re.search(r"(?<![A-Za-z0-9])[$]\s*0(?:\.0+)?(?![0-9.])", combined) or re.search(
        r"\b0(?:\.0+)?\s*(?:USDC|USDT|USDG|DAI|ETH|SOL|USD|EUR)\b", combined, re.IGNORECASE
    ):
        return 0.0, "USD"

    if NON_CASH_AMOUNT_RE.search(combined) or NON_CASH_TOKEN_RE.search(
        " ".join(str(x) for x in (labels or []))
    ):
        return None, "NON_CASH_TOKEN"

    if re.search(r"\bRTC\b", combined, re.IGNORECASE):
        return None, "NON_CASH_TOKEN"

    return None, "UNKNOWN"


def _parse_iso_dt(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts <= 0:
            return None
        if ts > 1e12:
            ts /= 1000.0
        try:
            return datetime.fromtimestamp(ts, tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None
    cleaned = str(value).strip()
    if not cleaned:
        return None
    if cleaned.isdigit():
        return _parse_iso_dt(int(cleaned))
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def score_bounty(item: BountyItem, config: dict[str, Any], now: datetime | None = None) -> BountyItem:
    """Compute risk_flags, 0-100 win-probability score, and human-readable reasons."""
    now = now or datetime.now(timezone.utc)
    reasons: list[str] = []
    risk_flags: list[str] = []

    blacklisted = {r.lower() for r in config.get("blacklisted_repos", [])}
    preferred_langs = {l.lower() for l in config.get("preferred_languages", [])}
    cash_currencies = {
        c.upper()
        for c in config.get("cash_currencies", ["USD", "USDC", "USDT", "USDG", "DAI", "ETH", "SOL", "EUR"])
    }
    min_stars = int(config.get("min_stars", 20))
    min_amount = float(config.get("min_amount_usd", 30))
    max_comments = int(config.get("max_comments", 50))
    expensify_max_comments = int(config.get("expensify_max_comments", 200))
    max_open_prs = int(config.get("max_open_prs", 2))
    payout_channels = config.get("payout_channels", {})

    is_whitelisted_source = item.source in {
        "opire",
        "superteam",
        "expensify",
        "cantina",
        "cantina_competition",
    }
    repo_lower = item.repo.lower()

    # Carry collector-detected flags without duplicates.
    for ef in item.extra_flags:
        if ef and ef not in risk_flags:
            risk_flags.append(ef)

    # --- Hard risk flags ---
    if item.state.lower() != "open":
        risk_flags.append("CLOSED")
    if item.is_archived:
        risk_flags.append("ARCHIVED_REPO")
    if repo_lower in blacklisted:
        risk_flags.append("BLACKLISTED_REPO")
    if detect_unescrowed_promise(item.body_snippet) and "UNESCROWED_PROMISE" not in risk_flags:
        risk_flags.append("UNESCROWED_PROMISE")
    if detect_volume_gate(item.body_snippet) and "VOLUME_GATE_REQUIRED" not in risk_flags:
        risk_flags.append("VOLUME_GATE_REQUIRED")
    if item.currency == "NON_CASH_TOKEN":
        risk_flags.append("NON_CASH_TOKEN")
    elif item.currency != "UNKNOWN" and item.currency.upper() not in cash_currencies:
        risk_flags.append(f"NON_CASH_CURRENCY:{item.currency}")

    # Skip fiat min-amount check for native ETH/SOL units (0.25 SOL > $30, etc.).
    if item.amount_usd is not None:
        if item.amount_usd == 0:
            risk_flags.append("ZERO_REWARD")
        elif item.currency.upper() not in {"ETH", "SOL"} and item.amount_usd < min_amount:
            risk_flags.append(f"LOW_REWARD:<${int(min_amount)}")

    if not is_whitelisted_source and item.stars < min_stars:
        risk_flags.append(f"LOW_STARS:<{min_stars}")
    if (
        item.stars < 20
        and item.amount_usd is not None
        and item.amount_usd >= 1000
        and item.source not in {"superteam", "cantina", "cantina_competition"}
    ):
        risk_flags.append("SUSPECTED_HONEYPOT")
    if item.open_prs >= 3:
        risk_flags.append(f"HIGH_PR_COMPETITION:{item.open_prs}_open_prs")
    if item.assignees > 0 and item.source not in {"superteam", "cantina", "cantina_competition"}:
        risk_flags.append("ALREADY_ASSIGNED")
    if item.source == "expensify":
        if item.comments > expensify_max_comments:
            risk_flags.append(f"HIGH_COMMENTS:{item.comments}")
    elif item.source not in {"superteam", "cantina", "cantina_competition"} and item.comments > max_comments:
        risk_flags.append(f"HIGH_COMMENTS:{item.comments}")

    if item.deadline:
        dl = _parse_iso_dt(item.deadline)
        if dl and dl < now:
            risk_flags.append("DEADLINE_PASSED")

    if payout_channels and not payout_channels.get(item.payout_rail, True):
        risk_flags.append(f"PAYOUT_DISABLED:{item.payout_rail}")

    # --- 0-100 Scoring ---
    score = 0

    # 1. Competition (max 30)
    if item.source == "superteam":
        comp_score = 18
        reasons.append("平台开放赏金(竞争数未公开)")
    elif item.source == "cantina_competition":
        comp_score = 22
        reasons.append("限时审计竞赛(按有效漏洞分池)")
    elif item.source == "cantina":
        comp_score = 16
        reasons.append("持续漏洞赏金池(需发现有效漏洞)")
    else:
        if item.open_prs == 0:
            if item.comments <= 5:
                comp_score = 30
                reasons.append("零开放PR且评论极少")
            elif item.comments <= 15:
                comp_score = 24
                reasons.append(f"零开放PR, 评论{item.comments}条")
            elif item.comments <= 40:
                comp_score = 17
                reasons.append(f"零开放PR, 讨论较热({item.comments}条)")
            else:
                comp_score = 10
                reasons.append(f"零开放PR但评论较多({item.comments}条)")
        elif item.open_prs == 1:
            comp_score = 14 if item.comments <= 20 else 9
            reasons.append("已有1个开放PR竞争")
        elif item.open_prs == 2:
            comp_score = 6
            reasons.append("已有2个开放PR竞争")
        else:
            comp_score = 0
            reasons.append(f"竞争激烈({item.open_prs}个开放PR)")
        if item.open_prs > max_open_prs and f"HIGH_PR_COMPETITION:{item.open_prs}_open_prs" not in risk_flags:
            risk_flags.append(f"HIGH_PR_COMPETITION:{item.open_prs}_open_prs")
    score += comp_score

    # 2. Freshness (max 20)
    ref_dt = _parse_iso_dt(item.updated_at) or _parse_iso_dt(item.created_at)
    created_dt = _parse_iso_dt(item.created_at)
    age_days = (now - created_dt).total_seconds() / 86400.0 if created_dt else 999.0
    upd_days = (now - ref_dt).total_seconds() / 86400.0 if ref_dt else 999.0

    if item.source in {"superteam", "cantina_competition"}:
        dl_dt = _parse_iso_dt(item.deadline)
        if dl_dt:
            days_left = (dl_dt - now).total_seconds() / 86400.0
            if 2 <= days_left <= 21:
                fresh_score = 20
                reasons.append(f"截止时间充裕({int(days_left)}天)")
            elif 0 < days_left < 2:
                fresh_score = 10
                reasons.append(f"临近截止({int(max(days_left * 24, 1))}小时)")
            elif days_left > 21:
                fresh_score = 14
                reasons.append(f"周期较长({int(days_left)}天截止)")
            else:
                fresh_score = 0
        else:
            fresh_score = 16 if item.source == "cantina_competition" else 12
    elif item.source == "cantina":
        if age_days <= 30:
            fresh_score = 20
            reasons.append(f"近1个月新上线({int(max(age_days, 0))}天)")
        elif age_days <= 90:
            fresh_score = 16
            reasons.append(f"近3个月上线({int(age_days)}天)")
        elif age_days <= 180:
            fresh_score = 12
        else:
            fresh_score = 8
    else:
        if age_days <= 3:
            fresh_score = 20
            reasons.append(f"极新({int(max(age_days, 0))}天内发布)")
        elif age_days <= 7:
            fresh_score = 18
            reasons.append(f"7天内新单({int(age_days)}天)")
        elif age_days <= 14:
            fresh_score = 14
            reasons.append(f"两周内发布({int(age_days)}天)")
        elif upd_days <= 7:
            fresh_score = 11
            reasons.append(f"近期活跃({int(upd_days)}天前更新)")
        elif upd_days <= 30:
            fresh_score = 7
        else:
            fresh_score = 2
    score += fresh_score

    # 3. Tech stack match (max 20)
    lang_norm = (item.language or "").strip().lower()
    if lang_norm in preferred_langs:
        lang_score = 20
        reasons.append(f"匹配主力栈({item.language})")
    elif lang_norm in {"html", "css", "shell", "dockerfile", "c#", "c++", "c"}:
        lang_score = 10
    elif lang_norm in {"unknown", "", "none"}:
        lang_score = 12 if item.source in {"superteam", "cantina", "cantina_competition"} else 8
    else:
        lang_score = 6
    score += lang_score

    # 4. Amount sweet spot (max 15)
    amt = item.amount_usd
    if amt is None:
        amt_score = 5
        if item.currency == "UNKNOWN":
            reasons.append("金额未自动识别(需人工复核)")
    elif item.currency.upper() in {"ETH", "SOL"}:
        amt_score = 13
        reasons.append(f"原生币赏金({amt:g} {item.currency})")
    elif 50 <= amt <= 500:
        amt_score = 15
        reasons.append(f"黄金单价区间(${amt:g})")
    elif 500 < amt <= 2000:
        amt_score = 12
        reasons.append(f"高单价(${amt:g}, 需多日评估)")
    elif amt > 2000:
        amt_score = 11 if item.source in {"cantina", "cantina_competition"} else 9
        reasons.append(f"大额奖池(${amt:,.0f} {item.currency})")
    elif 30 <= amt < 50:
        amt_score = 10
        reasons.append(f"入门小单(${amt:g})")
    else:
        amt_score = 2
    score += amt_score

    # 5. Escrow / repo credibility (max 15)
    if item.source in {"cantina", "cantina_competition"}:
        cred_score = 15
        reasons.append("Cantina官方EVM USDC托管")
    elif item.source == "expensify":
        cred_score = 15
        reasons.append("Expensify官方长期现金池")
    elif item.source == "opire":
        cred_score = 14
        reasons.append("Opire托管平台")
    elif item.source == "superteam":
        cred_score = 14
        reasons.append("Superteam官方Solana USDC/USDG赏金")
    else:
        if item.stars >= 500:
            cred_score = 15
            reasons.append(f"高星仓(★{item.stars})")
        elif item.stars >= 100:
            cred_score = 12
            reasons.append(f"活跃开源仓(★{item.stars})")
        elif item.stars >= 50:
            cred_score = 9
        elif item.stars >= 20:
            cred_score = 6
        else:
            cred_score = 1
    score += cred_score

    # Apply penalties: soft informational flags vs severe hard blockers.
    severe_flags = {
        "CLOSED",
        "ARCHIVED_REPO",
        "BLACKLISTED_REPO",
        "NON_CASH_TOKEN",
        "ZERO_REWARD",
        "UNESCROWED_PROMISE",
        "ZERO_MERGE_REPO",
        "SUSPECTED_HONEYPOT",
        "DEADLINE_PASSED",
    }
    if "CONTENT_OR_OFFLINE" in risk_flags:
        score = max(0, score - 18)
        reasons.append("偏内容/社媒或线下任务(已降权)")
    if "VOLUME_GATE_REQUIRED" in risk_flags:
        score = max(0, score - 35)
        reasons.append("存在主网交易量硬门槛(已降权)")

    # Informational flags (do not apply heavy penalty): KYC_REQUIRED, DEPOSIT:$..., handled flags
    info_flags = {"KYC_REQUIRED", "CONTENT_OR_OFFLINE", "VOLUME_GATE_REQUIRED"}
    other_penalties = [
        f
        for f in risk_flags
        if f not in severe_flags and f not in info_flags and not f.startswith("DEPOSIT:")
    ]

    if any(f in severe_flags for f in risk_flags):
        score = min(score, 10)
    elif other_penalties:
        score = max(0, score - 12 * len(other_penalties))

    item.score = max(0, min(100, int(score)))
    item.reasons = reasons
    item.risk_flags = risk_flags
    return item


def run_gh_json(args: list[str], timeout: int = 30) -> Any:
    """Run a `gh` CLI command returning JSON and decode it with UTF-8."""
    cmd = ["gh", *args]
    res = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    if res.returncode != 0:
        err = (res.stderr or res.stdout or "").strip()
        raise RuntimeError(f"gh command failed ({res.returncode}): {err[:400]}")
    out = res.stdout.strip()
    if not out:
        return {}
    return json.loads(out)


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def load_config(base_dir: Path | None = None) -> dict[str, Any]:
    root = base_dir or Path(__file__).resolve().parent
    return load_json(root / "config.json", {})


def update_seen_state(
    seen_path: Path,
    items: list[BountyItem],
    now: datetime | None = None,
) -> dict[str, dict[str, Any]]:
    """Persist seen bounty records and mark item.is_new accurately."""
    now = now or datetime.now(timezone.utc)
    now_iso = now.isoformat().replace("+00:00", "Z")
    seen: dict[str, dict[str, Any]] = load_json(seen_path, {})

    for item in items:
        key = item.url or item.id
        if key not in seen:
            item.is_new = True
            seen[key] = {
                "id": item.id,
                "title": item.title,
                "source": item.source,
                "first_seen": now_iso,
                "last_seen": now_iso,
                "status": "new",
                "last_score": item.score,
                "amount_usd": item.amount_usd,
                "currency": item.currency,
            }
        else:
            item.is_new = False
            rec = seen[key]
            rec["last_seen"] = now_iso
            rec["last_score"] = item.score
            rec["title"] = item.title
            if item.amount_usd is not None:
                rec["amount_usd"] = item.amount_usd
                rec["currency"] = item.currency

    save_json(seen_path, seen)
    return seen
