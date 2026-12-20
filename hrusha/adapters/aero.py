"""Read the MetaDEX03 Aero deployment on Base.

Addresses and signatures come from dromos-labs/metadex-public, specifically
deployment-addresses/{root,leaf}-base.json and the V3 contract interfaces.
"""

from __future__ import annotations

from dataclasses import dataclass
from itertools import batched

from web3 import Web3

from hrusha.providers.interface import ProviderError

CHAIN_ID = 8453
AERO_CONTRACT = "0x3f5bF3EdAc59d650D8fDf9657a71F2f904A3a4Ee"
ESCROW = "0xBF7977E1521e9a3032bf7243Ee4712f311f13915"
LEAF_VOTER = "0x382409fad8503FbCdbB27A4211551fa03e884078"
FACTORY_REGISTRY = "0x7b2A2c12dC5Ea2a31455952a05031C3E4BB28F3E"
ZERO_ADDRESS = "0x" + "0" * 40
REWARD_MANAGER_BATCH = 100


def _signature(text: str) -> str:
    return Web3.to_hex(Web3.keccak(text=text))


GAUGE_REGISTERED = _signature("GaugeRegistered(address,address,address,address)")
TRANSFER = _signature("Transfer(address,address,uint256)")
GAUGES_ALLOCATED = _signature("GaugesAllocated(uint256,(address,uint128,bytes)[],uint256)")
DEALLOCATED = _signature("Deallocated(uint256,uint128)")
EMERGENCY_DEALLOCATION = _signature("EmergencyDeallocationApplied(uint256)")
CHAIN_ALLOCATED = _signature("ChainAllocated(uint256,uint128,uint128,uint256)")
CLAIM_FEES = _signature("ClaimFees(uint256,address,address,uint256)")
CLAIM_INCENTIVES = _signature("ClaimIncentives(uint256,address,uint256,uint256)")


def _topic(value: int | str) -> str:
    number = int(value, 16) if isinstance(value, str) else value
    return f"0x{number:064x}"


def _address(word: bytes) -> str:
    return Web3.to_checksum_address(bytes(word[-20:]))


@dataclass(frozen=True)
class AeroEvent:
    tx_hash: str
    log_index: int
    block: int
    emitter: str
    stake_id: int
    kind: str
    data: dict

    @classmethod
    def from_log(cls, row, stake_id: int, kind: str, data: dict) -> AeroEvent:
        return cls(
            Web3.to_hex(row["transactionHash"]),
            row["logIndex"],
            row["blockNumber"],
            row["address"].lower(),
            stake_id,
            kind,
            data,
        )


class AeroBase:
    def __init__(self, w3: Web3):
        self.w3 = w3

    def finalized_block(self) -> int:
        if self.w3.eth.chain_id != CHAIN_ID:
            raise ProviderError("Aero tracking requires a Base mainnet RPC")
        return self.w3.eth.get_block("finalized")["number"]

    def deployment_block(self, head: int) -> int:
        if not self.w3.eth.get_code(ESCROW, head):
            raise ProviderError("Aero VotingEscrow is absent at the finalized Base block")
        low, high = 0, head
        while low < high:
            mid = (low + high) // 2
            if self.w3.eth.get_code(ESCROW, mid):
                high = mid
            else:
                low = mid + 1
        return low

    def _logs(self, address: str | list[str], topics: list, start: int, end: int):
        return self.w3.eth.get_logs(
            {"address": address, "topics": topics, "fromBlock": start, "toBlock": end}
        )

    def reward_managers(self, start: int, end: int):
        for row in self._logs(FACTORY_REGISTRY, [GAUGE_REGISTERED], start, end):
            (manager,) = self.w3.codec.decode(["address"], row["data"])
            gauge = _address(row["topics"][1])
            yield AeroEvent.from_log(
                row, 0, "gauge_registered", {"manager": manager.lower(), "gauge": gauge.lower()}
            )

    def transfers(self, wallet: str, start: int, end: int):
        wallet_topic = _topic(wallet)
        for topics in ([TRANSFER, wallet_topic], [TRANSFER, None, wallet_topic]):
            for row in self._logs(ESCROW, topics, start, end):
                _, sender, recipient, stake_id = row["topics"]
                yield AeroEvent.from_log(
                    row,
                    int.from_bytes(stake_id),
                    "transfer",
                    {"from": _address(sender).lower(), "to": _address(recipient).lower()},
                )

    def stake_events(
        self,
        stake_id: int,
        managers: dict[str, tuple[str, int, int]],
        start: int,
        end: int,
    ):
        signatures = [
            GAUGES_ALLOCATED,
            CHAIN_ALLOCATED,
            DEALLOCATED,
            EMERGENCY_DEALLOCATION,
        ]
        for row in self._logs(LEAF_VOTER, [signatures, _topic(stake_id)], start, end):
            signature = Web3.to_hex(row["topics"][0])
            decode = self.w3.codec.decode
            if signature == GAUGES_ALLOCATED:
                legs, _ = decode(["(address,uint128,bytes)[]", "uint256"], row["data"])
                yield AeroEvent.from_log(
                    row,
                    stake_id,
                    "gauges_allocated",
                    {"requested": {gauge: str(amount) for gauge, amount, _ in legs}},
                )
            elif signature == CHAIN_ALLOCATED:
                delta, total, _ = decode(["uint128", "uint128", "uint256"], row["data"])
                yield AeroEvent.from_log(
                    row,
                    stake_id,
                    "chain_allocated",
                    {"delta": str(delta), "total": str(total)},
                )
            elif signature == DEALLOCATED:
                (amount,) = decode(["uint128"], row["data"])
                yield AeroEvent.from_log(row, stake_id, "deallocated", {"amount": str(amount)})
            elif signature == EMERGENCY_DEALLOCATION:
                yield AeroEvent.from_log(row, stake_id, "emergency_deallocation", {})
        yield from self._claims(stake_id, managers, start, end)

    def _claims(
        self,
        stake_id: int,
        managers: dict[str, tuple[str, int, int]],
        start: int,
        end: int,
    ):
        # Query registered managers to include both direct and forwarded payouts.
        eligible = [
            Web3.to_checksum_address(manager)
            for manager, (_, registered_block, _) in managers.items()
            if registered_block <= end
        ]
        topics = [[CLAIM_FEES, CLAIM_INCENTIVES], _topic(stake_id)]
        for batch in batched(eligible, REWARD_MANAGER_BATCH):
            for row in self._logs(list(batch), topics, start, end):
                manager = row["address"].lower()
                gauge, registered_block, registration_log = managers[manager]
                if (row["blockNumber"], row["logIndex"]) > (registered_block, registration_log):
                    yield from self._claim(row, stake_id, gauge)

    def _claim(self, row, stake_id: int, gauge: str):
        (amount,) = self.w3.codec.decode(["uint256"], row["data"])
        if not amount:
            return

        signature, _, recipient, detail = row["topics"]
        is_fee = Web3.to_hex(signature) == CLAIM_FEES
        program_id = None
        if is_fee:
            token = _address(detail)
        else:
            program_id = int.from_bytes(detail)
            token, *_ = self._call(
                Web3.to_checksum_address(row["address"]),
                "incentive(uint256)",
                ["uint256"],
                [program_id],
                ["address", "uint256", "uint256", "uint48", "uint48", "address"],
                row["blockNumber"],
            )
        yield AeroEvent.from_log(
            row,
            stake_id,
            "fee_claim" if is_fee else "incentive_claim",
            {
                "recipient": _address(recipient).lower(),
                "token": token.lower(),
                "gauge": gauge.lower(),
                "amount": str(amount),
                "program_id": None if program_id is None else str(program_id),
            },
        )

    def _call(self, address, signature, inputs, args, outputs, block):
        selector = Web3.keccak(text=signature)[:4]
        data = selector + self.w3.codec.encode(inputs, args)
        result = self.w3.eth.call({"to": address, "data": data}, block)
        return self.w3.codec.decode(outputs, result)

    def cooldown(self, block: int) -> int:
        (seconds,) = self._call(LEAF_VOTER, "allocationCooldown()", [], [], ["uint48"], block)
        return seconds

    def position(self, stake_id: int, block: int, cooldown: int) -> dict:
        def read(address, signature, outputs):
            return self._call(address, signature, ["uint256"], [stake_id], outputs, block)

        (owner,) = read(ESCROW, "ownerOf(uint256)", ["address"])
        amount, expiry, permanent = read(ESCROW, "staked(uint256)", ["uint128", "uint48", "bool"])
        (power,) = read(ESCROW, "balanceOfNFT(uint256)", ["uint256"])
        _, last, _, budget = read(
            LEAF_VOTER,
            "tokenStates(uint256)",
            ["address", "uint48", "bool", "uint128"],
        )
        (reduction,) = read(LEAF_VOTER, "accumulatedCooldownReduction(uint256)", ["uint48"])
        (gauges,) = read(LEAF_VOTER, "allocatedGauges(uint256)", ["address[]"])
        weights = {}
        for gauge in (*gauges, ZERO_ADDRESS):
            (weight,) = self._call(
                LEAF_VOTER,
                "allocations(uint256,address)",
                ["uint256", "address"],
                [stake_id, gauge],
                ["uint128"],
                block,
            )
            if weight:
                weights[gauge] = str(weight)
        return {
            "owner": owner.lower(),
            "token": AERO_CONTRACT.lower(),
            "staked": str(amount),
            "expiry": expiry,
            "permanent": permanent,
            "allocation_power": str(power),
            "base_budget": str(budget),
            "gauge_weights": weights,
            "next_allocation_ts": last + max(0, cooldown - reduction) if last else 0,
        }
