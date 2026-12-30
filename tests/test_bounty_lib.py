"""Unit tests for bounty_lib reward parsing, anti-bait filtering, scoring, and seen state."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bounty_lib import (
    BountyItem,
    detect_unescrowed_promise,
    detect_volume_gate,
    parse_reward,
    score_bounty,
    update_seen_state,
)


BASE_CONFIG = {
    "preferred_languages": ["Python", "TypeScript", "JavaScript", "Java", "Go", "Rust", "Solidity"],
    "min_stars": 20,
    "min_amount_usd": 30,
    "max_comments": 50,
    "expensify_max_comments": 200,
    "max_open_prs": 2,
    "cash_currencies": ["USD", "USDC", "USDT", "USDG", "DAI", "ETH", "SOL", "EUR"],
    "blacklisted_repos": ["Scottcjn/rustchain-bounties", "UnsafeLabs/Bounty-Hunters"],
    "payout_channels": {
        "cantina_usdc": True,
        "superteam_usdc": True,
        "opire_crypto": True,
        "github_direct": True,
        "expensify_upwork": False,
    },
}

NOW = datetime(2026, 12, 30, 12, 0, 0, tzinfo=timezone.utc)


class TestParseReward(unittest.TestCase):
    def test_dollar_amounts(self) -> None:
        self.assertEqual(parse_reward("Fix bug $250"), (250.0, "USD"))
        self.assertEqual(parse_reward("[$175] iOS modal bug"), (175.0, "USD"))
        self.assertEqual(parse_reward("Big bounty $1.5k"), (1500.0, "USD"))
        self.assertEqual(parse_reward("Reward in label", ["bounty", "$100"]), (100.0, "USD"))

    def test_stablecoins_and_major_crypto(self) -> None:
        self.assertEqual(parse_reward("Escrowed 500 USDC for feature"), (500.0, "USDC"))
        self.assertEqual(parse_reward("750 USDG creator challenge"), (750.0, "USDG"))
        self.assertEqual(parse_reward("Pays €200 on merge"), (200.0, "EUR"))
        self.assertEqual(parse_reward("Reward: 0.5 ETH on merge"), (0.5, "ETH"))
        self.assertEqual(parse_reward("Bounty 2 SOL"), (2.0, "SOL"))
        self.assertEqual(parse_reward("Pool 1000 DAI"), (1000.0, "DAI"))

    def test_non_cash_token_detected(self) -> None:
        self.assertEqual(parse_reward("[BOUNTY: 35 RTC] Audit payout pipeline"), (None, "NON_CASH_TOKEN"))
        self.assertEqual(parse_reward("Win 500 points for docs"), (None, "NON_CASH_TOKEN"))

    def test_zero_reward_detected(self) -> None:
        self.assertEqual(parse_reward("[Bounty][$0][content] Fill missing sections"), (0.0, "USD"))
        self.assertEqual(parse_reward("Reward: 0 USDC"), (0.0, "USD"))


class TestScoreBounty(unittest.TestCase):
    def test_ideal_bounty_scores_high(self) -> None:
        item = BountyItem(
            id="gh:org/repo#1",
            source="github",
            repo="org/repo",
            issue_number=1,
            title="[$250] Fix parser edge case",
            url="https://github.com/org/repo/issues/1",
            amount_usd=250.0,
            currency="USD",
            payout_rail="github_direct",
            stars=320,
            language="Python",
            comments=2,
            open_prs=0,
            assignees=0,
            created_at="2026-12-29T10:00:00Z",
            updated_at="2026-12-30T08:00:00Z",
        )
        scored = score_bounty(item, BASE_CONFIG, now=NOW)
        self.assertGreaterEqual(scored.score, 85)
        self.assertEqual(scored.risk_flags, [])

    def test_blacklist_and_non_cash_sink(self) -> None:
        blacklisted = BountyItem(
            id="gh:bad",
            source="github",
            repo="Scottcjn/rustchain-bounties",
            issue_number=1,
            title="$100 test",
            url="https://github.com/Scottcjn/rustchain-bounties/issues/1",
            amount_usd=100.0,
            currency="USD",
            stars=500,
            language="Python",
            created_at="2026-12-29T00:00:00Z",
        )
        score_bounty(blacklisted, BASE_CONFIG, now=NOW)
        self.assertIn("BLACKLISTED_REPO", blacklisted.risk_flags)
        self.assertLessEqual(blacklisted.score, 10)

        non_cash = BountyItem(
            id="gh:rtc",
            source="github",
            repo="some/repo",
            issue_number=2,
            title="35 RTC bounty",
            url="https://github.com/some/repo/issues/2",
            amount_usd=None,
            currency="NON_CASH_TOKEN",
            stars=100,
            language="Python",
            created_at="2026-12-29T00:00:00Z",
        )
        score_bounty(non_cash, BASE_CONFIG, now=NOW)
        self.assertIn("NON_CASH_TOKEN", non_cash.risk_flags)
        self.assertLessEqual(non_cash.score, 10)

    def test_unescrowed_promise_and_zero_merge_sink(self) -> None:
        self.assertTrue(detect_unescrowed_promise("owner-approved commitment, not escrowed or paid."))
        unescrowed = BountyItem(
            id="gh:u#1",
            source="github",
            repo="some/repo",
            issue_number=1,
            title="0.25 SOL research task",
            url="https://github.com/some/repo/issues/1",
            amount_usd=0.25,
            currency="SOL",
            stars=160,
            language="Python",
            created_at="2026-12-28T00:00:00Z",
            body_snippet="0.25 SOL or USDC equivalent; owner-approved commitment, not escrowed or paid.",
        )
        score_bounty(unescrowed, BASE_CONFIG, now=NOW)
        self.assertIn("UNESCROWED_PROMISE", unescrowed.risk_flags)
        self.assertLessEqual(unescrowed.score, 10)

        zero_merge = BountyItem(
            id="gh:zm#2",
            source="github",
            repo="fake/repo",
            issue_number=2,
            title="$450 feature",
            url="https://github.com/fake/repo/issues/2",
            amount_usd=450.0,
            currency="USD",
            stars=80,
            language="TypeScript",
            created_at="2026-12-28T00:00:00Z",
            extra_flags=["ZERO_MERGE_REPO"],
        )
        score_bounty(zero_merge, BASE_CONFIG, now=NOW)
        self.assertIn("ZERO_MERGE_REPO", zero_merge.risk_flags)
        self.assertLessEqual(zero_merge.score, 10)

    def test_payout_disabled_and_content_demoted(self) -> None:
        exp = BountyItem(
            id="exp:1",
            source="expensify",
            repo="Expensify/App",
            issue_number=1,
            title="[$250] bug",
            url="https://github.com/Expensify/App/issues/1",
            amount_usd=250.0,
            currency="USD",
            payout_rail="expensify_upwork",
            stars=5000,
            language="TypeScript",
            created_at="2026-12-29T00:00:00Z",
        )
        score_bounty(exp, BASE_CONFIG, now=NOW)
        self.assertIn("PAYOUT_DISABLED:expensify_upwork", exp.risk_flags)

        code_item = BountyItem(
            id="st:code",
            source="superteam",
            repo="Superteam Earn",
            issue_number=None,
            title="Build & Route Challenge",
            url="https://earn.superteam.fun/listings/bounty/code",
            amount_usd=5000.0,
            currency="USDC",
            payout_rail="superteam_usdc",
            language="Rust",
            deadline="2027-01-11T00:00:00Z",
            category="code",
        )
        content_item = BountyItem(
            id="st:content",
            source="superteam",
            repo="Superteam Earn",
            issue_number=None,
            title="Creator Challenge",
            url="https://earn.superteam.fun/listings/bounty/content",
            amount_usd=5000.0,
            currency="USDC",
            payout_rail="superteam_usdc",
            language="Rust",
            deadline="2027-01-11T00:00:00Z",
            category="content",
            extra_flags=["CONTENT_OR_OFFLINE"],
        )
        score_bounty(code_item, BASE_CONFIG, now=NOW)
        score_bounty(content_item, BASE_CONFIG, now=NOW)
        self.assertEqual(code_item.score - content_item.score, 18)

    def test_honeypot_low_star_high_reward(self) -> None:
        trap = BountyItem(
            id="gh:trap",
            source="github",
            repo="unknown/tiny",
            issue_number=9,
            title="[Bounty $5000] Quick fix",
            url="https://github.com/unknown/tiny/issues/9",
            amount_usd=5000.0,
            currency="USD",
            stars=3,
            language="Python",
            created_at="2026-12-29T00:00:00Z",
        )
        score_bounty(trap, BASE_CONFIG, now=NOW)
        self.assertIn("SUSPECTED_HONEYPOT", trap.risk_flags)
        self.assertLessEqual(trap.score, 10)

    def test_pr_competition_penalty(self) -> None:
        base_kwargs = dict(
            source="github",
            repo="org/repo",
            title="[$200] Feature",
            amount_usd=200.0,
            currency="USD",
            stars=150,
            language="TypeScript",
            comments=4,
            created_at="2026-12-28T00:00:00Z",
            updated_at="2026-12-29T00:00:00Z",
        )
        no_pr = score_bounty(
            BountyItem(id="1", issue_number=1, url="https://github.com/org/repo/issues/1", open_prs=0, **base_kwargs),
            BASE_CONFIG,
            now=NOW,
        )
        crowded = score_bounty(
            BountyItem(id="2", issue_number=2, url="https://github.com/org/repo/issues/2", open_prs=4, **base_kwargs),
            BASE_CONFIG,
            now=NOW,
        )
        self.assertGreater(no_pr.score, crowded.score + 30)
        self.assertTrue(any(f.startswith("HIGH_PR_COMPETITION:") for f in crowded.risk_flags))

    def test_unix_timestamp_in_created_at(self) -> None:
        item = BountyItem(
            id="opire:1",
            source="opire",
            repo="org/repo",
            issue_number=10,
            title="Opire task",
            url="https://github.com/org/repo/issues/10",
            amount_usd=150.0,
            currency="USD",
            payout_rail="opire_crypto",
            stars=80,
            language="Python",
            comments=2,
            open_prs=0,
            created_at=1767000000000,  # type: ignore[arg-type]
            updated_at=1767050000,  # type: ignore[arg-type]
        )
        scored = score_bounty(item, BASE_CONFIG, now=NOW)
        self.assertGreater(scored.score, 40)


    def test_volume_gate_and_deposit_info_flag(self) -> None:
        self.assertTrue(
            detect_volume_gate(
                "NOTE: If your product does not generate at least $100,000 of transaction volume, you will not qualify."
            )
        )
        base = BountyItem(
            id="st:base",
            source="superteam",
            repo="Superteam Earn",
            issue_number=None,
            title="Build Challenge",
            url="https://earn.superteam.fun/listings/bounty/base",
            amount_usd=5000.0,
            currency="USDC",
            payout_rail="superteam_usdc",
            language="Rust",
            deadline="2027-01-11T00:00:00Z",
        )
        gated = BountyItem(
            id="st:gated",
            source="superteam",
            repo="Superteam Earn",
            issue_number=None,
            title="Build Challenge",
            url="https://earn.superteam.fun/listings/bounty/gated",
            amount_usd=5000.0,
            currency="USDC",
            payout_rail="superteam_usdc",
            language="Rust",
            deadline="2027-01-11T00:00:00Z",
            body_snippet="ONLY PRODUCTION VOLUME IS COUNTED.",
        )
        score_bounty(base, BASE_CONFIG, now=NOW)
        score_bounty(gated, BASE_CONFIG, now=NOW)
        self.assertIn("VOLUME_GATE_REQUIRED", gated.risk_flags)
        self.assertEqual(base.score - gated.score, 35)

        cantina_free = BountyItem(
            id="c:1",
            source="cantina",
            repo="Cantina/a",
            issue_number=None,
            title="[漏洞赏金] A",
            url="https://cantina.xyz/bounties/1",
            amount_usd=100000.0,
            currency="USDC",
            payout_rail="cantina_usdc",
            language="Solidity",
            created_at="2026-12-01T00:00:00Z",
        )
        cantina_dep = BountyItem(
            id="c:2",
            source="cantina",
            repo="Cantina/b",
            issue_number=None,
            title="[漏洞赏金] B",
            url="https://cantina.xyz/bounties/2",
            amount_usd=100000.0,
            currency="USDC",
            payout_rail="cantina_usdc",
            language="Solidity",
            created_at="2026-12-01T00:00:00Z",
            extra_flags=["DEPOSIT:$5", "KYC_REQUIRED"],
        )
        score_bounty(cantina_free, BASE_CONFIG, now=NOW)
        score_bounty(cantina_dep, BASE_CONFIG, now=NOW)
        self.assertEqual(cantina_free.score, cantina_dep.score)


class TestSeenState(unittest.TestCase):
    def test_dedup_and_is_new(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            seen_path = Path(tmp) / "seen.json"
            item = BountyItem(
                id="gh:a#1",
                source="github",
                repo="org/a",
                issue_number=1,
                title="[$100] Bug",
                url="https://github.com/org/a/issues/1",
                amount_usd=100.0,
                currency="USD",
                score=80,
            )
            update_seen_state(seen_path, [item], now=NOW)
            self.assertTrue(item.is_new)

            item2 = BountyItem(
                id="gh:a#1",
                source="github",
                repo="org/a",
                issue_number=1,
                title="[$100] Bug",
                url="https://github.com/org/a/issues/1",
                amount_usd=100.0,
                currency="USD",
                score=78,
            )
            update_seen_state(seen_path, [item2], now=NOW)
            self.assertFalse(item2.is_new)


if __name__ == "__main__":
    unittest.main()
