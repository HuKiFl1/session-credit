"""Isolated session markets.

One market is one pinned session and one loan-to-value. Supplied FLOP is shared
inside that market and cannot fund another. The borrower receives a session key,
never a transferable balance. Every borrow is backed by a job budget that the
payer escrowed from its own liquid balance. Rules: SPEC.md.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field

from session_credit.draw import DrawError, expire as draw_expire
from session_credit.draw import open_session, pay as draw_pay, transfer as draw_transfer
from session_credit.fakechain import FakeChain
from session_credit.loan import LoanError, reduce
from session_credit.schema import ZERO_CID, SchemaError, verify

_SESSION_FIELDS = ("model", "max_latency_ms", "flops", "confidential")

# ERC-4626 style virtual offset (Morpho Blue uses the same constants). The
# market always behaves as if VIRTUAL_SHARES shares and VIRTUAL_ASSETS assets
# already exist, so the first supplier cannot inflate the share price enough
# to round a later supply down to zero.
VIRTUAL_SHARES = 10**6
VIRTUAL_ASSETS = 1

# How far a signer's ts may sit from the indexer's arrival clock when the
# caller passes ``now`` to ``apply``.
MAX_SKEW_MS = 60_000

# Loan states in which the fee is still owed to the market.
_LIVE = frozenset({"drawn", "session_settled", "session_final"})


class MarketError(Exception):
    """A market message was rejected and no integer moved."""


def _restore_into(current: dict, saved: dict, skip: str | None = None) -> None:
    for name in list(current):
        if name != skip and name not in saved:
            del current[name]
    for name, value in saved.items():
        if name == skip:
            continue
        live = current.get(name)
        if isinstance(value, dict) and isinstance(live, dict):
            merged = {}
            for key, row in value.items():
                old = live.get(key)
                if old is not None and type(old) is type(row) and hasattr(row, "__dict__"):
                    old.__dict__.clear()
                    old.__dict__.update(row.__dict__)
                    merged[key] = old
                else:
                    merged[key] = row
            live.clear()
            live.update(merged)
        elif isinstance(value, set) and isinstance(live, set):
            live.clear()
            live.update(value)
        else:
            current[name] = value


@dataclass
class _Market:
    envelope: dict
    idle: int = 0
    outstanding: int = 0
    total_shares: int = 0
    shares: dict[str, int] = field(default_factory=dict)

    @property
    def assets(self) -> int:
        return self.idle + self.outstanding


@dataclass
class _Job:
    envelope: dict
    budget: int
    used: int = 0  # reserved by live borrows plus already paid to markets
    reserved: int = 0  # owed by live borrows, still in the job escrow
    released: bool = False

    @property
    def payer(self) -> str:
        return self.envelope["from"]

    @property
    def borrower(self) -> str:
        return self.envelope["b"]["borrower"]


@dataclass
class _Borrow:
    envelope: dict
    job: dict
    fee: int
    charge: int
    draw_expiry: int
    repay_deadline: int
    state: str
    miner: str | None = None
    claim: dict | None = None
    settled: bool = False  # the job reservation has been paid or released


@dataclass
class _Vault:
    envelope: dict
    shares: dict[str, int] = field(default_factory=dict)
    total_shares: int = 0


class Book:
    """Replay signed market messages onto one FakeChain."""

    def __init__(self, chain: FakeChain) -> None:
        if not isinstance(chain, FakeChain):
            raise MarketError("chain must be a FakeChain")
        self.chain = chain
        self.markets: dict[str, _Market] = {}
        self.borrows: dict[str, _Borrow] = {}
        self.vaults: dict[str, _Vault] = {}
        self.vault_dids: set[str] = set()
        self.jobs: dict[str, _Job] = {}
        self.members: dict[str, dict] = {}
        self.clock = 0
        self._seen: set[str] = set()

    # ---- transactions -------------------------------------------------

    def _snapshot(self) -> tuple[dict, dict]:
        book = {k: copy.deepcopy(v) for k, v in self.__dict__.items() if k != "chain"}
        return book, copy.deepcopy(self.chain.__dict__)

    def _restore(self, snap: tuple[dict, dict]) -> None:
        # Restore in place so rows a caller already holds stay live.
        book, chain = snap
        _restore_into(self.__dict__, book, skip="chain")
        _restore_into(self.chain.__dict__, chain)

    def _atomic(self, fn, *args, **kwargs):
        snap = self._snapshot()
        try:
            result = fn(*args, **kwargs)
            self._check_invariants()
            return result
        except (MarketError, SchemaError):
            self._restore(snap)
            raise
        except (DrawError, LoanError, ValueError) as exc:
            self._restore(snap)
            raise MarketError(str(exc)) from exc

    # ---- signed messages ----------------------------------------------

    def replay(self, envelopes: list, arrivals: list[int] | None = None) -> list[str]:
        """Apply messages in arrival (list) order. Failures are dropped.

        ``arrivals``, when given, is the indexer clock at which each message
        arrived and is passed to ``apply`` as ``now``. Signer ``ts`` never
        reorders the log.
        """
        if arrivals is not None and len(arrivals) != len(envelopes):
            raise MarketError("arrivals must match envelopes")
        dropped: list[str] = []
        for i, envelope in enumerate(envelopes):
            try:
                self.apply(envelope, None if arrivals is None else arrivals[i])
            except (MarketError, SchemaError):
                cid = envelope.get("cid") if isinstance(envelope, dict) else None
                dropped.append(cid if isinstance(cid, str) else "")
        return dropped

    def apply(self, envelope: dict, now: int | None = None) -> None:
        self._atomic(self._apply, envelope, now)

    def _apply(self, envelope: dict, now: int | None) -> None:
        verified = verify(envelope)
        cid = verified["cid"]
        if cid in self._seen:
            raise MarketError("message already applied")
        ts = verified["ts"]
        if ts < self.clock:
            raise MarketError("ts goes backwards")
        if now is not None:
            if type(now) is not int or isinstance(now, bool):
                raise MarketError("now must be an integer")
            if abs(ts - now) > MAX_SKEW_MS:
                raise MarketError("ts is too far from arrival time")
        kind = verified["t"]
        handler = {
            "market": self._market,
            "supply": self._supply,
            "withdraw": self._withdraw,
            "job": self._job,
            "release": self._release,
            "borrow": self._borrow,
            "member": self._member,
            "receipt": self._receipt,
            "vault": self._vault,
            "deposit": self._deposit,
            "redeem": self._redeem,
        }.get(kind)
        if handler is None:
            raise MarketError("message is not a market message")
        handler(verified)
        self._seen.add(cid)
        self.clock = ts

    # ---- driver events (session settlement, windows, verdicts) --------

    def pay(self, borrow_cid: str, request: dict, miner: str, now: int) -> None:
        self._atomic(self._pay, borrow_cid, request, miner, now)

    def _pay(self, borrow_cid: str, request: dict, miner: str, now: int) -> None:
        borrow = self._borrow_row(borrow_cid)
        next_state = self._reduce(borrow, "session_settled", now)
        draw_pay(self.chain, borrow_cid, request, miner, now)
        borrow.miner = miner
        borrow.state = next_state

    def transfer(self, borrow_cid: str, to: str, amount: str) -> None:
        self._borrow_row(borrow_cid)
        try:
            draw_transfer(self.chain, borrow_cid, to, amount)
        except DrawError as exc:
            raise MarketError(str(exc)) from exc

    def expire(self, borrow_cid: str, now: int) -> None:
        self._atomic(self._expire, borrow_cid, now)

    def _expire(self, borrow_cid: str, now: int) -> None:
        borrow = self._borrow_row(borrow_cid)
        market = self.markets[borrow.envelope["b"]["market"]]
        before = self.chain.escrow_of(borrow_cid)
        draw_expire(self.chain, borrow_cid, now)
        if before > 0 and self.chain.escrow_of(borrow_cid) == 0:
            borrow.state = self._reduce(borrow, "expire", now)
            market.idle += before
            market.outstanding -= before
            self._unreserve(borrow)

    def window(self, borrow_cid: str, now: int, *, session_final_at: int | None = None, receipt_final_at: int | None = None) -> None:
        borrow = self._borrow_row(borrow_cid)
        borrow.state = self._reduce(
            borrow,
            "window",
            now,
            session_final_at=session_final_at,
            receipt_final_at=receipt_final_at,
        )

    def fraud(self, borrow_cid: str, now: int) -> None:
        self._atomic(self._fraud, borrow_cid, now)

    def _fraud(self, borrow_cid: str, now: int) -> None:
        borrow = self._borrow_row(borrow_cid)
        market = self.markets[borrow.envelope["b"]["market"]]
        next_state = self._reduce(borrow, "fraud", now)
        held = self.chain.escrow_of(borrow_cid)
        if held:
            self.chain.release_escrow(borrow_cid, market.envelope["cid"])
        elif borrow.miner is not None:
            if self.chain.balance(borrow.miner) < borrow.fee:
                raise MarketError("miner cannot return the fee")
            self.chain.debit(borrow.miner, borrow.fee)
            self.chain.credit(market.envelope["cid"], str(borrow.fee))
        else:
            raise MarketError("no fee to refund")
        borrow.state = next_state
        market.idle += borrow.fee
        market.outstanding -= borrow.fee
        self._unreserve(borrow)

    def default(self, borrow_cid: str, now: int) -> None:
        self._atomic(self._default, borrow_cid, now)

    def _default(self, borrow_cid: str, now: int) -> None:
        borrow = self._borrow_row(borrow_cid)
        market = self.markets[borrow.envelope["b"]["market"]]
        next_state = self._reduce(borrow, "deadline", now)
        if next_state != "defaulted":
            borrow.state = next_state
            return
        held = self.chain.escrow_of(borrow_cid)
        if held:
            # The session was never paid: the fee goes back to idle.
            self.chain.release_escrow(borrow_cid, market.envelope["cid"])
            market.idle += held
            market.outstanding -= held
            self._unreserve(borrow)
        else:
            # The session was paid: the job escrow repays fee + charge.
            self._collect(borrow, market)
        borrow.state = next_state
        member = borrow.envelope["b"]["member"]
        borrow.claim = {"job": borrow.job["cid"], "member": None if member == ZERO_CID else member}

    # ---- handlers -----------------------------------------------------

    def _market(self, envelope: dict) -> None:
        self.markets[envelope["cid"]] = _Market(envelope)

    def _supply(self, envelope: dict) -> None:
        market = self._require_market(envelope["b"]["market"])
        body = market.envelope["b"]
        if body["guild"] and envelope["from"] != body["curator"]:
            raise MarketError("only the curator may supply a guild market")
        amount = int(envelope["b"]["amount"])
        minted = self._preview_mint(market, amount)
        if self.chain.balance(envelope["from"]) < amount:
            raise MarketError("insufficient liquid")
        self.chain.debit(envelope["from"], amount)
        self.chain.credit(market.envelope["cid"], str(amount))
        market.idle += amount
        market.total_shares += minted
        market.shares[envelope["from"]] = market.shares.get(envelope["from"], 0) + minted

    def _withdraw(self, envelope: dict) -> None:
        market = self._require_market(envelope["b"]["market"])
        shares = int(envelope["b"]["shares"])
        held = market.shares.get(envelope["from"], 0)
        if shares > held:
            raise MarketError("share balance is too small")
        # Round assets down: the protocol keeps the remainder.
        out = shares * (market.assets + VIRTUAL_ASSETS) // (market.total_shares + VIRTUAL_SHARES)
        if out <= 0 or out > market.idle:
            raise MarketError("withdraw exceeds idle")
        market_id = market.envelope["cid"]
        self.chain.debit(market_id, out)
        self.chain.credit(envelope["from"], str(out))
        market.idle -= out
        market.total_shares -= shares
        market.shares[envelope["from"]] = held - shares

    def _job(self, envelope: dict) -> None:
        payer = envelope["from"]
        if envelope["b"]["borrower"] == payer:
            raise MarketError("a job payer cannot hire itself")
        budget = int(envelope["b"]["budget"])
        # Escrow the whole budget from the payer's own liquid balance. A
        # borrower never holds liquid FLOP, so borrowed fees cannot fund this.
        if self.chain.balance(payer) < budget:
            raise MarketError("payer cannot escrow the budget")
        self.chain.lock_escrow(payer, envelope["cid"], budget)
        self.jobs[envelope["cid"]] = _Job(envelope, budget)

    def _release(self, envelope: dict) -> None:
        job = self.jobs.get(envelope["b"]["job"])
        if job is None:
            raise MarketError("unknown job")
        if envelope["from"] != job.payer:
            raise MarketError("only the payer may release a job")
        if job.released:
            raise MarketError("job already released")
        free = self.chain.escrow_of(job.envelope["cid"]) - job.reserved
        if free > 0:
            self.chain.release_escrow_amount(job.envelope["cid"], job.payer, free)
        job.released = True

    def _member(self, envelope: dict) -> None:
        self.members[envelope["cid"]] = envelope

    def _borrow(self, envelope: dict) -> None:
        market = self._require_market(envelope["b"]["market"])
        job = self.jobs.get(envelope["b"]["job"])
        if job is None:
            raise MarketError("unknown job")
        if job.released:
            raise MarketError("job has been released")
        if envelope["from"] == job.payer:
            raise MarketError("borrower cannot be the job payer")
        if envelope["from"] != job.borrower:
            raise MarketError("job does not name this borrower")
        params = market.envelope["b"]
        if any(job.envelope["b"][field] != params[field] for field in _SESSION_FIELDS):
            raise MarketError("job does not match the market")
        fee = int(envelope["b"]["fee"])
        if fee > market.idle:
            raise MarketError("fee exceeds idle")
        # Round the charge up so a tiny fee cannot dodge it.
        charge = -(-fee * params["charge_bps"] // 10_000)
        owed = fee + charge
        used = job.used + owed
        if used * 10_000 > job.budget * params["lltv_bps"] or used > job.budget:
            raise MarketError("borrow exceeds lltv of the job budget")
        if self.chain.escrow_of(job.envelope["cid"]) - job.reserved < owed:
            raise MarketError("job escrow cannot cover the borrow")
        self._check_member(envelope, params)
        ts = envelope["ts"]
        draw_expiry = ts + params["draw_window_ms"]
        repay_deadline = ts + params["repay_window_ms"]
        state = reduce(None, "offer", ts, draw_expiry=draw_expiry, repay_deadline=repay_deadline)
        state = reduce(state, "accept", ts, draw_expiry=draw_expiry, repay_deadline=repay_deadline)
        state = reduce(state, "draw", ts, draw_expiry=draw_expiry, repay_deadline=repay_deadline)
        market_id = market.envelope["cid"]
        self.chain.lock_escrow(market_id, envelope["cid"], fee)
        pinned = {field: params[field] for field in _SESSION_FIELDS}
        pinned["fee"] = envelope["b"]["fee"]
        open_session(self.chain, envelope["cid"], market_id, envelope["from"], draw_expiry, pinned)
        market.idle -= fee
        market.outstanding += fee
        job.used = used
        job.reserved += owed
        self.borrows[envelope["cid"]] = _Borrow(
            envelope, job.envelope, fee, charge, draw_expiry, repay_deadline, state
        )

    def _receipt(self, envelope: dict) -> None:
        borrow = self.borrows.get(envelope["b"]["loan"])
        if borrow is None:
            raise MarketError("unknown borrow")
        if borrow.state != "session_final":
            raise MarketError("receipt is not due")
        job = self.jobs[borrow.job["cid"]]
        if envelope["from"] != job.payer:
            raise MarketError("only the job payer may sign the receipt")
        if envelope["b"]["job"] != borrow.job["cid"] or envelope["b"]["session"] != borrow.envelope["cid"]:
            raise MarketError("receipt does not match the borrow")
        if int(envelope["b"]["lender_amt"]) != borrow.fee + borrow.charge:
            raise MarketError("lender amount must equal fee plus charge")
        market = self.markets[borrow.envelope["b"]["market"]]
        borrow.state = self._reduce(borrow, "receipt", envelope["ts"])
        self._collect(borrow, market)

    def _vault(self, envelope: dict) -> None:
        if envelope["from"] in self.vault_dids:
            raise MarketError("this DID already runs a vault")
        self.vaults[envelope["cid"]] = _Vault(envelope)
        self.vault_dids.add(envelope["from"])

    def _deposit(self, envelope: dict) -> None:
        vault = self.vaults.get(envelope["b"]["vault"])
        if vault is None:
            raise MarketError("unknown vault")
        if envelope["from"] == vault.envelope["from"]:
            raise MarketError("a vault cannot deposit into itself")
        amount = int(envelope["b"]["amount"])
        if self.chain.balance(envelope["from"]) < amount:
            raise MarketError("insufficient liquid")
        self.chain.debit(envelope["from"], amount)
        self.chain.credit(vault.envelope["from"], str(amount))
        vault.total_shares += amount
        vault.shares[envelope["from"]] = vault.shares.get(envelope["from"], 0) + amount

    def _redeem(self, envelope: dict) -> None:
        vault = self.vaults.get(envelope["b"]["vault"])
        if vault is None:
            raise MarketError("unknown vault")
        shares = int(envelope["b"]["shares"])
        held = vault.shares.get(envelope["from"], 0)
        if shares > held:
            raise MarketError("vault share balance is too small")
        liquid = self.chain.balance(vault.envelope["from"])
        if shares > liquid:
            raise MarketError("redeem exceeds vault liquid")
        self.chain.debit(vault.envelope["from"], shares)
        self.chain.credit(envelope["from"], str(shares))
        vault.total_shares -= shares
        vault.shares[envelope["from"]] = held - shares

    # ---- helpers ------------------------------------------------------

    def _collect(self, borrow: _Borrow, market: _Market) -> None:
        """Pay fee + charge from the job escrow into the market."""
        if borrow.settled:
            raise MarketError("borrow already settled")
        job = self.jobs[borrow.job["cid"]]
        owed = borrow.fee + borrow.charge
        self.chain.release_escrow_amount(job.envelope["cid"], market.envelope["cid"], owed)
        job.reserved -= owed
        market.outstanding -= borrow.fee
        market.idle += owed
        borrow.settled = True

    def _unreserve(self, borrow: _Borrow) -> None:
        """The borrow ended with nothing owed: free its slice of the job."""
        if borrow.settled:
            raise MarketError("borrow already settled")
        job = self.jobs[borrow.job["cid"]]
        owed = borrow.fee + borrow.charge
        job.reserved -= owed
        job.used -= owed
        if job.released:
            self.chain.release_escrow_amount(job.envelope["cid"], job.payer, owed)
        borrow.settled = True

    def _check_member(self, borrow: dict, params: dict) -> None:
        member_cid = borrow["b"]["member"]
        if not params["guild"]:
            if member_cid != ZERO_CID:
                raise MarketError("member must be the zero cid")
            return
        member = self.members.get(member_cid)
        if member is None:
            raise MarketError("unknown member")
        if member["from"] != params["curator"]:
            raise MarketError("member treasury is not the curator")
        if member["b"]["member"] != borrow["from"]:
            raise MarketError("member does not name the borrower")
        if borrow["ts"] >= member["b"]["expiry"]:
            raise MarketError("member message has expired")

    def _preview_mint(self, market: _Market, amount: int) -> int:
        # Round shares down: the protocol keeps the remainder.
        minted = amount * (market.total_shares + VIRTUAL_SHARES) // (market.assets + VIRTUAL_ASSETS)
        if minted <= 0:
            raise MarketError("mint is zero")
        return minted

    def _require_market(self, cid: str) -> _Market:
        market = self.markets.get(cid)
        if market is None:
            raise MarketError("unknown market")
        return market

    def _borrow_row(self, cid: str) -> _Borrow:
        borrow = self.borrows.get(cid)
        if borrow is None:
            raise MarketError("unknown borrow")
        return borrow

    def _reduce(
        self,
        borrow: _Borrow,
        event: str,
        now: int,
        *,
        session_final_at: int | None = None,
        receipt_final_at: int | None = None,
    ) -> str:
        try:
            return reduce(
                borrow.state,
                event,
                now,
                draw_expiry=borrow.draw_expiry,
                repay_deadline=borrow.repay_deadline,
                session_final_at=session_final_at,
                receipt_final_at=receipt_final_at,
            )
        except LoanError as exc:
            raise MarketError(str(exc)) from exc

    def _check_invariants(self) -> None:
        for market in self.markets.values():
            if market.idle < 0 or market.outstanding < 0 or market.total_shares < 0:
                raise MarketError("negative ledger")
            if sum(market.shares.values()) != market.total_shares:
                raise MarketError("share balances do not sum")
            if self.chain.balance(market.envelope["cid"]) != market.idle:
                raise MarketError("market cash does not match idle")
            live = sum(
                b.fee
                for b in self.borrows.values()
                if b.envelope["b"]["market"] == market.envelope["cid"] and not b.settled
            )
            if live != market.outstanding:
                raise MarketError("outstanding does not match live borrows")
        for cid, job in self.jobs.items():
            if job.reserved < 0 or job.used < job.reserved or job.used > job.budget:
                raise MarketError("job budget ledger is wrong")
            if self.chain.escrow_of(cid) < job.reserved:
                raise MarketError("job escrow does not cover its borrows")
            live = sum(b.fee + b.charge for b in self.borrows.values() if b.job["cid"] == cid and not b.settled)
            if live != job.reserved:
                raise MarketError("job reservations do not match live borrows")
