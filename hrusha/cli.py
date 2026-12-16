"""hrusha command-line interface.

Commands (Phases 1-2):
  sync            full sync: transfers, fees, tagging, snapshots -> SQLite
  sync --dry-run  read config, connect to Alchemy, print ETH balances only
  aero-sync       backfill and refresh finalized Aero activity on Base
  balances        live token balances with USD values (not from the ledger)
  transfers       recent ledger transfers with tags
  query           read-only ledger query -> JSON (agent-queryable; filters + limit)
  fees            gas spent, total and per period
  report          neto per epoch x source (USD; --coins for native amounts)
  tag             manually tag an event by id (always wins over rules)
  retag           re-run tag rules + epoch assignment over the whole ledger
  doctor          reconcile ledger net flows against live on-chain balances
  heal            repair the gaps doctor finds, from raw chain receipts
  reprice         backfill USD values on events that were ingested unpriced
  rules export    back up tag rules + manual tags to ~/.hrusha/rules.yaml
  rules import    restore them into (a possibly rebuilt) ledger
  serve           local web dashboard (binds 127.0.0.1 — no auth, keep it local)

Exit codes: 0 ok, 2 config problem, 3 provider problem, 4 bad reference,
5 doctor found discrepancies, 6 another sync is already running.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

from hrusha import __version__
from hrusha.adapters.aerodrome import AerodromeAdapter
from hrusha.adapters.forty_acres import FortyAcresAdapter
from hrusha.adapters.known_contracts import seed_default_rules
from hrusha.adapters.morpho import MorphoAdapter
from hrusha.config import Config, ConfigError, load_config
from hrusha.ledger import reports, rules_io
from hrusha.ledger import tags as tags_module
from hrusha.ledger.store import open_ledger
from hrusha.ledger.sync_lock import SyncBusy
from hrusha.logs import setup_logging
from hrusha.prices import PriceResolver
from hrusha.providers.alchemy_rpc import AlchemyProvider, ProviderError, fetch_eth_balances
from hrusha.providers.blockscout import BlockscoutProvider
from hrusha.service.sync import run_full_sync

EXIT_OK = 0
EXIT_CONFIG_ERROR = 2
EXIT_PROVIDER_ERROR = 3
EXIT_NOT_FOUND = 4
EXIT_RECONCILE_MISMATCH = 5
EXIT_SYNC_BUSY = 6  # another sync holds the lock; nothing was changed

SECONDS_PER_DAY = 86400

log = logging.getLogger("hrusha.cli")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    setup_logging(logging.DEBUG if args.verbose else logging.INFO)
    try:
        config = load_config()
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_CONFIG_ERROR
    try:
        return run_command(args, config)
    except SyncBusy as exc:
        # not an error in the user's work — someone else is already doing it
        print(f"a sync is already running: {exc.holder.describe()}", file=sys.stderr)
        print("nothing was changed; wait for it to finish, or stop it.", file=sys.stderr)
        return EXIT_SYNC_BUSY
    except ProviderError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_PROVIDER_ERROR


def run_command(args: argparse.Namespace, config: Config) -> int:
    if args.command == "sync" and args.dry_run:
        return run_dry_run(config)
    if args.command == "sync":
        return run_sync(config)
    if args.command == "aero-sync":
        return run_aero_sync(config, args.block_span)
    if args.command == "balances":
        return run_balances(config)
    if args.command == "transfers":
        return run_transfers(config, limit=args.limit)
    if args.command == "query":
        return run_query(
            config,
            token=args.token,
            source=args.source,
            kind=args.kind,
            address=args.address,
            tag=args.tag,
            since=args.since,
            until=args.until,
            limit=args.limit,
        )
    if args.command == "fees":
        return run_fees(config, days=args.days)
    if args.command == "report":
        return run_report(
            config,
            days=args.days,
            coins=args.coins,
            date_from=args.date_from,
            date_to=args.date_to,
        )
    if args.command == "tag":
        return run_tag(config, event_id=args.event_id, tag=args.tag)
    if args.command == "retag":
        return run_retag(config)
    if args.command == "doctor":
        return run_doctor(config)
    if args.command == "heal":
        return run_heal(config)
    if args.command == "reprice":
        return run_reprice(config)
    if args.command == "rules":
        return run_rules(config, action=args.action, path=args.path)
    if args.command == "serve":
        return run_serve(config, host=args.host, port=args.port, auto_sync=not args.no_auto_sync)
    if args.command == "invest":
        return run_invest(config)
    raise AssertionError(f"unhandled command: {args.command}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hrusha",
        description="Personal crypto income monitor on Base.",
    )
    parser.add_argument("--version", action="version", version=f"hrusha {__version__}")
    parser.add_argument("-v", "--verbose", action="store_true", help="debug-level logs")
    subparsers = parser.add_subparsers(dest="command", required=True)

    sync = subparsers.add_parser("sync", help="fetch on-chain state into the local ledger")
    sync.add_argument(
        "--dry-run",
        action="store_true",
        help="read config, connect to Alchemy, print ETH balances; write nothing",
    )

    aero = subparsers.add_parser("aero-sync", help="backfill finalized Aero activity on Base")
    aero.add_argument(
        "--block-span", type=int, default=2_000, help="maximum blocks per RPC log request"
    )

    balances = subparsers.add_parser("balances", help="live token balances with USD values")
    del balances  # no extra arguments

    transfers = subparsers.add_parser("transfers", help="recent transfers from the ledger")
    transfers.add_argument("--limit", type=int, default=25, help="rows to show (default 25)")

    query = subparsers.add_parser(
        "query", help="read-only ledger query (JSON output; agent-queryable)"
    )
    query.add_argument("--token", default=None, help="filter by token symbol/address")
    query.add_argument("--source", default=None, help="filter by source label")
    query.add_argument("--kind", default=None, help="filter by event kind (e.g. transfer, fee)")
    query.add_argument("--address", default=None, help="filter by wallet address")
    query.add_argument("--tag", default=None, help="filter by tag")
    query.add_argument(
        "--since", type=int, default=None, help="unix-seconds lower bound (inclusive)"
    )
    query.add_argument(
        "--until", type=int, default=None, help="unix-seconds upper bound (inclusive)"
    )
    query.add_argument("--limit", type=int, default=50, help="rows to return (default 50, max 500)")

    fees = subparsers.add_parser("fees", help="gas fees paid, from the ledger")
    fees.add_argument("--days", type=int, default=30, help="look-back window (default 30)")

    report = subparsers.add_parser("report", help="neto per epoch x source")
    report.add_argument("--days", type=int, default=90, help="look-back window (default 90)")
    report.add_argument(
        "--from",
        dest="date_from",
        metavar="YYYY-MM-DD",
        help="period start (UTC, overrides --days)",
    )
    report.add_argument(
        "--to", dest="date_to", metavar="YYYY-MM-DD", help="period end (UTC, exclusive)"
    )
    report.add_argument("--coins", action="store_true", help="native coin amounts, not USD")

    tag = subparsers.add_parser("tag", help="manually tag an event (see ids in `transfers`)")
    tag.add_argument("event_id", type=int)
    tag.add_argument("tag")

    retag = subparsers.add_parser("retag", help="re-run tag rules and epoch assignment")
    del retag  # no extra arguments

    doctor = subparsers.add_parser(
        "doctor", help="reconcile ledger history against live on-chain balances"
    )
    del doctor  # no extra arguments

    heal = subparsers.add_parser(
        "heal", help="repair ledger gaps found by doctor, from raw chain data"
    )
    del heal  # no extra arguments

    reprice = subparsers.add_parser("reprice", help="backfill USD values on unpriced ledger events")
    del reprice  # no extra arguments

    rules = subparsers.add_parser("rules", help="back up / restore local tag rules and manual tags")
    rules.add_argument("action", choices=("export", "import"))
    rules.add_argument(
        "--path",
        default=None,
        help=f"YAML file (default {rules_io.DEFAULT_RULES_PATH}; keep it out of any repo)",
    )

    serve = subparsers.add_parser("serve", help="run the local web dashboard")
    serve.add_argument(
        "--host",
        default="127.0.0.1",
        help="bind address (default 127.0.0.1; the app has no auth — do not expose it)",
    )
    serve.add_argument("--port", type=int, default=8787, help="port (default 8787)")
    serve.add_argument(
        "--no-auto-sync",
        action="store_true",
        help="disable the background sync scheduler (hourly + epoch-flip cadence)",
    )

    subparsers.add_parser(
        "invest",
        help="read-only suggestions for deploying idle ETH/cbBTC/USDC into low-risk positions",
    )
    return parser


def run_dry_run(config: Config) -> int:
    balances = fetch_eth_balances(config.alchemy_api_key, config.addresses)
    label_width = max(len(label) for label in balances)
    print(f"ETH balances on Base ({len(balances)} addresses):")
    for label, amount in balances.items():
        print(f"  {label:<{label_width}}  {config.addresses[label]}  {amount:.6f} ETH")
    return EXIT_OK


def run_sync(config: Config) -> int:
    sync_run_id = uuid.uuid4().hex[:12]
    log.info("full sync starting", extra={"sync_run_id": sync_run_id})
    provider = AlchemyProvider(config.alchemy_api_key)
    conn = open_ledger(config.db_path)
    try:
        summary = run_full_sync(
            config,
            provider,
            conn,
            PriceResolver(conn, provider),
            transfer_source=BlockscoutProvider(),
            aerodrome=make_aerodrome_adapter(config),
            morpho=MorphoAdapter(),
            forty_acres=make_forty_acres_adapter(config),
            who="cli",
        )
    finally:
        conn.close()
    print(
        f"sync {summary.sync_run_id}: "
        f"{summary.transfers.events_inserted} transfers ingested "
        f"({summary.transfers.own_transfers_tagged} own-transfers), "
        f"{summary.fees.events_inserted} fee events, "
        f"{summary.transfers.events_skipped + summary.fees.events_skipped} duplicates skipped, "
        f"{summary.balance_snapshots} balance snapshots, "
        f"{summary.aerodrome_snapshots} aerodrome snapshots, "
        f"{summary.morpho_snapshots} morpho snapshots, "
        f"{summary.forty_acres_snapshots} 40acres snapshots"
    )
    return EXIT_OK


def run_aero_sync(config: Config, block_span: int) -> int:
    from eth_abi.exceptions import DecodingError
    from requests.exceptions import RequestException
    from web3 import Web3
    from web3.exceptions import Web3Exception

    from hrusha.adapters.aero import AeroBase
    from hrusha.ledger.sync_lock import sync_lock
    from hrusha.service.aero_sync import sync_aero_base

    if block_span < 1:
        print("error: --block-span must be positive", file=sys.stderr)
        return EXIT_CONFIG_ERROR

    rpc_url = os.environ.get("HRUSHA_AERO_RPC_URL", "https://mainnet.base.org")
    config.db_path.parent.mkdir(parents=True, exist_ok=True)
    with sync_lock(config.db_path, "aero-sync", uuid.uuid4().hex[:12]):
        conn = open_ledger(config.db_path)
        try:
            aero = AeroBase(Web3(Web3.HTTPProvider(rpc_url, request_kwargs={"timeout": 30})))
            result = sync_aero_base(conn, aero, config.addresses.values(), block_span)
        except (DecodingError, RequestException, Web3Exception, ValueError) as exc:
            # RPC exceptions can contain the endpoint and its API key.
            raise ProviderError(f"Aero Base RPC request failed ({type(exc).__name__})") from None
        finally:
            conn.close()

    print(json.dumps(result, indent=2))
    return EXIT_OK


def _base_w3(config: Config):
    from web3 import Web3  # deferred: web3 import costs ~0.5s, only sync needs it

    rpc_url = f"https://base-mainnet.g.alchemy.com/v2/{config.alchemy_api_key}"
    return Web3(Web3.HTTPProvider(rpc_url))


def make_aerodrome_adapter(config: Config) -> AerodromeAdapter:
    return AerodromeAdapter(_base_w3(config))


def make_forty_acres_adapter(config: Config) -> FortyAcresAdapter:
    return FortyAcresAdapter(_base_w3(config))


def run_balances(config: Config) -> int:
    provider = AlchemyProvider(config.alchemy_api_key)
    balances = provider.balances(config.addresses)
    label_by_address = {address: label for label, address in config.addresses.items()}
    total_usd = 0.0
    print(f"{'wallet':<10} {'token':<12} {'amount':>24} {'USD':>14}")
    for b in sorted(balances, key=lambda b: -(float(b.usd_value or 0))):
        usd = f"{float(b.usd_value):>14,.2f}" if b.usd_value is not None else f"{'?':>14}"
        total_usd += float(b.usd_value or 0)
        wallet = label_by_address.get(b.address, b.address[:8])
        print(f"{wallet:<10} {b.token[:12]:<12} {b.amount:>24,.6f} {usd}")
    print(f"{'total':<10} {'':<12} {'':>24} {total_usd:>14,.2f}")
    return EXIT_OK


def run_transfers(config: Config, limit: int) -> int:
    conn = open_ledger(config.db_path)
    try:
        rows = reports.recent_transfers(conn, limit=limit)
    finally:
        conn.close()
    if not rows:
        print("no transfers in the ledger yet — run `hrusha sync` first")
        return EXIT_OK
    label_by_address = {address: label for label, address in config.addresses.items()}
    print(
        f"{'id':>6} {'when (UTC)':<17} {'dir':<4} {'wallet':<8} {'token':<10} "
        f"{'amount':>18} {'USD':>12}  {'source':<18} tags"
    )
    for row in rows:
        when = datetime.fromtimestamp(row.ts, tz=UTC).strftime("%Y-%m-%d %H:%M")
        direction = "in" if row.kind == "transfer_in" else "out"
        usd = f"{row.usd_at_time:>12,.2f}" if row.usd_at_time is not None else f"{'?':>12}"
        wallet = label_by_address.get(row.address, row.address[:8])
        token = f"{row.token}#{row.token_id}" if row.token_id else row.token
        print(
            f"{row.id:>6} {when:<17} {direction:<4} {wallet:<8} {token[:10]:<10} "
            f"{float(row.amount_native):>18,.6f} {usd}  {(row.source or ''):<18} {row.tags}"
        )
    return EXIT_OK


def run_query(
    config: Config,
    *,
    token: str | None,
    source: str | None,
    kind: str | None,
    address: str | None,
    tag: str | None,
    since: int | None,
    until: int | None,
    limit: int,
) -> int:
    """Read-only ledger query -> stdout as JSON (agent-queryable)."""
    with open_ledger(config.db_path) as conn:
        rows = reports.query_events(
            conn,
            token=token,
            source=source,
            kind=kind,
            address=address,
            tag=tag,
            since=since,
            until=until,
            limit=limit,
        )
    print(json.dumps(rows, default=str))
    return EXIT_OK


def run_report(
    config: Config,
    days: int,
    coins: bool,
    date_from: str | None = None,
    date_to: str | None = None,
) -> int:
    try:
        since_ts = (
            _parse_utc_date(date_from) if date_from else int(time.time()) - days * SECONDS_PER_DAY
        )
        until_ts = _parse_utc_date(date_to) if date_to else None
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_CONFIG_ERROR
    conn = open_ledger(config.db_path)
    try:
        if coins:
            rows = reports.coins_by_epoch_source(conn, since_ts=since_ts, until_ts=until_ts)
            if not rows:
                print("no events in the window — run `hrusha sync` first")
                return EXIT_OK
            print(f"{'epoch':<12} {'source':<18} {'token':<12} {'dir':<4} {'amount':>24}")
            for epoch_id, source, token, direction, amount in rows:
                print(
                    f"{epoch_id:<12} {source:<18} {token[:12]:<12} {direction:<4} "
                    f"{float(amount):>24,.6f}"
                )
            return EXIT_OK
        rows = reports.neto_by_epoch_source(conn, since_ts=since_ts, until_ts=until_ts)
    finally:
        conn.close()
    if not rows:
        print("no events in the window — run `hrusha sync` first")
        return EXIT_OK
    print(
        f"{'epoch':<12} {'source':<18} {'income':>12} {'spend':>12} "
        f"{'gas':>10} {'neto':>12}  unpriced"
    )
    for row in rows:
        print(
            f"{row.epoch_id:<12} {row.source:<18} {row.income_usd:>12,.2f} "
            f"{row.spend_usd:>12,.2f} {row.gas_usd:>10,.2f} {row.neto_usd:>12,.2f}"
            f"  {row.unpriced_count or ''}"
        )
    print(
        "neto = income - gas, USD at event time; "
        "own-transfers, swap legs and lock/unlock moves excluded"
    )
    return EXIT_OK


def _parse_utc_date(raw: str) -> int:
    try:
        return int(datetime.strptime(raw, "%Y-%m-%d").replace(tzinfo=UTC).timestamp())
    except ValueError:
        raise ValueError(f"invalid date {raw!r}; expected YYYY-MM-DD") from None


def run_tag(config: Config, event_id: int, tag: str) -> int:
    conn = open_ledger(config.db_path)
    try:
        if not tags_module.set_manual_tag(conn, event_id, tag):
            print(f"error: no event with id {event_id}", file=sys.stderr)
            return EXIT_NOT_FOUND
    finally:
        conn.close()
    print(f"event {event_id} tagged {tag!r} (manual, survives retag)")
    return EXIT_OK


def run_retag(config: Config) -> int:
    conn = open_ledger(config.db_path)
    try:
        seed_default_rules(conn)
        stats = tags_module.retag_all(conn, set(config.addresses.values()))
    finally:
        conn.close()
    print(
        f"retag: {stats.rules_run} rules run, {stats.tags_applied} tags applied, "
        f"{stats.sources_set} sources set, {stats.epochs_assigned} epochs assigned"
    )
    return EXIT_OK


def run_doctor(config: Config) -> int:
    from hrusha.service.doctor import chain_readers, reconcile

    erc20_balance, nft_balance, native_balance = chain_readers(_base_w3(config))
    conn = open_ledger(config.db_path)
    try:
        rows = reconcile(conn, config.addresses, erc20_balance, nft_balance, native_balance)
    finally:
        conn.close()
    label_by_address = {address: label for label, address in config.addresses.items()}
    problems = [r for r in rows if not r.ok]
    print(f"checked {len(rows)} (address, token) pairs; {len(problems)} discrepancies")
    if not problems:
        print("ledger history fully explains current on-chain balances")
        return EXIT_OK
    print(f"{'wallet':<8} {'token':<12} {'ledger':>20} {'on-chain':>20} {'diff':>18}  note")
    for r in problems:
        wallet = label_by_address.get(r.address, r.address[:8])
        onchain = f"{r.onchain:>20,.6f}" if r.onchain is not None else f"{'?':>20}"
        diff = f"{r.diff:>18,.6f}" if r.diff is not None else f"{'?':>18}"
        print(f"{wallet:<8} {r.token[:12]:<12} {r.ledger:>20,.6f} {onchain} {diff}  {r.note}")
    print(
        "positive diff = the ledger is missing inflows (or the token pays "
        "yield in place); negative = missing outflows"
    )
    return EXIT_RECONCILE_MISMATCH


def run_heal(config: Config) -> int:
    from hrusha.service.heal import W3ChainReader, heal

    provider = AlchemyProvider(config.alchemy_api_key)
    reader = W3ChainReader(_base_w3(config))
    conn = open_ledger(config.db_path)
    try:
        stats = heal(conn, config.addresses, reader, PriceResolver(conn, provider), provider)
        if stats.transfers.events_inserted or stats.fees.events_inserted:
            tags_module.retag_all(conn, set(config.addresses.values()))
    finally:
        conn.close()
    print(
        f"heal: {stats.tokens_checked} used tokens checked, {stats.gaps_healed} gaps healed, "
        f"{stats.transfers.events_inserted} transfers + {stats.fees.events_inserted} fee "
        f"events ingested"
    )
    for note in stats.unexplained:
        print(f"unexplained: {note}")
    if stats.gaps_healed:
        print("re-run `hrusha doctor` to verify; healed legs are tagged and epoch-assigned")
    return EXIT_OK if not stats.unexplained else EXIT_RECONCILE_MISMATCH


def run_reprice(config: Config) -> int:
    from hrusha.prices import reprice_events

    provider = AlchemyProvider(config.alchemy_api_key)
    conn = open_ledger(config.db_path)
    try:
        stats = reprice_events(conn, PriceResolver(conn, provider))
    finally:
        conn.close()
    print(
        f"reprice: {stats.repriced} transfers + {stats.fees_repriced} fees valued, "
        f"{stats.still_unpriced} still unpriced (no price exists), "
        f"{stats.cache_misses_purged} cached misses retried"
    )
    return EXIT_OK


def run_rules(config: Config, action: str, path: str | None) -> int:
    rules_path = Path(path).expanduser() if path else rules_io.DEFAULT_RULES_PATH.expanduser()
    conn = open_ledger(config.db_path)
    try:
        if action == "export":
            stats = rules_io.export_local(conn, rules_path)
            print(
                f"exported {stats.rules} rules and {stats.manual_tags} manual tags "
                f"to {rules_path} (owner-only; never commit this file)"
            )
            return EXIT_OK
        if not rules_path.is_file():
            print(f"error: no backup found at {rules_path}", file=sys.stderr)
            return EXIT_NOT_FOUND
        stats = rules_io.import_local(conn, rules_path)
    finally:
        conn.close()
    print(
        f"imported {stats.rules_added} rules ({stats.rules_existing} already present), "
        f"{stats.tags_added} manual tags"
    )
    if stats.tags_missing_event:
        print(
            f"note: {stats.tags_missing_event} manual tags reference events not in the "
            "ledger yet — run `hrusha sync`, then import again"
        )
    print("run `hrusha retag` to apply the imported rules")
    return EXIT_OK


def run_serve(config: Config, host: str, port: int, auto_sync: bool = True) -> int:
    import uvicorn  # deferred: only the dashboard needs an ASGI server

    from hrusha.service.app import create_app

    if host not in ("127.0.0.1", "localhost", "::1"):
        print(
            "warning: binding beyond localhost — the dashboard has no auth; "
            "anyone who can reach it sees your finances and can trigger syncs",
            file=sys.stderr,
        )
    print(f"dashboard: http://{host}:{port}/")
    app = create_app(config, start_scheduler=auto_sync)
    uvicorn.run(app, host=host, port=port, log_config=None)
    return EXIT_OK


def run_fees(config: Config, days: int) -> int:
    conn = open_ledger(config.db_path)
    try:
        summary = reports.fee_summary(conn, since_ts=int(time.time()) - days * SECONDS_PER_DAY)
    finally:
        conn.close()
    print(
        f"gas over the last {days} days: {summary.tx_count} txs, "
        f"{summary.total_eth} ETH, ${summary.total_usd:,.2f}"
    )
    if summary.unpriced_count:
        print(f"note: {summary.unpriced_count} fee events have no USD price yet")
    return EXIT_OK


def run_invest(config: Config) -> int:
    """Read-only investment suggestions for idle ETH/cbBTC/USDC on Base.

    Shows every opportunity with risk tags — nothing hidden.  The
    ``Safe?`` column is informational; unsafe options are still listed.
    """
    from hrusha.providers.aave import DefiLlamaInvestScanner
    from hrusha.service.invest_scout import aggregate_balances, render_table, scan

    provider = AlchemyProvider(config.alchemy_api_key)
    raw_balances = provider.balances(config.addresses)
    balances = aggregate_balances(raw_balances)
    if not balances:
        print("no idle ETH/cbBTC/USDC balances found in your addresses")
        return EXIT_OK

    scanner = DefiLlamaInvestScanner()
    result = scan(balances, scanner)
    print(render_table(result))
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
