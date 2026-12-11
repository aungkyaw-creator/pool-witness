from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from pool_witness import (
    Candle,
    CoinGecko,
    DataError,
    Evidence,
    Policy,
    SOL_MINT,
    decide,
    parse_candles,
    parse_snapshot,
    read_baseline,
    render,
    run_once,
    valid_solana_address,
)


USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
POOL_A = "11111111111111111111111111111111"
POOL_B = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
POOL_C = "ComputeBudget111111111111111111111111111111"
START = datetime(2026, 12, 11, 8, tzinfo=timezone.utc)
POLICY = Policy(Decimal("25000"), Decimal("20"), Decimal("50"))
SOURCE = "https://pro-api.coingecko.com/api/v3/onchain/networks/solana/tokens/example/pools"


def fixture_pool(address, reserve, dex, mint_price, *, quote=False, volume="1900"):
    mint_id = {"data": {"id": f"solana_{SOL_MINT}"}}
    other_id = {"data": {"id": f"solana_{USDC}"}}
    return {
        "attributes": {
            "address": address,
            "name": "Example pair",
            "base_token_price_usd": "1" if quote else mint_price,
            "quote_token_price_usd": mint_price if quote else "1",
            "reserve_in_usd": reserve,
            "volume_usd": {"h1": volume},
        },
        "relationships": {
            "base_token": other_id if quote else mint_id,
            "quote_token": mint_id if quote else other_id,
            "dex": {"data": {"id": dex}},
        },
    }


def fixture_snapshot(*pools, at=START):
    return parse_snapshot({"data": list(pools), "included": [{
        "id": f"solana_{SOL_MINT}",
        "attributes": {"symbol": "SOL"},
    }]}, SOL_MINT, at, SOURCE)


class SnapshotTests(unittest.TestCase):
    def test_validates_solana_pubkeys(self):
        for address in (SOL_MINT, USDC, POOL_A, POOL_B, POOL_C):
            with self.subTest(address=address):
                self.assertTrue(valid_solana_address(address))
        for address in ("1" * 33, "z" * 44, "0" * 44, "0x1234", SOL_MINT + "/"):
            with self.subTest(address=address):
                self.assertFalse(valid_solana_address(address))

    def test_identifies_mint_side_and_skips_duplicates_and_missing_reserve(self):
        base = fixture_pool(POOL_A, "32000", "one", "140")
        quote = fixture_pool(POOL_B, "71000", "two", "141", quote=True)
        missing_reserve = fixture_pool(POOL_C, None, "three", "142")
        snapshot = fixture_snapshot(base, quote, quote, missing_reserve)
        self.assertEqual(snapshot.pool_rows, 4)
        self.assertEqual([(pool.address, pool.price) for pool in snapshot.pools], [
            (POOL_B, Decimal("141")), (POOL_A, Decimal("140")),
        ])

    def test_rejects_invalid_nonempty_sample(self):
        with self.assertRaises(DataError):
            fixture_snapshot(fixture_pool(POOL_A, "NaN", "one", "140"))


class PolicyTests(unittest.TestCase):
    def test_investigates_matched_pool_drawdown_without_counting_missing_pools(self):
        baseline = fixture_snapshot(
            fixture_pool(POOL_A, "150000", "one", "140"),
            fixture_pool(POOL_B, "90000", "two", "140"),
        )
        snapshot = fixture_snapshot(
            fixture_pool(POOL_A, "105000", "one", "140"),
            fixture_pool(POOL_C, "80000", "three", "140"),
            at=START + timedelta(minutes=5),
        )
        decision = decide(snapshot, baseline, POLICY)
        self.assertEqual(decision.status, "Reserve drop")
        self.assertEqual(decision.drawdowns[0].amount, Decimal("45000"))
        self.assertEqual([target.address for target in decision.targets], [POOL_A])
        self.assertIn("1 prior pools", decision.baseline_note)

    def test_price_comparison_uses_distinct_active_venues(self):
        snapshot = fixture_snapshot(
            fixture_pool(POOL_A, "150000", "one", "100"),
            fixture_pool(POOL_B, "90000", "one", "130"),
            fixture_pool(POOL_C, "80000", "two", "101", quote=True),
        )
        decision = decide(snapshot, None, POLICY)
        self.assertEqual(decision.status, "Cross-DEX price gap")
        self.assertEqual(decision.spread.venues, 2)
        self.assertEqual([target.address for target in decision.targets], [POOL_A, POOL_C])

    def test_omits_price_when_second_dex_has_no_recent_activity(self):
        snapshot = fixture_snapshot(
            fixture_pool(POOL_A, "150000", "one", "100"),
            fixture_pool(POOL_B, "90000", "two", "300", volume="0"),
        )
        decision = decide(snapshot, None, POLICY)
        self.assertIsNone(decision.spread)
        self.assertEqual([target.address for target in decision.targets], [POOL_A])

    def test_too_recent_comparison_does_not_overwrite_baseline(self):
        sample = fixture_pool(POOL_A, "150000", "one", "100")
        baseline = fixture_snapshot(sample)
        snapshot = fixture_snapshot(sample, at=START + timedelta(seconds=90))
        decision = decide(snapshot, baseline, POLICY)
        self.assertFalse(decision.store_baseline)
        self.assertFalse(decision.targets)

    def test_empty_result_preserves_existing_baseline(self):
        baseline = fixture_snapshot(fixture_pool(POOL_A, "150000", "one", "100"))
        decision = decide(fixture_snapshot(at=START + timedelta(minutes=10)), baseline, POLICY)
        self.assertEqual(decision.status, "No pool data")
        self.assertFalse(decision.store_baseline)

    def test_candle_parser_excludes_open_hour_and_bad_values(self):
        hour = int(START.timestamp())
        candles = parse_candles({"data": {"attributes": {"ohlcv_list": [
            [hour, 2, 2, 2, 2, 4],
            [hour - 3600, 1, 1, 1, 1.1, 3],
            [hour - 7200, 1, 1, 1, "NaN", 3],
            [hour - 3600 * 10, 1, 1, 1, 2, 3],
        ]}}}, hour - 1)
        self.assertEqual(candles, (Candle(hour - 3600, Decimal("1.1"), Decimal(3)),))


class EndToEndTests(unittest.TestCase):
    def test_report_state_reuse_and_partial_history_failure(self):
        first = fixture_snapshot(fixture_pool(POOL_A, "150000", "one", "100"))
        second = fixture_snapshot(
            fixture_pool(POOL_A, "90000", "one", "99"),
            at=START + timedelta(minutes=3),
        )
        source = CoinGecko("analyst", "synthetic-test-key")
        with TemporaryDirectory() as directory:
            state_dir = Path(directory) / "state"
            output = Path(directory) / "report.md"
            def failing_history(pool, snapshot):
                return Evidence(pool, SOURCE, error="HTTP 429 from CoinGecko")

            with patch.object(source, "snapshot", side_effect=[first, second, DataError("HTTP 503")]):
                with patch.object(source, "evidence", side_effect=failing_history):
                    first_report = run_once(source, SOL_MINT, state_dir, POLICY, output)
                    second_report = run_once(source, SOL_MINT, state_dir, POLICY, output)
                    with self.assertRaisesRegex(DataError, "HTTP 503"):
                        run_once(source, SOL_MINT, state_dir, POLICY, output)

            self.assertIn("fresh baseline", first_report)
            self.assertIn("Reserve drop", second_report)
            self.assertIn("$150,000.00 to $90,000.00", second_report)
            self.assertIn("History unavailable", second_report)
            self.assertEqual(read_baseline(state_dir / f"{SOL_MINT}.json", SOL_MINT), second)
            self.assertEqual(output.read_text(), second_report)
            self.assertNotIn("synthetic-test-key", second_report)

    def test_compares_two_history_records_at_shared_close(self):
        snapshot = fixture_snapshot(
            fixture_pool(POOL_A, "70000", "one", "100"),
            fixture_pool(POOL_B, "50000", "two", "102", quote=True),
        )
        decision = decide(snapshot, None, POLICY)
        hour = int(START.timestamp()) - 3600
        evidence = (
            Evidence(decision.targets[0], SOURCE, (Candle(hour, Decimal("100"), Decimal("1000")),)),
            Evidence(decision.targets[1], SOURCE, (
                Candle(hour - 3600, Decimal("107"), Decimal("2000")),
                Candle(hour, Decimal("101"), Decimal("3000")),
            )),
        )
        self.assertIn("Latest shared closed hour: 99.5 bps", render(snapshot, POLICY, decision, evidence))


if __name__ == "__main__":
    unittest.main()
