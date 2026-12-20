"""SQLite ledger: schema v1 and forward-only migrations.

The database is derived state (rebuildable from chain), kept in a
mounted /data volume in production and ~/.hrusha/hrusha.db natively.
Schema version lives in SQLite's `PRAGMA user_version`; migrations are
append-only — never edit an entry in SCHEMA_MIGRATIONS after it has
shipped, add a new one.

Amounts are stored as exact decimal strings (`amount_native`), never
floats: token amounts exceed float precision (18-decimals wei).
USD valuations are analytical, so REAL is acceptable there.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA_MIGRATIONS: tuple[str, ...] = (
    # v1 — initial schema per docs/DESIGN.md ledger event model
    """
    CREATE TABLE events (
        id            INTEGER PRIMARY KEY,
        ts            INTEGER NOT NULL,             -- unix seconds, event time on chain
        chain         TEXT    NOT NULL,             -- 'base' in v1
        tx_hash       TEXT    NOT NULL,
        log_index     INTEGER NOT NULL DEFAULT -1,  -- -1 for tx-level events (gas_fee)
        block         INTEGER NOT NULL,
        kind          TEXT    NOT NULL,             -- transfer_in|transfer_out|gas_fee|
                                                    --   reward_claim|swap|vote
        token         TEXT    NOT NULL,             -- token symbol or contract address
        amount_native TEXT    NOT NULL,             -- exact decimal string
        usd_at_time   REAL,
        gas_native    TEXT,
        gas_usd       REAL,
        address       TEXT    NOT NULL,             -- tracked address this event belongs to
        source        TEXT,                         -- aerodrome-voting|morpho|40acres|...
        epoch_id      TEXT,
        UNIQUE (tx_hash, log_index, kind)           -- ingestion dedup, re-runs are idempotent
    );
    CREATE INDEX idx_events_ts ON events (ts);
    CREATE INDEX idx_events_source_epoch ON events (source, epoch_id);
    CREATE INDEX idx_events_address ON events (address);

    CREATE TABLE snapshots (
        id            INTEGER PRIMARY KEY,
        ts            INTEGER NOT NULL,
        chain         TEXT    NOT NULL,
        address       TEXT    NOT NULL,
        kind          TEXT    NOT NULL,             -- balance|position|claimable
        token         TEXT    NOT NULL,
        source        TEXT,
        amount_native TEXT    NOT NULL,
        usd_at_time   REAL
    );
    CREATE INDEX idx_snapshots_ts ON snapshots (ts);

    CREATE TABLE tags (
        event_id INTEGER NOT NULL REFERENCES events (id) ON DELETE CASCADE,
        tag      TEXT    NOT NULL,
        origin   TEXT    NOT NULL DEFAULT 'rule',   -- rule|manual; manual always wins
        UNIQUE (event_id, tag)
    );

    CREATE TABLE tag_rules (
        id         INTEGER PRIMARY KEY,
        priority   INTEGER NOT NULL,
        match_json TEXT    NOT NULL,                -- {counterparty|token|kind|direction: ...}
        tags       TEXT    NOT NULL,                -- comma-separated tags to apply
        source     TEXT,                            -- source to assign, if any
        enabled    INTEGER NOT NULL DEFAULT 1
    );

    CREATE TABLE epochs (
        epoch_id TEXT PRIMARY KEY,                  -- e.g. '2026-07-02' (flip date, Thu 00:00 UTC)
        starts_ts INTEGER NOT NULL,
        ends_ts   INTEGER NOT NULL
    );

    CREATE TABLE sync_state (
        key   TEXT PRIMARY KEY,                     -- e.g. 'transfers_cursor:<address>'
        value TEXT NOT NULL
    );
    """,
    # v2 — Phase 1: counterparty/contract on events (tag rules match on
    # counterparty; re-pricing needs the contract), daily USD price cache
    """
    ALTER TABLE events ADD COLUMN counterparty TEXT;
    ALTER TABLE events ADD COLUMN contract TEXT;

    CREATE TABLE price_cache (
        token TEXT NOT NULL,                        -- 'ETH' or lowercase contract address
        day   TEXT NOT NULL,                        -- 'YYYY-MM-DD' (UTC)
        usd   REAL,                                 -- NULL = looked up, not found
        PRIMARY KEY (token, day)
    );
    """,
    # v3 — ERC-721 ingestion: NFT transfers (veNFT trades/merges/splits) get
    # a token_id; NULL means fungible. amount_native is '1' for NFTs.
    """
    ALTER TABLE events ADD COLUMN token_id TEXT;
    """,
    # v4 — read-side covering indexes (Tier 1 perf). Additive, idempotent;
    # CREATE INDEX IF NOT EXISTS so re-runs and existing DBs are safe.
    #   idx_events_address_ts  — per-address time-range drill-down + future
    #     query API (C1); the existing idx_events_address lacks ts ordering.
    #   idx_events_kind_ts     — fee_summary (kind='gas_fee' AND ts>=?) and
    #     kind-filtered report scans; idx_events_ts alone cannot seek on kind.
    #   idx_tags_tag_event     — the NOT IN (SELECT ... WHERE tag IN (...))
    #     subquery in neto/coins_by_epoch_source; the UNIQUE(event_id, tag)
    #     index leads with event_id, so tag-filtered lookups scanned.
    """
    CREATE INDEX IF NOT EXISTS idx_events_address_ts ON events (address, ts);
    CREATE INDEX IF NOT EXISTS idx_events_kind_ts ON events (kind, ts);
    CREATE INDEX IF NOT EXISTS idx_tags_tag_event ON tags (tag, event_id);
    """,
    # v5 — persistent caches of immutable chain facts. Sync and the vote scout
    # re-fetched these every run because every cache was a per-process dict and
    # adapters/scan runs are constructed fresh by design. Cached facts are
    # immutable by construction (ERC-20 symbol/decimals, a pool's tokens and
    # kind, a completed epoch's final votes); GoPlus verdicts get a TTL instead.
    # Derived state like the rest of the ledger — dropping these only costs a
    # re-warm. Accessed via ledger/chain_cache.py; see
    # docs/design-logs/2026-07-09-1317-sync-caching-and-claimables-fix.md
    """
    CREATE TABLE token_meta (
        token    TEXT PRIMARY KEY,                  -- lowercase contract address
        symbol   TEXT NOT NULL,
        decimals INTEGER NOT NULL
    );

    CREATE TABLE pool_meta (
        pool             TEXT PRIMARY KEY,          -- lowercase pool (lp) address
        token0           TEXT NOT NULL,
        token1           TEXT NOT NULL,
        kind             TEXT NOT NULL,             -- 'CL100' | 'sAMM' | 'vAMM' | '?'
        epochs_synced_ts INTEGER NOT NULL DEFAULT 0 -- epoch start history is complete through
    );

    CREATE TABLE pool_epochs (
        pool       TEXT    NOT NULL,
        epoch_ts   INTEGER NOT NULL,                -- epoch start (completed epochs only)
        votes      REAL    NOT NULL,                -- final votes, veAERO units (analytical)
        had_bribes INTEGER NOT NULL,
        PRIMARY KEY (pool, epoch_ts)
    );

    CREATE TABLE token_checks (
        token      TEXT    PRIMARY KEY,             -- GoPlus verdicts; TTL enforced in code
        checked_ts INTEGER NOT NULL,
        risks      TEXT    NOT NULL                 -- JSON array of risk strings, [] = clean
    );

    CREATE TABLE token_first_seen (
        token    TEXT    PRIMARY KEY,               -- DefiLlama first-price ts; hits only
        first_ts INTEGER NOT NULL
    );
    """,
    # v6 — snapshots carry the sync run that wrote them. One sync writes its
    # snapshot groups (balances, aerodrome, morpho, 40acres) seconds apart,
    # each with its own now(), so "the latest snapshots" used to mean "every
    # row within 600s of the newest" — which silently merged two syncs that
    # landed inside that window and double-counted every position. The run id
    # says exactly which rows belong together. Existing rows get their ts as
    # a synthetic run id, which keeps each historical group distinct without
    # inventing an accuracy we do not have.
    """
    ALTER TABLE snapshots ADD COLUMN sync_run_id TEXT;
    UPDATE snapshots SET sync_run_id = 'pre-v6-' || ts WHERE sync_run_id IS NULL;
    CREATE INDEX IF NOT EXISTS idx_snapshots_run ON snapshots (sync_run_id);
    """,
    # v7 — event identities and checkpoints for the independent Aero Base importer.
    """
    CREATE TABLE aero_events (
        chain_id INTEGER NOT NULL,
        tx_hash TEXT NOT NULL,
        log_index INTEGER NOT NULL,
        block INTEGER NOT NULL,
        emitter TEXT NOT NULL,
        stake_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        data TEXT NOT NULL,
        PRIMARY KEY (chain_id, tx_hash, log_index)
    );
    CREATE INDEX idx_aero_events_stake ON aero_events (chain_id, stake_id, block, log_index);

    CREATE TABLE aero_checkpoints (
        chain_id INTEGER NOT NULL,
        stream TEXT NOT NULL,
        block INTEGER NOT NULL,
        PRIMARY KEY (chain_id, stream)
    );

    CREATE TABLE aero_positions (
        chain_id INTEGER NOT NULL,
        escrow TEXT NOT NULL,
        stake_id TEXT NOT NULL,
        block INTEGER NOT NULL,
        data TEXT NOT NULL,
        PRIMARY KEY (chain_id, escrow, stake_id)
    );
    """,
)

SCHEMA_VERSION = len(SCHEMA_MIGRATIONS)


def open_ledger(db_path: Path) -> sqlite3.Connection:
    """Open (creating if needed) the ledger DB, migrated to the latest schema.

    Connection-wide PRAGMAs tune SQLite for this workload: a single-writer
    app that reads a lot. WAL lets readers run concurrently with the
    background sync writer; NORMAL (vs FULL) only risks the last transaction
    on a power cut, which is acceptable for derived state rebuildable from
    chain. mmap + cache_size keep the working set in memory.
    """
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    # journal_mode is persistent (stored in the DB file header); set once.
    conn.execute("PRAGMA journal_mode = WAL")
    # The rest are per-connection and must be set every time.
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA temp_store = MEMORY")
    conn.execute("PRAGMA mmap_size = 268435456")  # 256 MiB
    conn.execute("PRAGMA cache_size = -65536")  # 64 MiB page cache
    # WAL keeps readers off the writer's back, but two writers still collide:
    # the vote scout (background thread, own connection) writes chain-fact
    # caches while a sync may be writing the ledger. Wait, don't fail.
    conn.execute("PRAGMA busy_timeout = 5000")
    apply_migrations(conn)
    return conn


def apply_migrations(conn: sqlite3.Connection) -> None:
    current = schema_version(conn)
    if current > SCHEMA_VERSION:
        raise RuntimeError(
            f"ledger schema version {current} is newer than this build supports "
            f"({SCHEMA_VERSION}); upgrade hrusha instead of downgrading the database"
        )
    for version in range(current + 1, SCHEMA_VERSION + 1):
        try:
            conn.executescript(
                "BEGIN;\n"
                + SCHEMA_MIGRATIONS[version - 1]
                + f"\nPRAGMA user_version = {version};\nCOMMIT;"
            )
        except sqlite3.Error:
            conn.rollback()
            raise


def schema_version(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])
