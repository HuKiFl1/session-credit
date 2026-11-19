# Isolated markets

Status: implemented in `session_credit/market.py`. Bilateral `offer` / `accept` loans in `schema.py` stay valid and do not share liquidity with a market.

An isolated market is one pinned session and one loan-to-value. Lending agents supply FLOP to that market. A borrowing agent draws one session key from the market's idle FLOP. Repaid charges accrue to every supplier in that market. FLOP in one market cannot fund a session in another.

The borrower never receives a transferable balance. The session key follows the rules of `draw.pay`, `draw.transfer`, and `draw.expire`: one matching request, no transfer, unused fee returned.

There is no on-chain interest-rate model, price oracle, or liquidator. The checks below are pure functions over signed messages. A live FLOP settlement path is out of scope; the ledger under test is `fakechain`.

## 1. Market

Anyone may sign a `market`. Two markets with the same parameters and different cids do not merge.

| Body field | Rule |
|---|---|
| `model` | `0x` + 64 lowercase hex, the model-weight hash |
| `max_latency_ms` | positive integer |
| `flops` | positive integer, the only session size this market funds |
| `confidential` | boolean |
| `lltv_bps` | integer, `1`–`10000`. `10000` means the repayment may equal the job budget |
| `charge_bps` | integer, `0`–`10000`. Charge on a draw is `ceil(fee * charge_bps / 10000)` |
| `repay_window_ms` | positive integer, at least `draw_window_ms`. `repay_deadline = borrow.ts + repay_window_ms` |
| `draw_window_ms` | positive integer. An unpaid session may be expired at `borrow.ts + draw_window_ms` |
| `guild` | boolean |
| `curator` | Ed25519 `did:key` |

When `guild` is false, `curator` is recorded and any DID may supply. When `guild` is true, only `curator` may supply, and a borrow must pass the member gate in §5.

Envelope rules are the ones in `schema.py`: types `market`, `supply`, `withdraw`, `job`, `release`, `borrow`; canonical JSON; cid over the unsigned envelope; Ed25519 signature over `session-credit-sig|` + cid; unknown fields rejected; amounts are decimal integer strings with no leading zeros.

## 2. Ledger inside one market

The market account on the ledger is the market cid. Its integers:

| Name | Meaning |
|---|---|
| `idle` | FLOP that can be withdrawn or drawn |
| `outstanding` | fees currently in session escrows |
| `total_shares` | claim units on `idle + outstanding` |

`total_assets = idle + outstanding`.

Invariants, checked after every successful message:

- `idle >= 0`, `outstanding >= 0`, `total_shares >= 0`
- the sum of supplier share balances equals `total_shares`
- the market's ledger balance equals `idle`
- `outstanding` equals the sum of `fee` over the market's live (unsettled) borrows
- a session escrow holds exactly one borrow's fee until `pay`, `expire`, or a refund
- for every job, its escrow holds at least `reserved`, and `reserved` equals the sum of `fee + charge` over its live borrows

A message or driver event that would break an invariant is rejected and every integer it touched, on the book and on the ledger, is restored.

## 3. Supply and withdraw

`supply` body: `market` (cid), `amount` (positive decimal string). The signer must hold `amount` as liquid FLOP. That amount moves from the signer into `idle`.

Shares use an ERC-4626 style virtual offset, the same constants as Morpho Blue: `VIRTUAL_SHARES = 10**6`, `VIRTUAL_ASSETS = 1`. Shares minted to the signer:

- mint `amount * (total_shares + VIRTUAL_SHARES) // (total_assets + VIRTUAL_ASSETS)`, rounded down
- the first supplier of `100` into an empty market receives `100 * 10**6` shares
- a mint of 0 shares is rejected and the FLOP does not move

The offset means a first supplier cannot inflate the share price with a tiny supply plus charges and then round later supplies down to nothing.

`withdraw` body: `market` (cid), `shares` (positive decimal string). The signer must hold at least that many shares.

Assets out = `shares * (total_assets + VIRTUAL_ASSETS) // (total_shares + VIRTUAL_SHARES)`, rounded down. Rounding always favors the market; dust left when the last shares burn stays in `idle` and accrues to the next supplier through the virtual offset. Reject when that is 0 or when it is greater than `idle`. Subtract the assets from `idle`, burn the shares, and return the assets to the signer's liquid balance. Borrowed principal is not withdrawable.

Unborrowed supply earns nothing. Charges increase `total_assets` only when a receipt is applied (§6), so the exchange rate `total_assets / total_shares` moves only then.

A guild market rejects `supply` whose `from` is not `curator`.

## 4. Job, the collateral

The borrower does not declare the budget. The payer signs a `job`:

| Body field | Rule |
|---|---|
| `model`, `max_latency_ms`, `flops`, `confidential` | must equal the market on the borrow |
| `budget` | positive decimal string, the most the job will repay for this session |
| `borrower` | Ed25519 `did:key`, the one agent allowed to borrow against this job. Must differ from the job's `from` |

When the job is applied, the whole `budget` moves from the payer's liquid balance into an escrow whose id is the job cid. A payer that cannot cover `budget` is rejected and the job does not exist. The same FLOP cannot escrow two jobs.

A borrower never receives liquid FLOP (§5), so borrowed fees cannot escrow a job directly. FLOP that reaches a miner is liquid; if the miner is controlled by the same party and escrows a new job with it, that new job is still full collateral, so the market stays whole (§6).

The job tracks:

- `used`: `fee + charge` of every borrow against it that is live or was repaid
- `reserved`: `fee + charge` of its live borrows, still inside the escrow

A borrow that ends with nothing owed (`expire`, `refunded`, or a default on an unpaid session) frees its slice: `used` and `reserved` both fall.

`release` body: `job` (cid). Only the job's payer may sign it. The escrow minus `reserved` returns to the payer, the job accepts no further borrows, and each live borrow's slice returns to the payer when that borrow ends with nothing owed. A second `release` is rejected.

A borrow that names a job with different session fields is rejected.

## 5. Borrow

`borrow` body: `market` (cid), `job` (cid), `fee` (positive decimal string), `member` (cid of a `member` message, or `0x` + 64 `0` digits when the market is not a guild).

Reject the borrow unless all of these hold at `borrow.ts`:

1. `market` and `job` verify, and the job's session fields equal the market.
2. `borrow.from` is not the job's payer and is the job's `borrower`. The job has not been released.
3. `fee <= idle`.
4. `charge = ceil(fee * charge_bps / 10000)`.
5. `(used + fee + charge) * 10000 <= budget * lltv_bps` and `used + fee + charge <= budget`, where `used` is the job's total before this borrow. One job can back several borrows, across any markets, but never more than its escrowed budget.
6. The job escrow minus `reserved` is at least `fee + charge`.
7. For a guild market, `member` verifies, `member.from == curator`, `member.b.member == borrow.from`, and `borrow.ts < member.b.expiry`. For any other market, `member` must be the all-zero cid and the member gate is skipped.
8. No earlier `borrow` with this cid has already drawn.

On success, add `fee + charge` to the job's `used` and `reserved`, move `fee` from `idle` to `outstanding` and lock it in a session escrow whose id is the borrow cid. The pinned request is the market's `model`, `max_latency_ms`, `flops`, `confidential`, and this `fee`. `draw.pay` and `draw.transfer` apply to that escrow: a mismatched request or a transfer moves nothing. `draw.expire` may return the fee when `now >= borrow.ts + draw_window_ms` and the session has not been paid. `pay` at or after that time is rejected.

`repay_deadline = borrow.ts + repay_window_ms`. `draw_expiry` for `loan.reduce` is `borrow.ts + draw_window_ms`. The borrow takes the role of the accept. `session_settled`, both challenge windows, `fraud`, and `deadline` keep their current meanings.

## 6. Receipt and failure

The existing `receipt` is the repayment. It must be signed by the job's payer. `loan` and `session` are the borrow cid, `job` is the borrow's job cid. `lender_amt` must equal `fee + charge`. `borrower_amt` is recorded and not moved by the market; the payer settles it with the borrower directly.

Apply a verified receipt only when the loan state allows `receipt` (state `session_final`). Then:

- `fee + charge` moves from the job escrow to the market; the job's `reserved` falls by that amount
- `outstanding` decreases by `fee`
- `idle` increases by `fee + charge`
- supplier shares are unchanged, so the charge raises the exchange rate

An upheld fraud verdict (`loan.reduce` → `refunded`) returns `fee` from the session escrow, or from the miner, to `idle`, decreases `outstanding` by `fee`, adds no charge, and frees the job slice. If the miner no longer holds the fee, the verdict is rejected and nothing moves; the loan then runs to `receipt` or `deadline`. A following receipt is rejected.

`expire` of an unpaid session returns `fee` to `idle`, decreases `outstanding` by `fee`, and frees the job slice.

`deadline` with no receipt (`defaulted`):

- if the session was never paid, the fee returns from the session escrow to `idle` and the job slice is freed; nothing is burned
- if the session was paid, the job escrow repays `fee + charge` exactly as a receipt would

Because every borrow is backed by escrow taken from a real balance, a default does not reduce `total_assets`. No other market is touched.

The claim recorded on default is the signed job cid and, for a guild market, the member message.

## 7. Curator vault

A vault is optional and does not change §§1–6.

The vault is an agent DID. Other agents sign `deposit` (`vault` cid, `amount`) and `redeem` (`vault` cid, `shares`). The vault signs `allocate` (`market` cid, `amount`), which is a `supply` whose `from` is the vault, and it signs `withdraw` on markets it supplied.

A DID may sign one `vault`. A second is rejected, so two vaults never share one liquid balance. A `deposit` signed by the vault DID itself is rejected; it would mint shares for FLOP that never moved.

`redeem` pays out only from the vault's liquid balance, which is deposits minus amounts currently supplied to markets plus assets the vault has withdrawn. A redeem that would need to pull from a market is rejected until the vault signs that withdraw.

Guild markets are how a treasury lends: the treasury is `curator`, it is the only supplier, and every borrow names a live member message.

## 8. What an indexer stores

Per market cid: the market message, `idle`, `outstanding`, `total_shares`, and each supplier's share balance.

Per job cid: the job, its escrow, `used`, `reserved`, and whether it was released.

Per borrow cid: the borrow, the job, the session escrow, and the `loan.reduce` state.

A client replays the signed messages in arrival order: the order the indexer received them, which is the list order passed to `replay`. Signer `ts` never reorders the log. The book keeps a clock equal to the `ts` of the last accepted message, and a message whose `ts` is below that clock is rejected. An indexer passes its arrival time as `now` (`apply(envelope, now)`, or `replay(envelopes, arrivals)`); then a message whose `ts` is more than `MAX_SKEW_MS` (60 000) from `now` in either direction is rejected. A message that fails a check in §§3–7 is dropped and does not change integers.

## 9. Acceptance tests

These are the exit tests for an implementation. All of them run on `FakeChain` with no network.

1. Two markets that differ only by `model` do not share `idle`. A borrow against one does not reduce the other.
2. First supplier of 100 receives `100 * 10**6` shares. A second supplier, after a charge has landed, receives strictly fewer shares than the amount supplied.
3. Withdraw of shares whose assets exceed `idle` is rejected and changes nothing. Withdraw of the idle portion returns that FLOP to the supplier.
4. A borrow with `fee + charge` above `budget * lltv_bps / 10000` is rejected. The boundary case that equals the limit is accepted. The same limit applies to the sum of all borrows on one job.
5. The session key cannot transfer. A second `pay`, or a `pay` with a different model, is rejected. `expire` before `pay` restores `idle`.
6. A receipt for `fee + charge` increases `idle` by that sum and leaves share counts unchanged. A later supplier gets fewer shares per FLOP than the first.
7. `defaulted` on an unpaid session returns the fee to `idle`; on a paid session it is repaid from the job escrow. Neither touches another market.
8. `refunded` restores `fee` to `idle` and adds no charge.
9. A guild market rejects a supply from anyone but `curator`, and rejects a borrow with a missing, expired, or wrong-member message.
10. A vault redeem greater than the vault's liquid balance is rejected while the vault's market supply is still outstanding.
11. A job whose payer cannot escrow `budget`, a job naming its own payer as borrower, a borrow by anyone but the job's `borrower`, and borrows whose sum exceeds the job budget are rejected (`tests/test_market_attacks.py`).
12. A first supplier who inflates the share price cannot round a later supply to zero or skim more than rounding dust from it.
13. A backdated message is rejected once the book has seen a later `ts`, and `replay` does not reorder by `ts`.

## 10. Known open issues

- **Driver events are trusted.** `pay`, `expire`, `window`, `fraud`, and `default` are method calls, not signed messages. Whoever drives the book picks the miner, the clock, and the finality times. A live deployment must bind these to a signed session-key spend by the borrower and to chain finality.
- **Arrival time is the indexer's word.** Without `now`, a signer can future-date `ts` and push the book clock forward, after which honest messages look backdated and are rejected. Pass `now` in any live indexer. Two indexers can still disagree on arrival order; this spec has no consensus.
- **Vault shares are 1:1 with deposits.** Market gains stay with the vault DID and any market loss falls on whoever redeems last. The vault DID can spend its liquid balance outside the book. A vault is a trusted curator.
- **`borrower_amt` is not enforced.** The market moves only `fee + charge`.
- **Zero-charge markets can be held idle for free.** With `charge_bps = 0`, a payer and borrower controlled by one party can draw a market's whole `idle` and let it expire, locking supplier liquidity for `draw_window_ms` at no cost beyond a temporarily escrowed budget. Curators should set a positive charge or a short draw window.
- **Job budget is locked until `release`.** A payer who never releases keeps the unreserved budget locked; that hurts only the payer.

