"""Investigate Solana pool changes using the CoinGecko Onchain API."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import fcntl
import json
import os
from pathlib import Path
import re
from statistics import median
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener


SOL_MINT = "So11111111111111111111111111111111111111112"
BASE58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
PROVIDERS = {
    "analyst": ("https://pro-api.coingecko.com/api/v3", "x-cg-pro-api-key"),
    "demo": ("https://api.coingecko.com/api/v3", "x-cg-demo-api-key"),
}
MIN_BASELINE_AGE = timedelta(minutes=2)
MAX_BASELINE_AGE = timedelta(hours=6)
MIN_HOURLY_VOLUME = Decimal("1000")
MAX_RESPONSE_BYTES = 2_000_000
SOURCE_CREDIT = "On-chain data powered by CoinGecko API (https://www.coingecko.com/en/api)"


class DataError(Exception):
    """A request or response could not be used as evidence."""


@dataclass(frozen=True)
class Pool:
    address: str
    name: str
    dex: str
    reserve: Decimal
    price: Decimal | None
    hourly_volume: Decimal | None


@dataclass(frozen=True)
class Snapshot:
    mint: str
    symbol: str
    timestamp: datetime
    source: str
    pool_rows: int
    pools: tuple[Pool, ...]


@dataclass(frozen=True)
class Policy:
    reserve_floor: Decimal
    drawdown_pct: Decimal
    spread_bps: Decimal


@dataclass(frozen=True)
class Drawdown:
    pool: Pool
    prior_reserve: Decimal
    percent: Decimal

    @property
    def amount(self) -> Decimal:
        return self.prior_reserve - self.pool.reserve


@dataclass(frozen=True)
class Spread:
    low: Pool
    high: Pool
    bps: Decimal
    venues: int


@dataclass(frozen=True)
class Decision:
    status: str
    explanation: str
    baseline_note: str
    store_baseline: bool
    targets: tuple[Pool, ...]
    drawdowns: tuple[Drawdown, ...]
    spread: Spread | None


@dataclass(frozen=True)
class Candle:
    start: int
    close: Decimal
    volume: Decimal


@dataclass(frozen=True)
class Evidence:
    pool: Pool
    source: str
    candles: tuple[Candle, ...] = ()
    error: str = ""


class NoRedirects(HTTPRedirectHandler):
    """Keep API keys on the configured CoinGecko host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class CoinGecko:
    def __init__(self, plan: str, key: str):
        self.base, self.key_header = PROVIDERS[plan]
        self.key = key
        self.opener = build_opener(NoRedirects())

    def url(self, path: str, params: dict[str, str]) -> str:
        return f"{self.base}/onchain/networks/solana/{path}?{urlencode(params)}"

    def get(self, url: str) -> dict:
        request = Request(url, headers={
            self.key_header: self.key,
            "Accept": "application/json",
            "User-Agent": "PoolWitness/1.0",
        })
        try:
            with self.opener.open(request, timeout=12) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
        except HTTPError as error:
            raise DataError(f"HTTP {error.code} from CoinGecko") from None
        except (URLError, TimeoutError, OSError):
            raise DataError("Could not reach CoinGecko over HTTPS") from None

        if len(raw) > MAX_RESPONSE_BYTES:
            raise DataError("CoinGecko response exceeded the expected size")
        try:
            payload = json.loads(raw)
        except (ValueError, UnicodeError):
            raise DataError("CoinGecko response was not valid JSON") from None
        if not isinstance(payload, dict):
            raise DataError("CoinGecko response had an unexpected shape")
        return payload

    def snapshot(self, mint: str) -> Snapshot:
        url = self.url(f"tokens/{mint}/pools", {"include": "base_token,quote_token,dex"})
        return parse_snapshot(self.get(url), mint, datetime.now(timezone.utc), url)

    def evidence(self, pool: Pool, snapshot: Snapshot) -> Evidence:
        end = int(snapshot.timestamp.timestamp()) // 3600 * 3600 - 1
        url = self.url(f"pools/{pool.address}/ohlcv/hour", {
            "aggregate": "1", "limit": "8", "before_timestamp": str(end),
            "currency": "usd", "token": snapshot.mint,
            "include_empty_intervals": "false",
        })
        try:
            candles = parse_candles(self.get(url), end)
        except DataError as error:
            return Evidence(pool, url, error=str(error))
        return Evidence(pool, url, candles)


def valid_solana_address(value: object) -> bool:
    if not isinstance(value, str) or not 32 <= len(value) <= 44:
        return False
    number = 0
    for letter in value:
        position = BASE58.find(letter)
        if position < 0:
            return False
        number = number * 58 + position
    zero_bytes = len(value) - len(value.lstrip("1"))
    return zero_bytes + (number.bit_length() + 7) // 8 == 32


def fields(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def clean(value: object, limit: int, fallback: str) -> str:
    if not isinstance(value, str):
        return fallback
    printable = "".join(char for char in value if char.isprintable())
    return " ".join(printable.split())[:limit] or fallback


def number(value: object, *, allow_zero: bool = True) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not parsed.is_finite() or parsed < 0 or (parsed == 0 and not allow_zero):
        return None
    if parsed and not -24 <= parsed.adjusted() <= 24:
        return None
    return parsed


def related(row: dict, field: str) -> str:
    relationships = fields(row.get("relationships"))
    value = fields(fields(relationships.get(field)).get("data")).get("id")
    return value if isinstance(value, str) else ""


def parse_snapshot(payload: dict, mint: str, timestamp: datetime, source: str) -> Snapshot:
    rows = payload.get("data")
    if not isinstance(rows, list):
        raise DataError("CoinGecko returned no usable pool list")
    included_rows = payload.get("included")
    included = {}
    if isinstance(included_rows, list):
        for row in map(fields, included_rows):
            if isinstance(row.get("id"), str):
                included[row["id"]] = fields(row.get("attributes"))

    token_id = f"solana_{mint}"
    symbol = clean(included.get(token_id, {}).get("symbol"), 18, mint[:8])
    pools = {}
    for item in rows:
        row = fields(item)
        attributes = fields(row.get("attributes"))
        address = attributes.get("address")
        if not valid_solana_address(address) or address in pools:
            continue
        if related(row, "base_token") == token_id:
            price_field = "base_token_price_usd"
        elif related(row, "quote_token") == token_id:
            price_field = "quote_token_price_usd"
        else:
            continue
        reserve = number(attributes.get("reserve_in_usd"))
        if reserve is None:
            continue

        price = number(attributes.get(price_field), allow_zero=False)
        if price is None:
            price = number(attributes.get("token_price_usd"), allow_zero=False)
        dex_id = related(row, "dex")
        dex = clean(dex_id, 64, "")
        pools[address] = Pool(
            address=address,
            name=clean(attributes.get("name"), 62, address[:8]),
            dex=dex,
            reserve=reserve,
            price=price,
            hourly_volume=number(fields(attributes.get("volume_usd")).get("h1")),
        )

    if rows and not pools:
        raise DataError("No result had a verified Solana address, mint side and USD reserve")

    return Snapshot(mint, symbol, timestamp, source, len(rows), tuple(
        sorted(pools.values(), key=lambda pool: (-pool.reserve, pool.address))
    ))


def parse_candles(payload: dict, end: int) -> tuple[Candle, ...]:
    rows = fields(fields(payload.get("data")).get("attributes")).get("ohlcv_list")
    if not isinstance(rows, list):
        raise DataError("CoinGecko returned no usable hourly candle list")
    candles = {}
    for row in rows:
        if not isinstance(row, list) or len(row) != 6 or type(row[0]) is not int:
            continue
        start = row[0]
        if start % 3600 or start > end + 1 - 3600 or start < end + 1 - 8 * 3600:
            continue
        close = number(row[4], allow_zero=False)
        volume = number(row[5])
        if close is not None and volume is not None:
            candles[start] = Candle(start, close, volume)
    return tuple(candles[start] for start in sorted(candles))


def measure_spread(snapshot: Snapshot, reserve_floor: Decimal) -> Spread | None:
    representatives = {}
    for pool in snapshot.pools:
        if (pool.dex and pool.price is not None and pool.reserve >= reserve_floor
                and pool.hourly_volume is not None and pool.hourly_volume >= MIN_HOURLY_VOLUME):
            representatives.setdefault(pool.dex, pool)

    if len(representatives) < 2:
        return None
    priced_pools = sorted(representatives.values(), key=lambda pool: (pool.price, pool.address))
    low, high = priced_pools[0], priced_pools[-1]
    reference = median(pool.price for pool in priced_pools)
    return Spread(low, high, (high.price - low.price) / reference * 10000, len(priced_pools))


def decide(snapshot: Snapshot, baseline: Snapshot | None, policy: Policy) -> Decision:
    if not snapshot.pools:
        return Decision("No pool data", "CoinGecko returned an empty pool sample.",
                        "The previous baseline was retained.", False, (), (), None)
    spread = measure_spread(snapshot, policy.reserve_floor)
    age = snapshot.timestamp - baseline.timestamp if baseline else None

    if age is None or not timedelta(0) <= age <= MAX_BASELINE_AGE:
        previous = {}
        note = "A fresh baseline was set."
        store_baseline = True
    elif age < MIN_BASELINE_AGE:
        previous = {}
        note = "The prior sample is under two minutes old. It remains the baseline."
        store_baseline = False
    else:
        previous = {pool.address: pool.reserve for pool in baseline.pools}
        missing = len(previous.keys() - {pool.address for pool in snapshot.pools})
        note = (f"Compared with {utc(baseline.timestamp)}. "
                f"{missing} prior pools fell outside the valid sample and were excluded.")
        store_baseline = True

    declines = []
    for pool in snapshot.pools:
        prior = previous.get(pool.address, Decimal(0))
        if prior < policy.reserve_floor or prior == 0:
            continue
        percent = (prior - pool.reserve) / prior * 100
        if percent >= policy.drawdown_pct:
            declines.append(Drawdown(pool, prior, percent))
    declines.sort(key=lambda item: (-item.amount, item.pool.address))

    if declines:
        target = declines[0].pool
        return Decision("Reserve drop", "Followed up on the largest USD reserve decline.",
                        note, store_baseline, (target,), tuple(declines), spread)

    if spread and spread.bps >= policy.spread_bps:
        return Decision("Cross-DEX price gap", "Pulled both pools' closed-hour records to check the gap.",
                        note, store_baseline, (spread.low, spread.high), (), spread)

    targets = (snapshot.pools[0],) if not previous and store_baseline else ()
    explanation = ("Opened a history check on the largest sampled pool."
                   if targets else "No rule triggered an additional data request.")
    return Decision("No threshold breach", explanation, note, store_baseline, targets, (), spread)


def utc(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def usd(value: Decimal) -> str:
    return f"${value:,.2f}"


def price(value: Decimal | None) -> str:
    if value is None:
        return "unavailable"
    if value >= 1:
        return f"${value:,.6f}".rstrip("0").rstrip(".")
    return f"${value:.6g}"


def markdown(value: str) -> str:
    return re.sub(r"([\\\x60*_\[\]<>|])", r"\\\1", value)


def render(snapshot: Snapshot, policy: Policy, decision: Decision, evidence: tuple[Evidence, ...]) -> str:
    pools = snapshot.pools
    total = sum((pool.reserve for pool in pools), Decimal(0))
    lines = [
        f"# Pool Witness | {markdown(snapshot.symbol)}",
        "",
        f"Solana · {utc(snapshot.timestamp)} · **{decision.status}**",
        "",
        f"Mint: {snapshot.mint}",
        "",
        f"{len(pools)} valid pools from {snapshot.pool_rows} CoinGecko results",
        f"Reported USD reserves in this sample: {usd(total)}",
        "",
        decision.baseline_note,
        decision.explanation,
        "",
    ]

    if decision.spread:
        spread = decision.spread
        lines.extend([
            f"Cross-DEX price spread: **{spread.bps:.1f} bps** across {spread.venues} active venues.",
            f"Range: {price(spread.low.price)} on {markdown(spread.low.dex)} to "
            f"{price(spread.high.price)} on {markdown(spread.high.dex)}.",
        ])
    else:
        lines.append("A cross-DEX price spread requires two venues with qualifying price and activity data.")
    for decline in decision.drawdowns[:5]:
        pool = decline.pool
        lines.append(f"- {markdown(pool.name)} ({pool.address[:8]}): {usd(decline.prior_reserve)} "
                     f"to {usd(pool.reserve)}, down {decline.percent:.1f}%.")

    if pools:
        lines.extend([
            "",
            "## Largest sampled pools",
            "",
            "| Pool | DEX | Reported reserve | Mint price |",
            "| --- | --- | ---: | ---: |",
        ])
        for pool in pools[:5]:
            link = f"https://www.geckoterminal.com/solana/pools/{pool.address}"
            lines.append(f"| [{markdown(pool.name)}]({link}) | {markdown(pool.dex or 'unknown')} "
                         f"| {usd(pool.reserve)} | {price(pool.price)} |")

    if evidence:
        lines.extend(["", "## Hourly evidence", ""])
    for item in evidence:
        label = f"{markdown(item.pool.name)} · {markdown(item.pool.dex or 'unknown')}"
        lines.append(f"- [{label}]({item.source})")
        if item.error:
            lines.append(f"  - History unavailable. {item.error}.")
        elif not item.candles:
            lines.append("  - No reported candles in the last eight closed UTC hours.")
        else:
            recent = item.candles[-1]
            lines.append(f"  - Last available close {price(recent.close)} at the end of the hour "
                         f"starting {utc(datetime.fromtimestamp(recent.start, timezone.utc))}. "
                         f"CoinGecko reported {len(item.candles)} of eight hourly candles.")

    if len(evidence) == 2 and decision.spread:
        low, high = evidence
        low_by_hour = {item.start: item.close for item in low.candles}
        high_by_hour = {item.start: item.close for item in high.candles}
        common = low_by_hour.keys() & high_by_hour.keys()
        if common:
            hour = max(common)
            low_close, high_close = low_by_hour[hour], high_by_hour[hour]
            gap = (abs(high_close - low_close) / ((low_close + high_close) / 2)) * 10000
            lines.append(f"- Latest shared closed hour: {gap:.1f} bps apart on the same mint "
                         f"at the end of the hour starting {utc(datetime.fromtimestamp(hour, timezone.utc))}.")
        else:
            lines.append("- No shared closed hour was available for comparison.")

    lines.extend([
        "",
        f"Rules: reserve decline ≥ {policy.drawdown_pct}% from a pool with at least "
        f"{usd(policy.reserve_floor)} of prior reported reserves, or price spread ≥ {policy.spread_bps} bps. "
        f"Price comparison uses the largest qualifying pool on each DEX and requires at least "
        f"{usd(MIN_HOURLY_VOLUME)} of reported volume in the prior hour.",
        "",
        "The sample is one ranked CoinGecko page. USD reserves can change with token prices, "
        "and pool quotes can update at different times.",
        "",
        f"[Top-pool source request]({snapshot.source})",
        SOURCE_CREDIT,
        "",
    ])
    return "\n".join(lines)


def store_json(path: Path, snapshot: Snapshot) -> None:
    data = asdict(snapshot)
    data["timestamp"] = snapshot.timestamp.isoformat()
    atomic_write(path, json.dumps(data, default=str, indent=2) + "\n")


def read_baseline(path: Path, mint: str) -> Snapshot | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (UnicodeError, ValueError):
        raise DataError(f"Could not read the baseline at {path}") from None
    try:
        if data["mint"] != mint:
            raise ValueError
        time_value = datetime.fromisoformat(data["timestamp"])
        if time_value.tzinfo is None:
            raise ValueError
        pools = tuple(Pool(
            item["address"], item["name"], item["dex"], Decimal(item["reserve"]),
            number(item["price"], allow_zero=False), number(item["hourly_volume"]),
        ) for item in data["pools"])
        if any(not valid_solana_address(pool.address) or number(pool.reserve) is None for pool in pools):
            raise ValueError
        return Snapshot(mint, data["symbol"], time_value, data["source"], data["pool_rows"], pools)
    except (TypeError, KeyError, ValueError, InvalidOperation):
        raise DataError(f"Could not read the baseline at {path}") from None


def atomic_write(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as temporary:
        temp_path = Path(temporary.name)
        try:
            temporary.write(value)
            temporary.flush()
            os.fsync(temporary.fileno())
            temporary.close()
            os.replace(temp_path, path)
        finally:
            temp_path.unlink(missing_ok=True)


@contextmanager
def hold_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def run_once(client: CoinGecko, mint: str, state_dir: Path, policy: Policy, output: Path | None) -> str:
    state = state_dir / f"{mint}.json"
    with hold_lock(state.with_suffix(".lock")):
        baseline = read_baseline(state, mint)
        snapshot = client.snapshot(mint)
        decision = decide(snapshot, baseline, policy)
        evidence = tuple(client.evidence(pool, snapshot) for pool in decision.targets)
        report = render(snapshot, policy, decision, evidence)
        if output is not None:
            atomic_write(output, report)
        if decision.store_baseline:
            store_json(state, snapshot)
        return report


def positive(value: str) -> Decimal:
    parsed = number(value, allow_zero=False)
    if parsed is None:
        raise argparse.ArgumentTypeError("enter a positive number")
    return parsed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mint", default=SOL_MINT, help="Solana mint address (default: wrapped SOL)")
    parser.add_argument("--plan", choices=PROVIDERS, default="analyst", help="CoinGecko API plan")
    parser.add_argument("--key-file", type=Path, help="private file containing only the API key")
    parser.add_argument("--state-dir", type=Path, default=Path(".pool-witness"), help="local baseline directory")
    parser.add_argument("--output", type=Path, help="also write the latest Markdown report here")
    parser.add_argument("--interval", type=int, help="watch periodically at this interval in seconds, minimum 120")
    parser.add_argument("--runs", type=int, help="stop watching after this many attempts")
    parser.add_argument("--reserve-floor", type=positive, default=Decimal("25000"))
    parser.add_argument("--drawdown-pct", type=positive, default=Decimal("20"))
    parser.add_argument("--spread-bps", type=positive, default=Decimal("50"))
    args = parser.parse_args(argv)

    if not valid_solana_address(args.mint):
        parser.error("--mint must be a base58-encoded 32-byte Solana address")
    if args.interval is not None and args.interval < 120:
        parser.error("--interval must be at least 120 seconds")
    if args.runs is not None and (args.runs < 1 or args.interval is None):
        parser.error("--runs requires --interval and must be at least 1")
    if args.drawdown_pct > 100:
        parser.error("--drawdown-pct must be at most 100")

    env_key = "COINGECKO_PRO_API_KEY" if args.plan == "analyst" else "COINGECKO_DEMO_API_KEY"
    try:
        if args.key_file is not None and args.key_file.stat().st_mode & 0o077:
            parser.error("--key-file must be readable only by its owner")
        key = (args.key_file.read_text(encoding="utf-8") if args.key_file else os.environ.get(env_key, "")).strip()
    except (OSError, UnicodeError):
        parser.error("could not read the supplied API key file")
    if not key or any(char.isspace() or not char.isascii() for char in key):
        parser.error(f"set {env_key} or supply a private --key-file")

    client = CoinGecko(args.plan, key)
    policy = Policy(args.reserve_floor, args.drawdown_pct, args.spread_bps)
    attempt, failures = 0, 0
    try:
        while True:
            attempt += 1
            try:
                report = run_once(client, args.mint, args.state_dir, policy, args.output)
                sys.stdout.write(report)
                sys.stdout.flush()
                failures = 0
            except DataError as error:
                print(f"Pool Witness: {error}. The prior baseline is still available.", file=sys.stderr)
                if args.interval is None or str(error).startswith(("HTTP 401", "HTTP 403")):
                    return 1
                failures += 1
            if args.interval is None or attempt == args.runs:
                return int(bool(failures))
            delay = max(args.interval, min(900, 120 * 2 ** min(failures, 4)))
            time.sleep(delay)
    except KeyboardInterrupt:
        return 130
    except OSError as error:
        print(f"Pool Witness: {error.strerror or 'local read or write failed'}.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
