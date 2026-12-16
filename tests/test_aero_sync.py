"""Regression coverage for Aero history replay and the additive schema."""

from __future__ import annotations

import json
import sqlite3

import pytest

from hrusha.adapters.aero import ESCROW, ZERO_ADDRESS, AeroEvent
from hrusha.ledger.store import SCHEMA_MIGRATIONS, open_ledger
from hrusha.service.aero_sync import sync_aero_base

OWNER = "0x" + "1" * 40
BUYER = "0x" + "2" * 40


class FakeAero:
    head = 14
    fail = False

    def finalized_block(self):
        return self.head

    def deployment_block(self, head):
        return 10

    def transfers(self, wallet, start, end):
        for block, sender, recipient in [(11, ZERO_ADDRESS, OWNER), (15, OWNER, BUYER)]:
            if start <= block <= end and wallet in (sender, recipient):
                yield AeroEvent(
                    f"0x{block:x}",
                    0,
                    block,
                    ESCROW.lower(),
                    42,
                    "transfer",
                    {"from": sender, "to": recipient},
                )

    def reward_managers(self, start, end):
        return []

    def stake_events(self, stake, managers, start, end):
        if self.fail and start <= 13 <= end:
            raise RuntimeError("RPC interrupted")
        if start <= 11 <= end:
            yield AeroEvent("0xb", 1, 11, "voter", stake, "gauges_allocated", {})
        if start <= 13 <= end:
            yield AeroEvent("0xd", 0, 13, "manager", stake, "fee_claim", {"amount": str(2**90)})

    def cooldown(self, block):
        return 169_200

    def position(self, stake, block, cooldown):
        return {"owner": OWNER if block < 15 else BUYER, "allocation_power": "100"}


def test_backfill_replays_and_keeps_history_after_sale(tmp_path):
    conn = open_ledger(tmp_path / "ledger.db")
    aero = FakeAero()
    first = sync_aero_base(conn, aero, [OWNER], 2)
    assert first["events_added"] == 3
    assert first["positions"]["42"]["owner"] == OWNER
    assert sync_aero_base(conn, aero, [OWNER], 2)["events_added"] == 0

    aero.head = 15
    sold = sync_aero_base(conn, aero, [OWNER], 2)
    assert sold["positions"] == {}
    assert sold["events_added"] == 1
    bought = sync_aero_base(conn, aero, [OWNER, BUYER], 2)
    assert bought["events_added"] == 0
    assert bought["positions"]["42"]["owner"] == BUYER
    claim = conn.execute("SELECT data FROM aero_events WHERE kind = 'fee_claim'").fetchone()[0]
    assert json.loads(claim)["amount"] == str(2**90)
    conn.close()


def test_rpc_failure_resumes_from_last_committed_range(tmp_path):
    conn = open_ledger(tmp_path / "ledger.db")
    aero = FakeAero()
    aero.fail = True
    with pytest.raises(RuntimeError, match="RPC interrupted"):
        sync_aero_base(conn, aero, [OWNER], 2)
    assert conn.execute(
        "SELECT block FROM aero_checkpoints WHERE stream = 'stake:42:11'"
    ).fetchone() == (12,)
    assert conn.execute("SELECT COUNT(*) FROM aero_positions").fetchone() == (0,)
    aero.fail = False
    assert sync_aero_base(conn, aero, [OWNER], 2)["events_added"] == 1
    assert conn.execute("SELECT COUNT(*) FROM aero_events").fetchone() == (3,)
    conn.close()


def test_schema_upgrade_preserves_legacy_rows(tmp_path):
    path = tmp_path / "ledger.db"
    conn = sqlite3.connect(path)
    for migration in SCHEMA_MIGRATIONS[:-1]:
        conn.executescript(migration)
    conn.execute("PRAGMA user_version = 6")
    conn.execute(
        """
        INSERT INTO events (id, ts, chain, tx_hash, block, kind, token, amount_native, address,
                            source, epoch_id)
        VALUES (12, 123, 'base', '0xlegacy', 1, 'transfer_in', 'AERO', '2', 'wallet',
                'aerodrome-voting', '2026-07-02')
        """
    )
    conn.execute("INSERT INTO tags VALUES (12, 'claim', 'manual')")
    conn.execute("INSERT INTO sync_state VALUES ('transfers_cursor:wallet', '123')")
    conn.commit()
    legacy_tables = ("events", "tags", "sync_state", "snapshots", "epochs", "pool_epochs")
    legacy = {table: list(conn.execute(f"SELECT * FROM {table}")) for table in legacy_tables}
    conn.close()

    conn = open_ledger(path)
    sync_aero_base(conn, FakeAero(), [OWNER], 2)
    after = {table: list(conn.execute(f"SELECT * FROM {table}")) for table in legacy_tables}
    assert after == legacy
    conn.close()


def test_adapter_reads_only_payouts_after_manager_registration(monkeypatch):
    from hexbytes import HexBytes
    from web3 import Web3

    from hrusha.adapters.aero import CLAIM_FEES, CLAIM_INCENTIVES, AeroBase

    w3 = Web3()
    aero = AeroBase(w3)
    registered = "0x" + "3" * 40
    claim_token = "0x" + "5" * 40
    gauge = "0x" + "6" * 40

    def word(value):
        return HexBytes(value.to_bytes(32, "big"))

    def payout(manager, signature, detail, log_index):
        return {
            "address": manager,
            "blockNumber": 13,
            "logIndex": log_index,
            "transactionHash": HexBytes("0x99"),
            "topics": [HexBytes(signature), word(42), word(int(OWNER, 16)), word(detail)],
            "data": w3.codec.encode(["uint256"], [2**90]),
        }

    def logs(address, topics, start, end):
        assert (start, end) == (11, 14)
        if isinstance(address, str):
            return []
        assert address == [registered]
        assert topics == [[CLAIM_FEES, CLAIM_INCENTIVES], "0x" + f"{42:064x}"]
        return [
            payout(registered, CLAIM_FEES, int(claim_token, 16), 0),
            payout(registered, CLAIM_FEES, int(claim_token, 16), 1),
            payout(registered, CLAIM_INCENTIVES, 7, 2),
        ]

    def call(address, signature, inputs, args, outputs, block):
        assert block == 13
        assert address == registered and signature == "incentive(uint256)" and args == [7]
        return (claim_token, 0, 0, 0, 0, ZERO_ADDRESS)

    monkeypatch.setattr(aero, "_logs", logs)
    monkeypatch.setattr(aero, "_call", call)
    events = list(aero.stake_events(42, {registered: (gauge, 13, 0)}, 11, 14))
    assert [(event.log_index, event.kind) for event in events] == [
        (1, "fee_claim"),
        (2, "incentive_claim"),
    ]
    assert [event.data["program_id"] for event in events] == [None, "7"]
    assert all(event.data["amount"] == str(2**90) for event in events)
    assert all(event.data["token"] == claim_token for event in events)
