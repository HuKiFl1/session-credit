"""Adversarial tests for isolated markets.

Each test is an attack that worked against the first market implementation:
self-signed or unescrowed jobs, one job backing many borrows, sybil payers,
share inflation, backdated ts, and a few smaller holes from the review.
"""

from __future__ import annotations

import os

import pytest

from session_credit.fakechain import FakeChain
from session_credit.market import Book, MarketError
from session_credit.schema import ZERO_CID, sign

TS = 1_700_000_000
MODEL = "0x" + "ab" * 32


def seed() -> bytes:
    return os.urandom(32)


def did_of(raw: bytes) -> str:
    return sign("vault", {}, raw, TS, "0" * 16)["from"]


class World:
    def __init__(self) -> None:
        self.chain = FakeChain()
        self.book = Book(self.chain)
        self.n = 100
        self.ts = TS
        self.supplier = seed()

    def tick(self) -> int:
        self.ts += 1
        return self.ts

    def sign(self, kind: str, body: dict, raw: bytes, ts: int | None = None) -> dict:
        self.n += 1
        return sign(kind, body, raw, self.tick() if ts is None else ts, f"{self.n:016x}")

    def apply(self, kind: str, body: dict, raw: bytes, ts: int | None = None) -> dict:
        env = self.sign(kind, body, raw, ts)
        self.book.apply(env)
        return env

    def fund(self, raw: bytes, amount: int) -> None:
        self.chain.credit(did_of(raw), str(amount))

    def market(self, **overrides) -> dict:
        body = {
            "model": MODEL,
            "max_latency_ms": 2000,
            "flops": 1000,
            "confidential": False,
            "lltv_bps": 10_000,
            "charge_bps": 0,
            "repay_window_ms": 10_000,
            "draw_window_ms": 5_000,
            "guild": False,
            "curator": did_of(self.supplier),
        }
        body.update(overrides)
        return self.apply("market", body, self.supplier)

    def supply(self, market: dict, amount: int, raw: bytes | None = None) -> dict:
        who = self.supplier if raw is None else raw
        return self.apply("supply", {"market": market["cid"], "amount": str(amount)}, who)

    def job_env(self, payer: bytes, borrower: bytes, budget: int, ts: int | None = None) -> dict:
        body = {
            "model": MODEL,
            "max_latency_ms": 2000,
            "flops": 1000,
            "confidential": False,
            "budget": str(budget),
        }
        body["borrower"] = did_of(borrower)
        return self.sign("job", body, payer, ts)

    def job(self, payer: bytes, borrower: bytes, budget: int) -> dict:
        env = self.job_env(payer, borrower, budget)
        self.book.apply(env)
        return env

    def borrow_env(self, market: dict, job: dict, fee: int, raw: bytes, ts: int | None = None) -> dict:
        body = {"market": market["cid"], "job": job["cid"], "fee": str(fee), "member": ZERO_CID}
        return self.sign("borrow", body, raw, ts)

    def borrow(self, market: dict, job: dict, fee: int, raw: bytes) -> dict:
        env = self.borrow_env(market, job, fee, raw)
        self.book.apply(env)
        return env

    def settle(self, borrow: dict, fee: int, miner: str) -> None:
        request = {"model": MODEL, "max_latency_ms": 2000, "flops": 1000, "confidential": False, "fee": str(fee)}
        self.book.pay(borrow["cid"], request, miner, self.tick())
        now = self.tick()
        self.book.window(borrow["cid"], now, session_final_at=now)

    def receipt(self, borrow: dict, job: dict, owed: int, raw: bytes) -> dict:
        body = {
            "loan": borrow["cid"],
            "job": job["cid"],
            "lender_amt": str(owed),
            "borrower_amt": "0",
            "session": borrow["cid"],
        }
        return self.apply("receipt", body, raw)


def assets(world: World, market: dict) -> int:
    return world.book.markets[market["cid"]].assets


def idle(world: World, market: dict) -> int:
    return world.book.markets[market["cid"]].idle


# ---- 1. drain --------------------------------------------------------------


def test_agent_cannot_sign_its_own_job_and_borrow_against_it():
    world = World()
    world.fund(world.supplier, 1_000)
    market = world.market()
    world.supply(market, 1_000)
    attacker = seed()
    world.fund(attacker, 1_000)
    with pytest.raises(MarketError):
        job = world.job(attacker, attacker, 1_000)
        world.borrow(market, job, 1_000, attacker)
    assert idle(world, market) == 1_000


def test_payer_cannot_borrow_against_a_job_naming_someone_else():
    world = World()
    world.fund(world.supplier, 1_000)
    market = world.market()
    world.supply(market, 1_000)
    payer, other = seed(), seed()
    world.fund(payer, 1_000)
    job = world.job(payer, other, 1_000)
    with pytest.raises(MarketError):
        world.borrow(market, job, 1_000, payer)
    assert idle(world, market) == 1_000


def test_stranger_cannot_borrow_against_another_agents_job():
    world = World()
    world.fund(world.supplier, 1_000)
    market = world.market()
    world.supply(market, 1_000)
    payer, hired, stranger = seed(), seed(), seed()
    world.fund(payer, 500)
    job = world.job(payer, hired, 500)
    with pytest.raises(MarketError):
        world.borrow(market, job, 500, stranger)
    assert idle(world, market) == 1_000


def test_unescrowed_job_cannot_back_a_borrow():
    world = World()
    world.fund(world.supplier, 1_000)
    market = world.market()
    world.supply(market, 1_000)
    payer, borrower = seed(), seed()
    with pytest.raises(MarketError):
        job = world.job(payer, borrower, 1_000)
        world.borrow(market, job, 1_000, borrower)
    assert idle(world, market) == 1_000


def test_job_budget_is_locked_out_of_the_payers_liquid():
    world = World()
    payer, borrower = seed(), seed()
    world.fund(payer, 100)
    job = world.job(payer, borrower, 100)
    assert world.chain.balance(did_of(payer)) == 0
    assert world.chain.escrow_of(job["cid"]) == 100


def test_same_funds_cannot_escrow_two_jobs():
    world = World()
    world.fund(world.supplier, 1_000)
    market = world.market()
    world.supply(market, 1_000)
    payer, borrower = seed(), seed()
    world.fund(payer, 100)
    first = world.job(payer, borrower, 100)
    world.borrow(market, first, 100, borrower)
    with pytest.raises(MarketError):
        second = world.job(payer, borrower, 100)
        world.borrow(market, second, 100, borrower)
    assert idle(world, market) == 900


def test_one_job_cannot_back_many_borrows():
    world = World()
    world.fund(world.supplier, 1_000)
    market = world.market()
    world.supply(market, 1_000)
    payer, borrower = seed(), seed()
    world.fund(payer, 10)
    job = world.job(payer, borrower, 10)
    world.borrow(market, job, 10, borrower)
    for _ in range(4):
        with pytest.raises(MarketError):
            world.borrow(market, job, 10, borrower)
    assert idle(world, market) == 990


def test_borrows_against_one_job_cannot_sum_over_its_budget():
    world = World()
    world.fund(world.supplier, 1_000)
    market = world.market(charge_bps=1_000, lltv_bps=10_000)
    world.supply(market, 1_000)
    payer, borrower = seed(), seed()
    world.fund(payer, 110)
    job = world.job(payer, borrower, 110)
    world.borrow(market, job, 60, borrower)  # owes 66
    with pytest.raises(MarketError):
        world.borrow(market, job, 50, borrower)  # would owe 55 more
    world.borrow(market, job, 40, borrower)  # owes 44: exactly 110
    assert idle(world, market) == 900


def test_lltv_applies_to_the_sum_of_borrows_on_a_job():
    world = World()
    world.fund(world.supplier, 1_000)
    market = world.market(lltv_bps=5_000)
    world.supply(market, 1_000)
    payer, borrower = seed(), seed()
    world.fund(payer, 100)
    job = world.job(payer, borrower, 100)
    world.borrow(market, job, 30, borrower)
    with pytest.raises(MarketError):
        world.borrow(market, job, 30, borrower)
    world.borrow(market, job, 20, borrower)
    assert idle(world, market) == 950


def test_sybil_payer_with_no_balance_cannot_drain_suppliers():
    world = World()
    world.fund(world.supplier, 1_000)
    market = world.market(repay_window_ms=6_000)
    world.supply(market, 1_000)
    payer, borrower, miner = seed(), seed(), seed()  # one party, three DIDs
    try:
        job = world.job(payer, borrower, 1_000)
        drawn = world.borrow(market, job, 1_000, borrower)
        world.settle(drawn, 1_000, did_of(miner))
        world.book.default(drawn["cid"], world.ts + 10_000)
    except MarketError:
        pass
    assert world.chain.balance(did_of(miner)) == 0
    assert assets(world, market) == 1_000


def test_borrowed_fees_recycled_into_new_jobs_still_leave_the_market_whole():
    world = World()
    world.fund(world.supplier, 200)
    market = world.market(repay_window_ms=6_000)
    world.supply(market, 200)
    payer, borrower, miner = seed(), seed(), seed()  # one party
    world.fund(payer, 100)
    start = 100
    loans = []
    try:
        first_job = world.job(payer, borrower, 100)
        first = world.borrow(market, first_job, 100, borrower)
        world.settle(first, 100, did_of(miner))
        loans.append(first)
        # The miner payout is the attacker's money now; recycle it.
        second_job = world.job(miner, borrower, 100)
        second = world.borrow(market, second_job, 100, borrower)
        world.settle(second, 100, did_of(miner))
        loans.append(second)
    except MarketError:
        pass
    for loan in loans:
        world.book.default(loan["cid"], world.ts + 10_000)
    held = sum(world.chain.balance(did_of(k)) for k in (payer, borrower, miner))
    assert assets(world, market) == 200
    assert idle(world, market) == 200
    assert held <= start


# ---- 2. share math ---------------------------------------------------------


def _pump(world: World, market: dict, rounds: int) -> None:
    """First supplier inflates the share price with charges it pays itself."""
    payer, borrower, miner = seed(), seed(), seed()
    for _ in range(rounds):
        fee = idle(world, market)
        world.fund(payer, 2 * fee)
        job = world.job(payer, borrower, 2 * fee)
        drawn = world.borrow(market, job, fee, borrower)
        world.settle(drawn, fee, did_of(miner))
        world.receipt(drawn, job, 2 * fee, payer)


def test_first_depositor_cannot_round_a_later_supply_to_zero():
    world = World()
    attacker, victim = seed(), seed()
    world.fund(attacker, 1)
    world.fund(victim, 1_000)
    market = world.market(charge_bps=10_000)
    world.supply(market, 1, attacker)
    _pump(world, market, 10)  # assets 1024 on one real unit of supply
    world.supply(market, 1_000, victim)
    assert world.book.markets[market["cid"]].shares[did_of(victim)] > 0


def test_first_depositor_cannot_skim_a_later_supply():
    world = World()
    attacker, victim = seed(), seed()
    world.fund(attacker, 1)
    world.fund(victim, 1_500)
    market = world.market(charge_bps=10_000)
    world.supply(market, 1, attacker)
    _pump(world, market, 10)
    world.supply(market, 1_500, victim)
    shares = world.book.markets[market["cid"]].shares[did_of(victim)]
    world.apply("withdraw", {"market": market["cid"], "shares": str(shares)}, victim)
    assert world.chain.balance(did_of(victim)) >= 1_499


def test_charge_rounds_up_for_a_tiny_fee():
    world = World()
    world.fund(world.supplier, 100)
    market = world.market(charge_bps=1)
    world.supply(market, 100)
    payer, borrower = seed(), seed()
    world.fund(payer, 2)
    job = world.job(payer, borrower, 2)
    drawn = world.borrow(market, job, 1, borrower)
    assert world.book.borrows[drawn["cid"]].charge == 1


# ---- 3. ordering -----------------------------------------------------------


def test_backdated_borrow_cannot_use_an_expired_membership():
    world = World()
    curator, borrower, payer = seed(), seed(), seed()
    world.fund(curator, 100)
    market = world.market(guild=True, curator=did_of(curator))
    world.supply(market, 100, curator)
    member = world.apply("member", {"member": did_of(borrower), "expiry": TS + 50}, curator)
    world.fund(payer, 100)
    job = world.job(payer, borrower, 100)
    world.ts = TS + 500
    world.fund(curator, 1)
    world.supply(market, 1, curator)  # the book has now seen ts > expiry
    late = world.sign(
        "borrow",
        {"market": market["cid"], "job": job["cid"], "fee": "10", "member": member["cid"]},
        borrower,
        TS + 40,
    )
    with pytest.raises(MarketError):
        world.book.apply(late)
    assert late["cid"] not in world.book.borrows


def test_replay_uses_arrival_order_not_signer_ts():
    world = World()
    world.fund(world.supplier, 100)
    market = world.market()
    supplied = world.supply(market, 100)
    payer, borrower = seed(), seed()
    world.fund(payer, 100)
    job = world.job(payer, borrower, 100)
    shares = world.book.markets[market["cid"]].shares[did_of(world.supplier)]
    borrow = world.borrow_env(market, job, 100, borrower, ts=TS + 100)
    # The supplier signs its exit later but backdates it ahead of the borrow.
    exit_ = world.sign("withdraw", {"market": market["cid"], "shares": str(shares)}, world.supplier, ts=TS + 90)
    fresh = Book(FakeChain())
    fresh.chain.credit(did_of(world.supplier), "100")
    fresh.chain.credit(did_of(payer), "100")
    log = [
        market,
        supplied,
        job,
        borrow,
        exit_,
    ]
    fresh.replay(log)
    assert borrow["cid"] in fresh.borrows


# ---- review findings -------------------------------------------------------


def test_only_the_job_payer_can_sign_the_receipt():
    world = World()
    world.fund(world.supplier, 100)
    market = world.market(charge_bps=1_000)
    world.supply(market, 100)
    payer, borrower, stranger = seed(), seed(), seed()
    world.fund(payer, 110)
    world.fund(stranger, 110)
    job = world.job(payer, borrower, 110)
    drawn = world.borrow(market, job, 100, borrower)
    world.settle(drawn, 100, did_of(seed()))
    with pytest.raises(MarketError):
        world.receipt(drawn, job, 110, stranger)
    assert world.chain.balance(did_of(stranger)) == 110


def test_receipt_must_name_the_borrows_job_and_session():
    world = World()
    world.fund(world.supplier, 100)
    market = world.market()
    world.supply(market, 100)
    payer, borrower = seed(), seed()
    world.fund(payer, 100)
    job = world.job(payer, borrower, 100)
    drawn = world.borrow(market, job, 100, borrower)
    world.settle(drawn, 100, did_of(seed()))
    body = {
        "loan": drawn["cid"],
        "job": "0x" + "11" * 32,
        "lender_amt": "100",
        "borrower_amt": "0",
        "session": "0x" + "22" * 32,
    }
    with pytest.raises(MarketError):
        world.apply("receipt", body, payer)


def test_vault_cannot_mint_its_own_shares():
    world = World()
    vault_key = seed()
    world.fund(vault_key, 50)
    vault = world.apply("vault", {}, vault_key)
    with pytest.raises(MarketError):
        world.apply("deposit", {"vault": vault["cid"], "amount": "50"}, vault_key)
    assert world.book.vaults[vault["cid"]].total_shares == 0


def test_one_did_cannot_run_two_vaults_over_one_balance():
    world = World()
    vault_key = seed()
    world.apply("vault", {}, vault_key)
    with pytest.raises(MarketError):
        world.apply("vault", {}, vault_key)


def test_fraud_when_the_miner_spent_the_fee_is_a_clean_rejection():
    world = World()
    world.fund(world.supplier, 100)
    market = world.market()
    world.supply(market, 100)
    payer, borrower, miner = seed(), seed(), seed()
    world.fund(payer, 100)
    job = world.job(payer, borrower, 100)
    drawn = world.borrow(market, job, 100, borrower)
    world.settle(drawn, 100, did_of(miner))
    world.chain.debit(did_of(miner), 100)  # miner moved the money on
    with pytest.raises(MarketError):
        world.book.fraud(drawn["cid"], world.tick())
    assert world.book.borrows[drawn["cid"]].state == "session_final"


def test_market_with_draw_window_past_repay_window_is_rejected():
    world = World()
    with pytest.raises(Exception):
        world.market(draw_window_ms=10_000, repay_window_ms=10)
    assert world.book.markets == {}


def test_future_dated_ts_is_rejected_against_the_arrival_clock():
    world = World()
    world.fund(world.supplier, 100)
    market = world.market()
    ahead = world.sign("supply", {"market": market["cid"], "amount": "100"}, world.supplier, ts=TS + 10**9)
    with pytest.raises(MarketError):
        world.book.apply(ahead, now=TS + 10)
    assert world.book.clock < TS + 10**9
    world.book.apply(world.sign("supply", {"market": market["cid"], "amount": "100"}, world.supplier, ts=TS + 20), now=TS + 20)
    assert idle(world, market) == 100


# ---- job release -----------------------------------------------------------


def test_payer_releases_only_the_unreserved_budget():
    world = World()
    world.fund(world.supplier, 100)
    market = world.market()
    world.supply(market, 100)
    payer, borrower = seed(), seed()
    world.fund(payer, 100)
    job = world.job(payer, borrower, 100)
    drawn = world.borrow(market, job, 30, borrower)
    with pytest.raises(MarketError):
        world.apply("release", {"job": job["cid"]}, borrower)
    world.apply("release", {"job": job["cid"]}, payer)
    assert world.chain.balance(did_of(payer)) == 70
    assert world.chain.escrow_of(job["cid"]) == 30
    with pytest.raises(MarketError):
        world.borrow(market, job, 10, borrower)
    # The unpaid session expires: its reservation goes back to the payer.
    world.book.expire(drawn["cid"], world.ts + 5_000)
    assert world.chain.balance(did_of(payer)) == 100
    assert world.chain.escrow_of(job["cid"]) == 0
    assert idle(world, market) == 100


def test_receipt_is_paid_from_the_job_escrow():
    world = World()
    world.fund(world.supplier, 100)
    market = world.market(charge_bps=1_000)
    world.supply(market, 100)
    payer, borrower = seed(), seed()
    world.fund(payer, 150)
    job = world.job(payer, borrower, 150)
    drawn = world.borrow(market, job, 100, borrower)
    world.settle(drawn, 100, did_of(seed()))
    world.receipt(drawn, job, 110, payer)
    assert idle(world, market) == 110
    assert world.chain.escrow_of(job["cid"]) == 40
    world.apply("release", {"job": job["cid"]}, payer)
    assert world.chain.balance(did_of(payer)) == 40


def test_rejected_message_leaves_no_partial_state():
    world = World()
    world.fund(world.supplier, 100)
    market = world.market()
    world.supply(market, 100)
    before = (world.chain._liquid.copy(), world.chain._escrow.copy(), world.book.clock)
    payer, borrower = seed(), seed()
    world.fund(payer, 50)
    liquid = world.chain._liquid.copy()
    with pytest.raises(MarketError):
        world.job(payer, payer, 50)
    assert world.chain._liquid == liquid
    assert world.chain._escrow == before[1]
    assert world.book.clock == before[2]
