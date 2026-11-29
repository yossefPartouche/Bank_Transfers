# Live replay

Real runs of our API, recorded and played back slowly (1 ms lasts 1 s), so you can watch what
happens inside: phones → worker threads → pool connections → Postgres rows and tables.
Nothing is simulated: every dot is a real request, every time a real measurement.

```bash
uv run python -m scripts.live.replay            # http://localhost:8070
```

## What it shows

Nine small cases, each with a few key moments (**next moment ▶**):

| # | Case | What you see |
|---|---|---|
| 1 | Nina pays Alice 100 € | the whole path; at COMMIT both balances and the transfer appear at once |
| 2 | The server dies mid-transfer | the worker is killed; Postgres throws the transaction away, nothing lost |
| 3 | Nina and Tom pay Alice at once | the second waits for Alice's row, then reads the new balance |
| 4 | Carol (100 €) sends 30 € to 5 friends | they queue on Carol's row: 3 paid, 2 refused, never below 0 |
| 5 | Alice and Bob pay each other at once | rows locked in id order: no deadlock |
| 6 | Same as 3, via 2 servers | the lock lives in Postgres, shared by both servers |
| 7 | 5 transfers, a pool of 2 | the pool sets the pace: 3 wait for a connection |
| 8 | Bob reads Alice's balance mid-transfer | a read never waits for a lock and never sees a draft |
| 9 | Nina double-clicks | same Idempotency-Key: the UNIQUE key stops the second, both get the same 201 |

On screen: a lock = 🔒 on the row, a dashed balance = written but not committed yet, the right
panel = the story of the selected request. **Scale: races** (`/race`) runs two recordings side by
side: guess which setup finishes first (more workers? a bigger pool?).

## Record again

Each case shows the commit it was recorded on and whether it was checked against the database.
**Record again on my code** re-records it on the current code (Postgres must be running).

```bash
uv run python -m scripts.live.record --scenario all     # all cases, each re-run until it happens
uv run python -m scripts.live.check scripts/live/traces/case3-two-pay-alice.json
```

`probe.py` runs inside the API workers and timestamps each step; `app/` is never modified.
Cases and their texts: `scenarios.py`.
