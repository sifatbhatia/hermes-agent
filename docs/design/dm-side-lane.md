# DM side-lane

## Decision

Use **bounded steer-into-the-running-turn**, not a parallel side session.

A Bot Mode DM already enters the canonical Bot Chat through `bot_relay.deliver` as one durable,
idempotent automation admission. When that admission is the FIFO head behind an already-running
turn, the owner now hands its text to the running turn through the same generation-fenced steer
transfer machinery as `prompt.steer_queued`:

- the admission remains durable and idempotent before any optimization is attempted;
- it is eligible only when it is the first queued row, so it never leapfrogs a human prompt that
  was already waiting;
- at most two queued admissions may be transferred into one execution generation by this automatic
  path;
- the agent receives the text through `AIAgent.steer()`, which appends a real user row only after
  the current tool batch / before the next model call. It never mutates earlier history, never
  changes the system prompt or tool list, and never interrupts a tool;
- if the turn ends before the text is consumed, the admission returns to its original FIFO place
  and runs normally. There is no lost DM and no second copy.

This is the only mechanism the current codebase can make both cache-safe and transcript-safe. A
parallel side session would start with a cold, necessarily incomplete copy of the Bot Chat (or
would need transcript mutation/sharing that does not exist), multiply provider cost, split memory
writes and produce a second personality context that later has to be reconciled back into the
canonical chat. Steering appends at a legal role boundary and preserves the cached prefix exactly as
the existing steer contract already does.

## Routing and receipt semantics

The DM still belongs to the canonical Bot Chat. The user sees the DM and the combined reply in
that chat; the sending bot's delivery receipt follows the transferred admission. When the receiving
turn completes, the receipt reads the receiving claim's stored final response and settles with it.
An interrupted receiving turn reports the delivery as cancelled. If the steer was never consumed,
the admission goes back to the queue and the existing delivery watcher follows its later normal
execution. Unknown execution is still never replayed.

Automatic steering is a scheduling optimization owned by the receiving authority, not a client
control operation. It therefore does not weaken the existing authorization model and does not make
arbitrary automation rows steerable through the public `prompt.steer_queued` RPC.

The one transient-failure retry (`bot:<id>:retry`) is the same logical DM, so `_maybe_retry` applies
the same transfer attempt after admitting it: whichever admission a sender's receipt follows takes
the side lane when a turn is running, or the ordinary FIFO when none is.

## Bounds and expiry

`BOT_SIDE_LANE_MAX_TRANSFERS = 2` per execution generation. The cap counts every in-flight transfer
for that generation, including interactive steers, because the scarce resource is model-turn context
and correctness, not rows in a table. A transfer expires at the receiving turn's settlement: consumed
text settles with that turn; unconsumed text reverts to its FIFO position. No separate side-session
pool, lease, or expiry sweeper is introduced.

## Protocol impact

No existing RPC or event shape changes. The implementation is internal to the owner and uses the
already-declared steer transfer settlement vocabulary (`steering`, `steered`, `interrupted`).
`bot_relay.deliver` may return a pending receipt sooner (`claimed` rather than waiting behind the
turn); that is additive information in an existing field. No new configuration key is required.
