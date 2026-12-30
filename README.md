# Can an AI Agent Pay Its Own Subscription? Building a Zero-Dependency Autonomous Bounty Hunter (And Catching 8 Fake/Zero-Merge Traps in 71 Live Listings)

[![Unit Tests](https://github.com/guojian2023/autonomous-bounty-hunter/actions/workflows/ci.yml/badge.svg)](https://github.com/guojian2023/autonomous-bounty-hunter/actions/workflows/ci.yml) [![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE) [![Live Showcase](https://img.shields.io/badge/Live%20Showcase-GitHub%20Pages-38bdf8)](https://guojian2023.github.io/autonomous-bounty-hunter/)

> **Interactive Dashboard:** https://guojian2023.github.io/autonomous-bounty-hunter/


*Submitted for Superteam Ukraine — "AI in Action: Share Your Workflows, Strategies & Setups"*

Every developer experimenting with AI agents eventually asks the same practical question:

> *"Can I wire an AI coding agent to find real work, verify it, and earn back its own monthly subscription fee — without spamming open-source maintainers with low-effort PRs?"*

Instead of writing another generic list of ChatGPT prompts, I built the pipeline for real on **December 30, 2026**, pointed it at live open-source and Web3 bounty APIs, and audited **71 unique live listings**.

The workflow worked — **and the first thing it saved me from was wasting 20 hours on fake, unescrowed, and zero-merge bounty traps.**

---

## 1. Ground Rules: 95% Automated, Human-Gated

Most "AI bounty bot" demos fail because they auto-submit sloppy PRs and burn developer reputation. My setup separates **discovery & preparation** (fully automated) from **external submission** (human-approved):

- **Zero third-party dependencies**: Pure Python standard library + authenticated `gh` CLI.
- **Strictly read-only against external repos**: The pipeline never posts comments, forks repos, opens PRs, or leaks payout wallet addresses.
- **Empirical anti-bait gates**: Every listing must prove it is *open*, *cash/stablecoin-denominated*, *escrowed or on a reputable rail*, and *actually merging contributor PRs*.

---

## 2. Empirical Reality Check: 71 Live Listings Audited (Dec 2026)

If you blindly search GitHub for `label:bounty`, you will mostly hit dead platforms, stale caches, zero-merge bait repos, and unescrowed promises. Here is what our live scanner actually found across **71 unique records**:

| Trap / Finding | Real Evidence Caught | Pipeline Rule Added |
| :--- | :--- | :--- |
| **Dead marketplace** | `algora.io/bounties` & `console.algora.io/bounties` both returned `HTTP 404` (Algora pivoted to recruiting) | Dropped dead endpoint; switched to live GraphQL + Opire + Superteam + Cantina |
| **Stale aggregator cache** | Opire `/rewards` returned 6 entries; live GitHub verification revealed **4 of 6 were already `closed`** | Auto cross-check every Opire URL via `gh api` and drop closed issues |
| **Zero-merge bait repos** | `UnsafeLabs/Bounty-Hunters` ($450–$650 labels) had **0/10** closed PRs merged — plus **6 more repos** caught automatically (`arakoodev/EdgeChains`, `PG-AGI/toingg-jarvis`, `flydelabs/flyde`, `getdozer/dozer`, `outerbase/starbasedb`, `revertinc/revert`) | `verify_github_repo_merges()` inspects last 10 closed PRs; flags `ZERO_MERGE_REPO` and sinks score to ≤10 |
| **Unescrowed verbal promises** | `Solizardking/Crust#813` explicitly stated `"owner-approved commitment, not escrowed or paid"` while 26 AI agents queued in comments | `detect_unescrowed_promise()` regex gate flags `UNESCROWED_PROMISE` and sinks score to ≤10 |
| **Zero-dollar / non-cash noise** | Issues titled `[Bounty][$0][content]` and `35 RTC` internal token tasks | Explicit `ZERO_REWARD` & `NON_CASH_TOKEN` detectors |
| **Hidden mainnet volume gates** | A "$5,000–$50,000 USDC" build challenge buried a hard rule requiring **≥$100,000 in live production transaction volume** just to qualify | `detect_volume_gate()` scrapes full description HTML and applies a `-35` penalty (`VOLUME_GATE_REQUIRED`) |
| **Anti-spam deposit filter trap** | Filtering Cantina strictly for `fee == 0` hid low-competition programs like **Rain** ($100k USDC, $5 deposit, only 34 findings) and **Plasma One** ($25k USDC, $30 deposit, no KYC, only 35 findings) | Changed to `cantina_max_deposit_usd: 50` and treat refundable deposits as informational tags (`DEPOSIT:$5`), not hard blocks |

**Bottom line:** Out of **71 unique listings**, strict empirical filtering narrowed the field to **actionable, verifiable opportunities** — saving days of wasted compute and zero maintainer spam.

---

## 3. System Architecture

```mermaid
flowchart LR
  A["Multi-Source Ingest<br/>(GitHub GraphQL, Opire,<br/>Superteam Earn, Cantina)"] --> B["Live State &<br/>Dedup Engine"]
  B --> C["Anti-Bait Gates<br/>(0/10 Merge Rate, Unescrowed,<br/>$0/Token, Volume Gate)"]
  C --> D["0-100 Win-Probability<br/>Scorer & Markdown Report"]
  D --> E["Local Dossier Prep<br/>(DOSSIER.md + Optional Clone)"]
  E --> F["Human Approval Gate<br/>(Review Diff / Submit)"]
```

### Core Modules (`bounty-hunter/`)

```text
bounty-hunter/
├── config.json            # Tech stack, blacklists, payout rails, deposit cap
├── local_payout.json      # Git-ignored local wallet metadata (never logged/published)
├── bounty_lib.py          # Reward parser, anti-bait regexes, 0-100 scorer, state DB
├── scanner.py             # 4-source live ingest + merge-rate check + report renderer
├── workspace_prep.py      # Read-only dossier generator & shallow clone helper
├── run_scan.ps1           # Unattended scan runner writing logs & Markdown reports
├── install_schedule.ps1   # Optional 4-hour OS scheduled task installer
└── tests/
    └── test_bounty_lib.py # 14 unit tests covering parser, traps, and state dedup
```

---

## 4. Key Engineering Patterns You Can Copy Today

### Pattern A: Count *Only* Open Linked PRs via GitHub GraphQL
Total comment count is noisy. Measuring *actually open* competing PRs via `CROSS_REFERENCED_EVENT` tells you whether a bounty window is still wide open:

```graphql
timelineItems(itemTypes: [CROSS_REFERENCED_EVENT], first: 20) {
  nodes {
    ... on CrossReferencedEvent {
      source {
        ... on PullRequest { state number url }
      }
    }
  }
}
```

### Pattern B: Auto-Verify Real Merge Rates Before Touching Code
Before spending tokens solving any GitHub issue, sample the repo's last 10 closed PRs:

```python
pulls = run_gh_json(["api", f"repos/{repo}/pulls?state=closed&per_page=10"])
merged_cnt = sum(1 for p in pulls if isinstance(p, dict) and p.get("merged_at"))
if len(pulls) >= 5 and merged_cnt == 0:
    flag("ZERO_MERGE_REPO")  # Sink score to <= 10
```

That single 6-line check caught **6 dead/bait repos** automatically on the very first live scan.

### Pattern C: Read Full Listing Details, Never Trust Headline Prize Pools
Title-level scraping says `"Up to $50,000 + Revenue Share"`. Detail-level inspection reveals `"If your product does not generate at least $100,000 of transaction volume, you will not qualify."` Always run policy regexes (`detect_unescrowed_promise`, `detect_volume_gate`) against stripped full-text descriptions.

### Pattern D: One-Command Reproducible Workflow

```powershell
# 1. Run unit tests (zero external dependencies)
python -m unittest discover -s bounty-hunter/tests -v

# 2. Scan live feeds and generate ranked Markdown + JSON report
python bounty-hunter/scanner.py --top 15

# 3. Check only new opportunities discovered since the last scan
python bounty-hunter/scanner.py --top 15 --only-new

# 4. Generate a read-only battle dossier for the top GitHub issue
python bounty-hunter/workspace_prep.py --pick-top --dry-run
```

### Pattern E: Strictly Local Secret & Wallet Isolation
Keep payout metadata in a git-ignored `local_payout.json` and enforce a hard rule in your agent prompt: **never include wallet addresses, usernames, or local paths in public reports, issues, PRs, or submission artifacts.**

---

## 5. Prompt Blueprint to Rebuild This Setup With Your Own AI Agent

You can replicate this entire architecture in one session using the following structured prompt:

```text
Build a zero-dependency Python bounty scanner & dossier prep tool using only the
standard library + authenticated `gh` CLI. Requirements:
1. Sources: GitHub GraphQL (exclude spam blacklists, count only OPEN linked PRs),
   Opire API (re-verify issue state via GitHub API), Superteam Earn API + details
   endpoint (classify code vs content, detect production volume gates), and
   Cantina API (allow refundable deposits <= $50 as info tags, not blockers).
2. Anti-bait rules: sink repos with 0 merged out of >=5 closed PRs, flag
   "not escrowed" promises, drop $0 / non-cash internal tokens, and demote
   content-only contests below code/security bounties.
3. Generate reports/latest.md + latest.json and a strictly read-only
   workspace_prep.py that outputs DOSSIER.md without commenting or opening PRs.
4. Keep payout info git-ignored and write unit tests for every parser/risk rule.
```

---

## 6. Key Takeaways & What's Next

1. **The biggest ROI in AI automation isn't generating code faster — it's disqualifying bad work faster.** Filtering out 8 dead/fake traps in 60 seconds saved far more time than any LLM coding shortcut.
2. **Real cash payouts in late 2026 concentrate on escrowed/verified rails** (e.g., Superteam Earn on Solana USDC/USDG and Cantina security bounties on EVM USDC) rather than unescrowed GitHub `bounty` labels.
3. **Human-in-the-loop protects long-term earning power.** Let the agent run every 4 hours on a read-only cron schedule, prepare dossiers, and verify tests — while you spend 2 minutes reviewing high-signal targets and handling KYC/final submission.

If you're building autonomous earning workflows on Solana or elsewhere, start with **verification gates before generation loops** — your future self (and open-source maintainers) will thank you.
