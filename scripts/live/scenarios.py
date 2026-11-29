"""The small cases of "How it works": who pays whom, starting balances, and what must happen.

Record one:   python -m scripts.live.record --scenario two-pay-alice
Record all:   python -m scripts.live.record --scenario all

Each case is a few real transfers on today's code, all sent at the same instant (every client is
connected first, then they all wait at one starting line). The cases follow the steps: 1 the path,
2 step 1 (all or nothing), 3-4 step 2 (row lock), 5 step 3 (lock order), 6-7 step 4 (servers, pool).
A transfer is (payer, payee, cents) or (payer, payee, cents, server index) when `servers` > 1.
`reads` (optional): (who reads, whose balance, (min ms, max ms) after the transfers are sent): a
GET /accounts/{id} by someone who needs no account, traced like a transfer (case 8).
`crash`: "<op>:<n>", the worker is killed right after that statement (see probe.py). A case that needs a collision is
re-recorded until the collision really happened (`happened`), and the page then says so.

Money is in cents in the database and here (100_00 = 100 €). Only the people of the case exist in
the database (in this order: the order sets the ids, and rows are always locked in id order).

`moments`: what the page marks on the timeline, in order: (kind, sentence). The page finds when
each kind happened in the recording, then fills the sentence:
    thread    the most transfers holding a thread at once     {who} {n}
    lock      the first transfer locks its first row          {who} {row} {rows}
    wait      the first transfer that waits for a row         {who} {holder} {row}
    queue     the most transfers waiting for one row at once  {n} {holder} {row}
    handoff   the first waiting transfer gets its row         {who} {holder} {row}
    commit    the first COMMIT of a completed transfer        {who} {to}
    update    the first balance update ends (inside the transaction)   {who} {row}
    crash     the worker is killed (CRASH_AFTER)              {who}
    gone      Postgres dropped the dead connection, seen from outside: rows free   {who}
    last      the last COMMIT of a completed transfer         {who} {to}
    refused   the first refusal is saved                      {who} {needs}
    connwait  the most transfers waiting for a connection     {n} {pool}
    conngot   the first waiting transfer gets a connection    {who} {holder}
    end       the last answer reaches its phone               {done} {refused} {seen}
    read      a read (GET /accounts) runs, shown once the draft is there   {who} {row} {seen}
    checked   every transfer has looked its Idempotency-Key up (step 5)
    unique    a double click's INSERT hits the UNIQUE key: ROLLBACK      {who} {holder}
    replay    …then it finds the first one's transfer and answers with it   {who} {holder}
{who}, {holder}, {to} are first names (a transfer is named after the person who pays).
{bal:Name} is Name's balance at that moment, anywhere in any sentence.
"""

ALICE, BOB, CAROL, NINA, TOM = "Alice", "Bob", "Carol", "Nina", "Tom"
FRIENDS = ["Lea", "Omar", "Sara", "Hugo", "Maya"]
PAIRS = [("Liam", "Zoe"), ("Noah", "Ines"), ("Ethan", "Jade"), ("Yanis", "Emma"), ("Lucas", "Chloe")]


def eur(n):
    return n * 100


SCENARIOS = [
    {
        "id": "one-transfer", "n": 1,
        "title": "Nina pays Alice 100 €",
        "watch": "One transfer, the whole path: phone → worker thread → connection → the two rows → back.",
        "people": {ALICE: eur(1000), NINA: eur(500)},
        "transfers": [(NINA, ALICE, eur(100))],
        "workers": 1, "pool": 10,
        "moments": [
            ("thread", "{who}'s request reached worker 1. It gets a thread of its own: Python runs our "
                       "transfer code there."),
            ("lock", "With a connection from the pool, it starts a transaction and locks {rows}, one after "
                     "the other. Until it is done, no other transfer can touch these two balances."),
            ("commit", "COMMIT: Nina now has {bal:Nina}, Alice {bal:Alice}, and the transfer has its line. "
                       "All three appear at the same instant, and the rows unlock."),
            ("end", "The answer (201 created) is back on Nina's phone. The thread and the connection are "
                    "free for the next transfer."),
        ],
    },
    {
        "id": "crash", "n": 2,
        "title": "The server dies mid-transfer",
        "watch": "The worker is killed (like a power cut) right after Nina's balance is updated, before "
                 "Alice's. Does Nina lose 100 €?",
        "people": {ALICE: eur(1000), NINA: eur(500)},
        "transfers": [(NINA, ALICE, eur(100))],
        "workers": 1, "pool": 10, "crash": "update:1",
        "needs": "the worker killed mid-transfer, then Postgres dropping the transaction",
        "moments": [
            ("lock", "{who}'s transfer starts a transaction and locks {rows}."),
            ("update", "It wrote the transfer line, the two ledger lines, and Nina's new balance (400 €). "
                       "All inside the transaction: the table still says {bal:Nina}, nobody else can see it."),
            ("crash", "The worker is killed: SIGKILL, like a power cut. No COMMIT will ever come. Nina's "
                      "phone gets no answer, but Postgres still holds both rows (red padlocks)."),
            ("gone", "Postgres sees the connection die and throws the whole transaction away: no transfer "
                     "line, no ledger lines, Nina still has {bal:Nina}, Alice {bal:Alice}. All or nothing: "
                     "here, nothing. Nina's phone can't tell (that is step 5)."),
        ],
    },
    {
        "id": "two-pay-alice", "n": 3,
        "title": "Nina and Tom pay Alice at once",
        "watch": "Both need Alice's row. Watch the second one wait in line, then read the new balance.",
        "people": {ALICE: eur(1000), NINA: eur(500), TOM: eur(500)},
        "transfers": [(NINA, ALICE, eur(100)), (TOM, ALICE, eur(100))],
        "workers": 1, "pool": 10,
        "needs": "a lock wait",
        "moments": [
            ("lock", "{who} gets there first and locks {row}'s row."),
            ("wait", "{who} asks for {row}'s row too, but {holder} holds it: {who} waits in line, doing nothing."),
            ("handoff", "{holder}'s COMMIT unlocks the row: {who} gets it and reads {row}'s new balance, "
                        "{bal:Alice}. Nothing is computed from an old value."),
            ("last", "{who}'s COMMIT: Alice has {bal:Alice}. Both 100 € arrived, none lost."),
        ],
    },
    {
        "id": "carol-overspends", "n": 4,
        "title": "Carol (100 €) sends 30 € to 5 friends",
        "watch": "5 × 30 € = 150 € but Carol has 100 €. Who gets paid?",
        "people": {CAROL: eur(100), **{f: eur(100) for f in FRIENDS}},
        "transfers": [(CAROL, f, eur(30)) for f in FRIENDS],
        "workers": 1, "pool": 10,
        "needs": "3 completed, 2 refused, and transfers waiting in line for Carol's row",
        "moments": [
            ("lock", "{who} gets there first: it locks Carol's row."),
            ("queue", "{n} more transfers wait in line for Carol's row. Each will read the balance left "
                      "by the one before."),
            ("refused", "Carol has {bal:Carol} left, {who} needs {needs}: refused. The refusal is saved in "
                        "transfers too, and no money moves."),
            ("end", "{done} paid, {refused} refused. Carol has {bal:Carol}: never below 0."),
        ],
    },
    {
        "id": "crossed", "n": 5,
        "title": "Alice and Bob pay each other at once",
        "watch": "Each transfer needs both rows. Watch both ask for Alice's row first: no deadlock.",
        "people": {ALICE: eur(1000), BOB: eur(1000)},
        "transfers": [(ALICE, BOB, eur(200)), (BOB, ALICE, eur(50))],
        "workers": 1, "pool": 10,
        "needs": "a lock wait",
        "moments": [
            ("lock", "{who} locks Alice's row first, then Bob's: rows are always locked in the order of "
                     "their ids, whoever pays."),
            ("wait", "{who} also starts with Alice's row, so it waits holding nothing. If each had locked "
                     "its payer's row first, each would hold one row and wait for the other's: a deadlock. "
                     "Locking in id order makes that impossible."),
            ("handoff", "The COMMIT of {holder} unlocks both rows: {who} gets Alice's row, then Bob's."),
            ("last", "Done: Alice has {bal:Alice}, Bob {bal:Bob}. Both transfers went through, one after "
                     "the other."),
        ],
    },
    {
        "id": "two-servers", "n": 6,
        "title": "Nina and Tom pay Alice via 2 servers",
        "watch": "Same as case 3, but Nina goes through server 1 and Tom through server 2: two processes "
                 "that share nothing but Postgres.",
        "people": {ALICE: eur(1000), NINA: eur(500), TOM: eur(500)},
        "transfers": [(NINA, ALICE, eur(100), 0), (TOM, ALICE, eur(100), 1)],
        "servers": 2, "workers": 1, "pool": 10,
        "needs": "a lock wait across the two servers",
        "moments": [
            ("lock", "Two servers, two separate processes: each has its own memory, its own threads, its "
                     "own pool. {who} locks {row}'s row first."),
            ("wait", "{who} runs on the other server, yet waits for {row}'s row: the lock lives in Postgres, "
                     "which both servers share. A lock kept in Python memory would exist once per server "
                     "and let both through."),
            ("handoff", "{holder}'s COMMIT unlocks the row: {who} gets it and reads Alice's new balance, "
                        "{bal:Alice}."),
            ("last", "Alice has {bal:Alice}. More servers bring more threads and connections, but Alice "
                     "still has one row: her payers go through it one at a time."),
        ],
    },
    {
        "id": "small-pool", "n": 7,
        "title": "5 transfers at once, only 2 connections",
        "watch": "Nobody shares an account, so no row waits. The pool is cut to 2 connections for this "
                 "case (ours has 10), to see what happens when it is full.",
        "people": {p: eur(100) for pair in PAIRS for p in pair},
        "transfers": [(a, b, eur(20)) for a, b in PAIRS],
        "workers": 1, "pool": 2,
        "needs": "3 transfers waiting for a connection",
        "moments": [
            ("thread", "{n} transfers hold a thread at the same time: a worker runs up to 40 side by side."),
            ("connwait", "But the pool has only {pool} connections: {n} transfers wait for one."),
            ("conngot", "{holder} is done and gives its connection back: {who} takes it at once."),
            ("end", "All {done} done. The pool, not Postgres, set the pace: at most 2 at a time."),
        ],
    },
    {
        "id": "read-during", "n": 8,
        "title": "Bob reads Alice's balance mid-transfer",
        "watch": "Alice pays Nina 100 €. While Alice's row is locked, Bob asks for Alice's balance "
                 "(GET /accounts). Does he wait? Does he see the new balance?",
        "people": {ALICE: eur(1000), NINA: eur(500)},
        "transfers": [(ALICE, NINA, eur(100))],
        # (who reads, whose balance, sent this many ms after the transfer: picked at random in the
        # range at each try, so that one try lands while Alice's new balance is still a draft).
        # The payer's balance: the app writes it first, so its draft lives ~0.25 ms; the payee's
        # is written last and lives ~0.01 ms before the COMMIT, too short to be caught.
        "reads": [(BOB, ALICE, (0.5, 3.0))],
        "workers": 1, "pool": 10,
        "needs": "Bob's read while Alice's new balance is still a draft",
        "moments": [
            ("lock", "{who}'s transfer locks {rows}. Until its COMMIT, no other transfer can touch them."),
            ("read", "Alice's new balance is written, but only as a draft (dashed). Bob asks for her balance: "
                     "he does not wait for the lock, a plain read never queues. He gets {seen}, the last "
                     "committed balance, never the draft."),
            ("commit", "COMMIT: the draft becomes Alice's balance, {bal:Alice}. Whoever reads from now on "
                       "sees it. Bob asked a moment too early."),
            ("end", "Bob's phone shows {seen}, Alice's says done. Both are right: Bob's answer was true at "
                    "the instant he asked."),
        ],
    },
    {
        "id": "double-click", "n": 9,
        "title": "Nina double-clicks: same transfer twice",
        "watch": "Nina's app sends the same transfer twice at the same instant, with the same Idempotency-Key "
                 "(step 5). Does Alice get 200 €?",
        "people": {ALICE: eur(1000), NINA: eur(500)},
        "transfers": [(NINA, ALICE, eur(100)), (NINA, ALICE, eur(100))],
        "one_key": True, "tags": ["Click 1", "Click 2"],
        "workers": 1, "pool": 10,
        "needs": "both clicks past the key check, then the UNIQUE key stopping the second",
        "moments": [
            ("checked", "Both clicks look the key up in transfers: not there yet, for either. The check alone "
                        "cannot stop a double click."),
            ("wait", "{holder} locks the rows first and writes the transfer. {who} waits for {row}'s row."),
            ("unique", "{holder} has committed. {who} gets the rows and INSERTs the transfer, but the key is "
                       "UNIQUE and already used: Postgres refuses, ROLLBACK, nothing written."),
            ("replay", "{who} looks the key up again and finds {holder}'s transfer: it answers 201 with the "
                       "same transfer. One transfer, two identical answers."),
            ("end", "Alice has {bal:Alice}, Nina {bal:Nina}: 100 € moved once. Both phones say done."),
        ],
    },
]

BY_ID = {s["id"]: s for s in SCENARIOS}


# ---------- did the collision really happen? (on the merged trace) ----------

def _spans(t, start, end):
    ev = t["events"]
    out, open_ = [], None
    for e in ev:
        if e[1] == start:
            open_ = e
        elif e[1] == end and open_ is not None:
            out.append((open_, e))
            open_ = None
    return out


def lock_waits(transfers):
    """[(waiter, account, holder)]: waiter asked for a row that holder had locked and not committed."""
    grants = []
    for t in transfers:
        for s, e in _spans(t, "sql", "sql_end"):
            # the row is free at the first COMMIT/ROLLBACK after it was granted (step 5: a transfer
            # stopped by the UNIQUE key rolls back, then goes on with a new transaction)
            commit_end = next((x[0] for x in t["events"] if x[1] in ("commit_end", "rollback_end") and x[0] >= e[0]), None)
            if s[2]["op"] == "lock" and commit_end is not None:
                grants.append((s[2]["acct"], s[0], e[0], commit_end, t["id"]))
    waits = []
    for acct in {g[0] for g in grants}:
        gs = sorted((g for g in grants if g[0] == acct), key=lambda g: g[2])
        for prev, g in zip(gs, gs[1:]):
            if prev[3] > g[1]:
                waits.append((g[4], acct, prev[4]))
    return waits


def conn_waits(transfers):
    """[(waiter, holder)]: waiter got its connection only when holder gave one back."""
    backs = [(e[0], t["pid"], t["id"]) for t in transfers for e in t["events"] if e[1] == "conn_back"]
    waits = []
    for t in transfers:
        for s, e in _spans(t, "conn_wait", "conn_got"):
            freed = [b for b in backs if b[1] == t["pid"] and s[0] <= b[0] <= e[0] and b[2] != t["id"]]
            if freed:
                waits.append((t["id"], max(freed)[2]))
    return waits


def happened(sc, transfers, people):
    """(True, why) when the recording shows what the case is about."""
    codes = [t["code"] for t in transfers]
    lw, cw = lock_waits(transfers), conn_waits(transfers)
    if sc["id"] in ("two-pay-alice", "crossed"):
        ok = any(acct == people[ALICE] for _, acct, _ in lw)
        return ok, f"{len(lw)} lock wait(s)"
    if sc["id"] == "two-servers":
        ports = {t["port"] for t in transfers}
        ok = len(ports) == 2 and any(acct == people[ALICE] for _, acct, _ in lw)
        return ok, f"{len(ports)} server(s), {len(lw)} lock wait(s)"
    if sc["id"] == "crash":
        kinds = [e[1] for e in transfers[0]["events"]]
        ok = codes == [None] and "crash" in kinds and "pg_gone" in kinds
        return ok, f"answers {codes}, {'killed' if 'crash' in kinds else 'not killed'}, " \
                   f"{'Postgres dropped it' if 'pg_gone' in kinds else 'no drop seen'}"
    if sc["id"] == "carol-overspends":
        on_carol = [w for w in lw if w[1] == people[CAROL]]
        ok = codes.count(201) == 3 and codes.count(422) == 2 and len(on_carol) >= 3
        return ok, f"{codes.count(201)} completed, {codes.count(422)} refused, {len(on_carol)} waited for Carol's row"
    if sc["id"] == "small-pool":
        return len(cw) >= 3 and not lw, f"{len(cw)} waited for a connection, {len(lw)} for a row"
    if sc["id"] == "double-click":
        # Both looked the key up before the first COMMIT, and the second was stopped by the UNIQUE
        # key (its INSERT, then a ROLLBACK), then answered like the first.
        kinds = lambda t: [e[1] for e in t["events"]]
        lookups = [next((e[0] for s, e in _spans(t, "sql", "sql_end") if s[2]["op"] == "lookup"), None) for t in transfers]
        commits = [e[0] for t in transfers for e in t["events"] if e[1] == "commit"]
        stopped = [t for t in transfers if "rollback" in kinds(t)]
        ids = {t.get("db_id") for t in transfers}
        ok = (codes == [201, 201] and len(ids) == 1 and len(stopped) == 1 and None not in lookups
              and commits and max(lookups) < min(commits))
        return ok, f"answers {codes}, {len(ids)} transfer id(s), {len(stopped)} stopped by the UNIQUE key"
    if sc["id"] == "read-during":
        # Bob's SELECT ends after Nina's transfer wrote Alice's new balance and before its COMMIT
        # is even sent: the draft exists, so the read surely ran without the COMMIT.
        tr = next(t for t in transfers if t.get("kind") != "read")
        rd = next(t for t in transfers if t.get("kind") == "read")
        sql = lambda t, op: [(s[0], e[0], s[2].get("acct")) for s, e in _spans(t, "sql", "sql_end") if s[2]["op"] == op]
        upd = [e for _, e, a in sql(tr, "update") if a == people[ALICE]]
        commit = next((e[0] for e in tr["events"] if e[1] == "commit"), None)
        read = sql(rd, "read")
        if not (upd and commit and read):
            return False, "missing events"
        ok = upd[0] < read[0][1] < commit and rd["code"] == 200
        return ok, f"read ended {read[0][1] - upd[0]:+.2f} ms after the draft, {commit - read[0][1]:+.2f} ms before COMMIT"
    return all(c == 201 for c in codes), f"answers {codes}"


# ---------- "Scale": two real recordings race on one timeline (race.html) ----------
# Guess first, then watch. One setting changes between the two lanes (the page highlights it).
# `lanes`: (label, trace file in traces/, recorded with record.py --out traces/race-….json). The page measures who won;
# "about the same" when the two finish within 10 % of each other. `why`, shown at the end, may use
# {rate0} {rate1} (transfers per second) and {time0} {time1} (seconds) of each lane.

RACES = [
    {
        "id": "workers-ordinary", "title": "Ordinary day: more workers?",
        "question": "An ordinary day. Does a server with 4 workers finish before a server with 1?",
        "lanes": [("1 worker", "race-ordinary-w1-p10.json"), ("4 workers", "race-ordinary-w4-p10.json")],
        "why": "Yes: {rate1} transfers per second against {rate0}. These transfers rarely share an "
               "account, so the work spreads well: 4 Python processes do more than 1.",
    },
    {
        "id": "pool-ordinary", "title": "Ordinary day: a bigger pool?",
        "question": "With 1 worker, the transfers pile up waiting for a connection. Give that worker 30 "
                    "connections instead of 10: does it finish first?",
        "lanes": [("pool of 10", "race-ordinary-w1-p10.json"), ("pool of 30", "race-ordinary-w1-p30.json")],
        "why": "No: {rate0} against {rate1} per second. The pile at the connections shrinks, the pile inside "
               "the worker grows: one Python process runs one thread at a time, so they just wait there "
               "instead. A pile shows where transfers wait, not always why.",
    },
    {
        "id": "workers-alice", "title": "Everyone pays Alice: more workers?",
        "question": "Everyone pays Alice. Does a server with 4 workers finish before a server with 1?",
        "lanes": [("1 worker", "race-alice-w1-p10.json"), ("4 workers", "race-alice-w4-p10.json")],
        "why": "No: {rate0} per second with 1 worker, {rate1} with 4. Every transfer needs Alice's row, and "
               "the row lets one transfer through at a time: more workers only make the line at the padlock "
               "longer.",
    },
    {
        "id": "max-connections", "title": "More connections than Postgres accepts?",
        "question": "2 servers × 4 workers × a pool of 30 = up to 240 connections, but Postgres accepts 100. "
                    "Against a pool of 10 (80 connections): what happens?",
        "lanes": [("pool of 10", "race-big-s2w4-p10.json"), ("pool of 30", "race-big-s2w4-p30.json")],
        "why": "The transfers all went through: {rate0} and {rate1} per second. Postgres refused every "
               "connection beyond its 100, and each pool kept working with the ones it had: the extra 140 "
               "never helped. But while Postgres is full, nothing else can connect: not a new server, not "
               "the checker, not you with psql. That is why servers × workers × pool must stay under 100.",
    },
]
