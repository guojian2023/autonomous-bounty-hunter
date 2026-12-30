"""Prepare a local dossier (and optional shallow clone) for a GitHub bounty issue.

Strictly read-only against external GitHub repositories: never posts comments or opens PRs.
"""

from __future__ import annotations

import argparse
import base64
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

from bounty_lib import load_json, run_gh_json

BASE_DIR = Path(__file__).resolve().parent
REPORTS_JSON = BASE_DIR / "reports" / "latest.json"
WORKSPACES_DIR = BASE_DIR / "workspaces"


def parse_target(target: str) -> tuple[str, str, int]:
    cleaned = target.strip()
    m_url = re.match(r"https?://github\.com/([^/]+)/([^/]+)/issues/(\d+)", cleaned)
    if m_url:
        return m_url.group(1), m_url.group(2), int(m_url.group(3))
    m_short = re.match(r"^([^/\s]+)/([^#\s]+)#(\d+)$", cleaned)
    if m_short:
        return m_short.group(1), m_short.group(2), int(m_short.group(3))
    raise ValueError(f"Unsupported target format: {target!r}. Use GitHub issue URL or owner/repo#number.")


def pick_top_github_issue() -> tuple[str, str, int, dict[str, Any]]:
    data = load_json(REPORTS_JSON, {})
    for item in data.get("selected", []):
        url = item.get("url", "")
        if "github.com/" in url and "/issues/" in url:
            owner, repo, num = parse_target(url)
            return owner, repo, num, item
    raise RuntimeError("No GitHub bounty issue found in reports/latest.json. Run scanner.py first.")


def detect_claim_rules(body: str, comments: list[dict[str, Any]], contributing: str, repo: str) -> list[str]:
    blob = "\n".join(
        [body, contributing] + [c.get("body") or "" for c in comments]
    )
    rules: list[str] = []
    if re.search(r"/attempt\b", blob, re.IGNORECASE):
        rules.append("检测到 `/attempt` 认领指令")
    if re.search(r"/claim\b", blob, re.IGNORECASE):
        rules.append("检测到 `/claim` 领奖指令")
    if re.search(r"/reward\b", blob, re.IGNORECASE):
        rules.append("检测到 Opire `/reward` 标记")
    if repo.lower() == "expensify/app" or re.search(r"\bproposal\b", blob, re.IGNORECASE):
        rules.append("可能要求先提交 Proposal（方案说明）等待维护者选中后再提 PR")
    if re.search(r"\b(assign(ed)? to|i am working on|taking this)\b", blob, re.IGNORECASE):
        rules.append("评论中出现认领/指派关键词，动工前务必人工确认是否已被占用")
    if not rules:
        rules.append("未检测到特殊 bot 认领命令，按常规 GitHub PR 流程核对 CONTRIBUTING.md")
    return rules


def fetch_open_linked_prs(owner: str, repo: str, number: int) -> list[dict[str, Any]]:
    gql = """
    query($owner: String!, $repo: String!, $num: Int!) {
      repository(owner: $owner, name: $repo) {
        issue(number: $num) {
          timelineItems(itemTypes: [CROSS_REFERENCED_EVENT], first: 30) {
            nodes {
              ... on CrossReferencedEvent {
                source {
                  ... on PullRequest {
                    number
                    title
                    state
                    url
                    author { login }
                    updatedAt
                  }
                }
              }
            }
          }
        }
      }
    }
    """
    data = run_gh_json(
        [
            "api",
            "graphql",
            "-f",
            f"query={gql}",
            "-f",
            f"owner={owner}",
            "-f",
            f"repo={repo}",
            "-F",
            f"num={number}",
        ],
        timeout=30,
    )
    nodes = (
        (((data.get("data") or {}).get("repository") or {}).get("issue") or {})
        .get("timelineItems", {})
        .get("nodes")
        or []
    )
    seen: set[str] = set()
    prs: list[dict[str, Any]] = []
    for ev in nodes:
        if not ev:
            continue
        src = ev.get("source") or {}
        if src.get("state") == "OPEN" and src.get("url") and src["url"] not in seen:
            seen.add(src["url"])
            prs.append(src)
    return prs


def fetch_contributing(owner: str, repo: str) -> str:
    for path in ("CONTRIBUTING.md", ".github/CONTRIBUTING.md"):
        try:
            res = run_gh_json(["api", f"repos/{owner}/{repo}/contents/{path}"], timeout=15)
            content = res.get("content") or ""
            if content:
                return base64.b64decode(content).decode("utf-8", errors="replace")
        except Exception:
            continue
    return ""


def detect_test_commands(repo_dir: Path) -> list[str]:
    cmds: list[str] = []
    if (repo_dir / "pytest.ini").exists() or (repo_dir / "pyproject.toml").exists() or (repo_dir / "tests").exists():
        cmds.append("pytest")
    if (repo_dir / "package.json").exists():
        cmds.append("npm test (check package.json scripts)")
    if (repo_dir / "Cargo.toml").exists():
        cmds.append("cargo test")
    if (repo_dir / "go.mod").exists():
        cmds.append("go test ./...")
    if (repo_dir / "pom.xml").exists():
        cmds.append("mvn test")
    return cmds


def prepare_workspace(
    owner: str,
    repo: str,
    number: int,
    clone: bool = False,
    dry_run: bool = False,
    scan_meta: dict[str, Any] | None = None,
) -> Path:
    slug = f"{owner}__{repo}__{number}"
    ws_dir = WORKSPACES_DIR / slug
    ws_dir.mkdir(parents=True, exist_ok=True)

    repo_info = run_gh_json(["api", f"repos/{owner}/{repo}"], timeout=20)
    issue = run_gh_json(["api", f"repos/{owner}/{repo}/issues/{number}"], timeout=20)
    comments = run_gh_json(
        ["api", f"repos/{owner}/{repo}/issues/{number}/comments?per_page=100"],
        timeout=25,
    )
    if not isinstance(comments, list):
        comments = []
    recent_comments = comments[-20:]
    open_prs = fetch_open_linked_prs(owner, repo, number)
    contributing = fetch_contributing(owner, repo)
    rules = detect_claim_rules(issue.get("body") or "", recent_comments, contributing, f"{owner}/{repo}")

    test_cmds: list[str] = []
    clone_status = "未克隆（使用了 --dry-run 或未传 --clone）"
    if clone and not dry_run:
        repo_dir = ws_dir / "repo"
        if not repo_dir.exists():
            clone_url = f"https://github.com/{owner}/{repo}.git"
            res = subprocess.run(
                ["git", "clone", "--depth", "1", clone_url, str(repo_dir)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=180,
            )
            if res.returncode != 0:
                clone_status = f"克隆失败：{(res.stderr or res.stdout)[:300]}"
            else:
                clone_status = f"已浅克隆至 `{repo_dir}`"
                test_cmds = detect_test_commands(repo_dir)
        else:
            clone_status = f"本地仓库已存在：`{repo_dir}`"
            test_cmds = detect_test_commands(repo_dir)

    labels = [l.get("name", "") for l in (issue.get("labels") or []) if l.get("name")]
    assignees = [a.get("login", "") for a in (issue.get("assignees") or []) if a.get("login")]

    lines: list[str] = [
        f"# 赏金作战档案：{owner}/{repo}#{number}",
        "",
        "## 基本信息",
        f"- 标题：{issue.get('title', '')}",
        f"- 链接：{issue.get('html_url', '')}",
        f"- 状态：`{issue.get('state', '')}`（创建于 {str(issue.get('created_at', ''))[:10]}，更新于 {str(issue.get('updated_at', ''))[:10]}）",
        f"- 仓库信息：默认分支 `{repo_info.get('default_branch', 'main')}` / ★{repo_info.get('stargazers_count', 0)} / 主语言 `{repo_info.get('language') or 'Unknown'}` / 归档 `{repo_info.get('archived', False)}`",
        f"- 标签：{', '.join(f'`{l}`' for l in labels) if labels else '无'}",
        f"- 指派人：{', '.join(f'@{a}' for a in assignees) if assignees else '无'}",
    ]
    if scan_meta:
        lines.append(
            f"- 扫描器评分：**{scan_meta.get('score')}**（金额：{scan_meta.get('amount_usd')} {scan_meta.get('currency')}，通道：{scan_meta.get('payout_rail')}）"
        )
    lines.extend(
        [
            f"- 克隆状态：{clone_status}",
            f"- 检测到测试命令：{', '.join(f'`{c}`' for c in test_cmds) if test_cmds else '待克隆后检测'}",
            "",
            "## 认领与流程检查",
        ]
    )
    for r in rules:
        lines.append(f"- {r}")

    lines.extend(
        [
            "",
            f"## 开放关联 PR（共 {len(open_prs)} 个）",
        ]
    )
    if open_prs:
        for pr in open_prs:
            author = ((pr.get("author") or {}).get("login")) or "unknown"
            lines.append(
                f"- [#{pr['number']} {pr.get('title', '')}]({pr['url']}) — @{author}（更新于 {str(pr.get('updatedAt', ''))[:10]}）"
            )
    else:
        lines.append("- 当前无开放关联 PR（竞争窗口良好）")

    lines.extend(
        [
            "",
            "## Issue 正文",
            "",
            (issue.get("body") or "_（正文为空）_").strip(),
            "",
            f"## 最近评论（展示 {len(recent_comments)} / {len(comments)} 条）",
            "",
        ]
    )
    if recent_comments:
        for c in recent_comments:
            user = ((c.get("user") or {}).get("login")) or "unknown"
            ts = str(c.get("created_at", ""))[:10]
            body_snip = (c.get("body") or "").strip()
            if len(body_snip) > 1000:
                body_snip = body_snip[:1000] + "\n...（已截断）"
            lines.append(f"### @{user} ({ts})")
            lines.append(body_snip)
            lines.append("")
    else:
        lines.append("_（暂无评论）_")
        lines.append("")

    if contributing:
        snip = contributing.strip()
        if len(snip) > 2500:
            snip = snip[:2500] + "\n...（CONTRIBUTING.md 已截断）"
        lines.extend(["## CONTRIBUTING.md 摘要", "", snip, ""])

    lines.extend(
        [
            "---",
            "> 人工门禁提醒：本工具未向目标仓库发送任何评论、fork 或 PR。修复并跑通全部测试后，请人工审阅 diff 再决定是否提交。",
        ]
    )

    dossier_path = ws_dir / "DOSSIER.md"
    dossier_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return dossier_path


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="Prepare dossier and workspace for a GitHub bounty issue")
    parser.add_argument("target", nargs="?", help="GitHub issue URL or owner/repo#number")
    parser.add_argument("--pick-top", action="store_true", help="Pick rank #1 GitHub issue from reports/latest.json")
    parser.add_argument("--clone", action="store_true", help="Shallow-clone the repository into workspace/repo")
    parser.add_argument("--dry-run", action="store_true", help="Only generate DOSSIER.md, skip cloning")
    args = parser.parse_args()

    scan_meta: dict[str, Any] | None = None
    if args.pick_top:
        owner, repo, number, scan_meta = pick_top_github_issue()
    elif args.target:
        owner, repo, number = parse_target(args.target)
    else:
        parser.error("Provide a target issue URL/ref or pass --pick-top")
        return 2

    dossier = prepare_workspace(
        owner,
        repo,
        number,
        clone=args.clone,
        dry_run=args.dry_run,
        scan_meta=scan_meta,
    )
    print(f"Dossier generated: {dossier}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
