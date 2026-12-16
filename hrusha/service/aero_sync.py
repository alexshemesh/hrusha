"""Checkpoint finalized Aero Base history without changing legacy ledger records."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterable
from functools import partial

from hrusha.adapters.aero import CHAIN_ID, ESCROW, AeroBase, AeroEvent
from hrusha.providers.interface import ProviderError


def _checkpoint(conn: sqlite3.Connection, stream: str) -> int | None:
    row = conn.execute(
        "SELECT block FROM aero_checkpoints WHERE chain_id = ? AND stream = ?",
        (CHAIN_ID, stream),
    ).fetchone()
    return row[0] if row else None


def _save_checkpoint(conn: sqlite3.Connection, stream: str, block: int) -> None:
    conn.execute(
        """
        INSERT INTO aero_checkpoints (chain_id, stream, block) VALUES (?, ?, ?)
        ON CONFLICT (chain_id, stream) DO UPDATE SET block = excluded.block
        """,
        (CHAIN_ID, stream, block),
    )


def _scan(
    conn: sqlite3.Connection,
    stream: str,
    first: int,
    head: int,
    span: int,
    fetch: Callable[[int, int], Iterable[AeroEvent]],
) -> int:
    checkpoint = _checkpoint(conn, stream)
    if checkpoint is not None and checkpoint > head:
        raise ProviderError("Base finalized head is behind the stored Aero checkpoint")
    start = first if checkpoint is None else checkpoint + 1
    inserted = 0
    for lower in range(start, head + 1, span):
        upper = min(lower + span - 1, head)
        rows = [
            (
                CHAIN_ID,
                e.tx_hash,
                e.log_index,
                e.block,
                e.emitter,
                str(e.stake_id),
                e.kind,
                json.dumps(e.data),
            )
            for e in fetch(lower, upper)
        ]
        with conn:
            inserted += conn.executemany(
                """
                INSERT INTO aero_events
                    (chain_id, tx_hash, log_index, block, emitter, stake_id, kind, data)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (chain_id, tx_hash, log_index) DO NOTHING
                """,
                rows,
            ).rowcount
            _save_checkpoint(conn, stream, upper)
    return inserted


def _stake_transfers(conn: sqlite3.Connection):
    return conn.execute(
        """
        SELECT stake_id, first_block, owner FROM (
            SELECT stake_id, json_extract(data, '$.to') AS owner,
                   MIN(block) OVER (PARTITION BY stake_id) AS first_block,
                   ROW_NUMBER() OVER (PARTITION BY stake_id ORDER BY block DESC, log_index DESC)
                       AS recency
            FROM aero_events
            WHERE chain_id = ? AND emitter = ? AND kind = 'transfer'
        )
        WHERE recency = 1
        ORDER BY stake_id
        """,
        (CHAIN_ID, ESCROW.lower()),
    ).fetchall()


def sync_aero_base(
    conn: sqlite3.Connection,
    aero: AeroBase,
    addresses: Iterable[str],
    span: int,
) -> dict:
    """Catch up scoped event history, then atomically replace current Base positions."""
    if span < 1:
        raise ValueError("Aero log block span must be positive")
    wallets = {address.lower() for address in addresses}
    head = aero.finalized_block()
    deployment = _checkpoint(conn, "deployment")
    if deployment is None:
        deployment = aero.deployment_block(head)
        with conn:
            _save_checkpoint(conn, "deployment", deployment)
    if deployment > head:
        raise ProviderError("Base finalized head is behind the Aero deployment")

    inserted = 0
    for wallet in sorted(wallets):
        inserted += _scan(
            conn,
            f"wallet:{wallet}",
            deployment,
            head,
            span,
            partial(aero.transfers, wallet),
        )

    stakes = _stake_transfers(conn)
    managers = {}
    if stakes:
        inserted += _scan(conn, "registry", deployment, head, span, aero.reward_managers)
        managers = {
            data["manager"]: (data["gauge"], block, index)
            for raw, block, index in conn.execute(
                """
                SELECT data, block, log_index FROM aero_events
                WHERE chain_id = ? AND kind = 'gauge_registered'
                """,
                (CHAIN_ID,),
            )
            for data in (json.loads(raw),)
        }
    for stake_id, first, _ in stakes:
        inserted += _scan(
            conn,
            f"stake:{stake_id}:{first}",
            first,
            head,
            span,
            partial(aero.stake_events, int(stake_id), managers),
        )

    cooldown = aero.cooldown(head)
    positions = {}
    for stake_id, _, owner in stakes:
        if owner in wallets:
            position = aero.position(int(stake_id), head, cooldown)
            if position["owner"] != owner:
                raise ProviderError("Base Aero escrow ownership does not match the scanned history")
            positions[stake_id] = position

    with conn:
        conn.execute("DELETE FROM aero_positions WHERE chain_id = ?", (CHAIN_ID,))
        conn.executemany(
            """
            INSERT INTO aero_positions (chain_id, escrow, stake_id, block, data)
            VALUES (?, ?, ?, ?, ?)
            """,
            [
                (CHAIN_ID, ESCROW.lower(), stake_id, head, json.dumps(position))
                for stake_id, position in positions.items()
            ],
        )
        _save_checkpoint(conn, "positions", head)

    return {
        "chain_id": CHAIN_ID,
        "finalized_block": head,
        "events_added": inserted,
        "stakes_discovered": len(stakes),
        "positions": positions,
    }
