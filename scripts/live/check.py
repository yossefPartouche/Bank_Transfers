"""Is a recorded trace complete and correct? Run: python -m scripts.live.check trace.json

Complete   every transfer has its client events (send, answer) and, if it got an answer, its worker
           events (arrive, thread, connection, SQL, commit, respond, done), each start with its end.
Clocks     client and workers share one clock: send < arrive < ... < done < answer, for every transfer.
Physics    what the trace shows must be possible: a row lock is never held by two transfers at once
           (held for sure from "granted" to "commit sent": Postgres releases it during the commit),
           a Postgres connection never serves two transfers at once, nor a thread.
Database   201 answers = completed transfers in the DB, 422 = refused, money total = 0, invariants,
           and each watched account ends with its start + what the 201s moved (what the page shows).
Then: where the time goes (per 201), the longest lock waits with who held the lock, probe overhead.
"""
import json
import sys
from collections import Counter, defaultdict

PAIRS = {"sql": "sql_end", "commit": "commit_end", "rollback": "rollback_end", "thread": "thread_end",
         "connect": "connect_end", "conn_wait": ("conn_got", "conn_timeout")}


def spans(events):
    """(start_event, end_event) pairs in order; unclosed starts get end None."""
    out, open_ = [], {}
    for e in events:
        k = e[1]
        if k in PAIRS:
            open_[k] = e
        else:
            for start, end in PAIRS.items():
                if k == end or (isinstance(end, tuple) and k in end):
                    s = open_.pop(start, None)
                    out.append((s, e))
    out += [(s, None) for s in open_.values()]
    return out


def overlaps(intervals):
    """intervals: [(start, end, who)] → pairs that overlap."""
    bad = []
    intervals.sort()
    for (s1, e1, w1), (s2, e2, w2) in zip(intervals, intervals[1:]):
        if s2 < e1 - 1e-3:                     # 1 µs: the recorded times are rounded to µs
            bad.append((w1, w2, round(e1 - s2, 3)))
    return bad


def main(path):
    tr = json.load(open(path))
    meta, ts = tr["meta"], tr["transfers"]
    A = meta["accounts"]
    name = ({int(k): v for k, v in meta["people"].items()} if "people" in meta
            else {A["A"]: "A", A["B"]: "B", A["C"]: "C"})
    acct = lambda i: name.get(i, f"account {i}")
    problems = []
    fail = lambda msg: problems.append(msg)

    print(f"{path}: code {meta['version']['label']} ({meta['version']['sha']}) · "
          f"{meta['setup']['servers']} server × {meta['setup']['workers']} worker × pool {meta['setup']['pool']} · "
          f"{meta['workload_label']} · {len(ts)} transfers in {meta['duration_ms'] / 1000:.2f} s · "
          f"answers {tr['codes']}")

    # ---------- complete + clocks ----------
    locks, conns, threads = defaultdict(list), defaultdict(list), defaultdict(list)
    grants = []                 # one per lock statement: {tid, acct, start, granted, commit, commit_end}
    timing = {}                 # tid -> raw pieces of a 201, the lock wait is split out below
    for t in ts:
        ev, kinds = t["events"], [e[1] for e in t["events"]]
        tag = f"#{t['id']}"
        mine = [k for k in kinds if k != "pg_gone"]          # pg_gone: seen from outside, any time
        if mine[:1] != ["send"] or mine[-1:] != ["answer"]:
            fail(f"{tag}: client events out of place (first {mine[:1]}, last {mine[-1:]})")
        if "crash" in kinds:                                 # a worker killed on purpose (power cut)
            if "pg_gone" not in kinds or kinds.index("pg_gone") < kinds.index("crash"):
                fail(f"{tag}: killed, but Postgres was never seen dropping its transaction")
            if t["code"] is not None or "commit" in kinds:
                fail(f"{tag}: killed, yet it got an answer {t['code']} or sent a COMMIT")
        if t["code"] is None:
            continue
        for must in ("arrive", "thread", "thread_end", "respond", "done"):
            if must not in kinds:
                fail(f"{tag}: no '{must}' event (code {t['code']})")
        if len(kinds) > 1 and kinds[1] != "arrive":
            fail(f"{tag}: '{kinds[1]}' before 'arrive': clocks disagree")
        if "done" in kinds and kinds.index("done") != len(kinds) - 2:
            fail(f"{tag}: 'done' is not right before 'answer': clocks disagree")
        resp = next((e for e in ev if e[1] == "respond"), None)
        if resp and resp[2]["code"] != t["code"]:
            fail(f"{tag}: worker sent {resp[2]['code']}, client got {t['code']}")
        sp = spans(ev)
        for s, e in sp:
            if s is None or e is None:
                fail(f"{tag}: unmatched {(s or e)[1]}")
        if len(problems) > 30:
            break

        t_of = {k: next((e[0] for e in ev if e[1] == k), None) for k in
                ("send", "arrive", "thread", "thread_end", "conn_back", "conn_close", "answer")}
        # Postgres releases row locks DURING the commit, then answers: the next transfer may get the
        # row before our Python sees "commit done". So the lock is surely held from "granted" to
        # "commit sent", and released somewhere before "commit done".
        tx_end = next((e for e in reversed(ev) if e[1] in ("commit_end", "rollback_end")), None)
        tx_start = next((e for e in reversed(ev) if e[1] in ("commit", "rollback")), None)
        fallback = t_of["conn_back"] or t_of["conn_close"] or t_of["thread_end"]
        commit, commit_end = (tx_start[0], tx_end[0]) if tx_start and tx_end else (fallback, fallback)
        lock_ms = sql_ms = commit_ms = conn_ms = 0.0
        for s, e in sp:
            if s is None or e is None:
                continue
            d = e[0] - s[0]
            if s[1] == "sql" and s[2]["op"] == "lock":
                lock_ms += d
                # free at the first COMMIT/ROLLBACK after the grant (step 5: a transfer stopped by
                # the UNIQUE key rolls back, then opens a new transaction to read the first answer)
                c0 = next((x[0] for x in ev if x[1] in ("commit", "rollback") and x[0] >= e[0]), commit)
                c1 = next((x[0] for x in ev if x[1] in ("commit_end", "rollback_end") and x[0] >= e[0]), commit_end)
                grants.append({"tid": t["id"], "acct": s[2]["acct"], "start": s[0], "granted": e[0],
                               "commit": c0, "commit_end": c1})
                locks[s[2]["acct"]].append((e[0], c0, t["id"]))
            elif s[1] == "sql":
                sql_ms += d
            elif s[1] in ("commit", "rollback"):
                commit_ms += d
            elif s[1] in ("conn_wait", "connect"):
                conn_ms += d
            elif s[1] == "thread":
                threads[(t["pid"], s[2]["th"])].append((s[0], e[0], t["id"]))
        got = next((e for e in ev if e[1] in ("conn_got", "connect_end")), None)
        back = t_of["conn_back"] or t_of["conn_close"]
        if got and back:
            conns[got[2]["pg"]].append((got[0], back, t["id"]))
        if t["code"] == 201 and t_of["thread"] and t_of["thread_end"]:
            timing[t["id"]] = {"t": t_of, "lock": lock_ms, "sql": sql_ms, "commit": commit_ms, "conn": conn_ms}

    # Causality: whoever was granted the same row just before us is who we waited for, if they
    # had not committed yet when we asked. The wait ends when their commit is done (or we got it).
    by_acct = defaultdict(list)
    for g in grants:
        by_acct[g["acct"]].append(g)
    waits, waited = [], defaultdict(float)      # tid -> ms spent blocked on row locks
    for a, gs in by_acct.items():
        gs.sort(key=lambda g: g["granted"])
        for prev, g in zip(gs, gs[1:]):
            if prev["commit_end"] > g["start"]:
                w = max(0.0, min(g["granted"], prev["commit_end"]) - g["start"])
                waits.append((w, g["tid"], a, prev["tid"]))
                waited[g["tid"]] += w

    breakdown = defaultdict(list)
    for tid, x in timing.items():
        t_of, lock_wait = x["t"], waited.get(tid, 0.0)
        in_thread = t_of["thread_end"] - t_of["thread"]
        breakdown["to the worker"].append(t_of["arrive"] - t_of["send"])
        breakdown["wait for a thread"].append(t_of["thread"] - t_of["arrive"])
        breakdown["get a connection"].append(x["conn"])
        breakdown["wait for a row lock"].append(lock_wait)
        breakdown["SQL (incl. lock SELECTs)"].append(x["sql"] + x["lock"] - lock_wait)
        breakdown["commit"].append(x["commit"])
        breakdown["Python in the thread"].append(in_thread - x["conn"] - x["lock"] - x["sql"] - x["commit"])
        breakdown["back to the client"].append(t_of["answer"] - t_of["thread_end"])
        breakdown["total"].append(t_of["answer"] - t_of["send"])

    # ---------- physics ----------
    for what, table in (("row lock", locks), ("Postgres connection", conns), ("thread", threads)):
        for key, iv in table.items():
            for w1, w2, d in overlaps(iv):
                fail(f"{what} {acct(key) if what == 'row lock' else key} held by #{w1} and #{w2} "
                     f"at once for {d} ms")

    # ---------- database ----------
    db, codes = tr["db"], Counter({int(k) if k != "None" else None: n for k, n in tr["codes"].items()})
    # Step 5: a double click gets two 201s for ONE transfer (same id): count transfers, not answers.
    done = {}                                    # transfer id in the DB -> the first 201 that names it
    for t in ts:
        if t["code"] == 201 and t.get("kind") != "read":
            done.setdefault(t.get("db_id", f"#{t['id']}"), t)
    if len(done) != db["completed"]:
        fail(f"{len(done)} transfers answered 201 but {db['completed']} completed transfers in the DB")
    if codes[422] != db["refused"]:
        fail(f"{codes[422]} answers 422 but {db['refused']} refused transfers in the DB")
    if "start" in meta:          # the balances the page computes, against the database's
        bal = {int(k): v for k, v in meta["start"].items()}
        for t in done.values():
            for a, d in ((t["sender"], -t["amount"]), (t["receiver"], t["amount"])):
                if a in bal:
                    bal[a] += d
        for k, v in db["balances"].items():
            if int(k) in bal and bal[int(k)] != v:
                fail(f"{acct(int(k))} ends with {v} in the DB, {bal[int(k)]} from start + 201 answers")
        # A read (GET /accounts) sees committed balances only: start + the 201s committed before its
        # SELECT. A COMMIT that overlaps the SELECT may or may not be seen: both values are fine.
        for t in ts:
            if t.get("kind") != "read" or t["code"] != 200 or t["account"] not in {int(k) for k in meta["start"]}:
                continue
            q = next(((s[0], e[0]) for s, e in spans(t["events"]) if s and e and s[1] == "sql" and s[2]["op"] == "read"), None)
            if q is None:
                fail(f"#{t['id']}: a read with no SELECT")
                continue
            before, during = meta["start"][str(t["account"])], []
            for x in done.values():
                if t["account"] not in (x["sender"], x["receiver"]):
                    continue
                d = x["amount"] if x["receiver"] == t["account"] else -x["amount"]
                c = [e[0] for e in x["events"] if e[1] in ("commit", "commit_end")]
                if len(c) == 2 and c[1] <= q[0]:
                    before += d
                elif len(c) == 2 and c[0] < q[1]:
                    during.append(d)
            ok = {before, before + sum(during)}
            if t["seen"] not in ok:
                fail(f"#{t['id']}: read {acct(t['account'])}'s balance as {t['seen']}, committed then: {sorted(ok)}")
    db_line = (f"DB: money total {db['money_total']} · completed {db['completed']} · refused {db['refused']} · "
               f"invariants {'all hold' if not db['invariants_broken'] else 'BROKEN: ' + '; '.join(db['invariants_broken'])}")

    # ---------- report ----------
    print()
    if problems:
        print(f"✗ {len(problems)} problem(s) in the trace:")
        for p in problems[:30]:
            print("   ", p)
    else:
        n_ev = sum(len(t["events"]) for t in ts)
        print(f"✓ complete: {len(ts)} transfers, {n_ev} events, every start has its end")
        print("✓ clocks agree: send < arrive < … < done < answer for every transfer")
        print(f"✓ physics: no row lock ({len(locks)} accounts locked), Postgres connection ({len(conns)}) "
              f"or thread ({len(threads)}) ever held by two transfers at once")
        print("✓ trace matches the DB: 201 = completed, 422 = refused"
              + (" (a double click: two 201s, one transfer)" if len(done) < codes[201] else ""))
        if any(t.get("kind") == "read" for t in ts):
            print("✓ every read saw a committed balance, never a transfer's draft")
    print(("✓ " if db["money_total"] == 0 and not db["invariants_broken"] else "✗ ") + db_line)

    if breakdown["total"]:
        print(f"\nWhere the time of a 201 goes (median / p95 ms, over {len(breakdown['total'])} transfers):")
        for k, vals in breakdown.items():
            vals.sort()
            med, p95 = vals[len(vals) // 2], vals[min(len(vals) - 1, int(0.95 * len(vals)))]
            print(f"   {k:<22} {med:7.2f}  {p95:7.2f}")

    waits.sort(reverse=True)
    if waits:
        print(f"\nRow-lock waits: {len(waits)} ({len(set(w[1] for w in waits))} transfers). Longest, and who held the row:")
        for w, tid, a, holder in waits[:5]:
            print(f"   #{tid} waited {w:.2f} ms for {acct(a)}'s row, held by transfer #{holder}")
    else:
        print("\nNo transfer waited for a row lock held by another one.")

    ev_total = sum(w["events"] for w in tr["workers"])
    cost_ms = sum(w["events"] * w["event_ns"] for w in tr["workers"]) / 1e6
    busy_ms = sum(sum(e - s for s, e, _ in iv) for iv in threads.values())
    print(f"\nProbe overhead: {ev_total} events × ~{sum(w['event_ns'] for w in tr['workers']) / len(tr['workers']):.0f} ns "
          f"= {cost_ms:.1f} ms, {100 * cost_ms / busy_ms if busy_ms else 0:.2f} % of the time threads spent on transfers")
    for w in tr["workers"]:
        print(f"   worker {w['port']}-{w['worker']}: {w['events']} events, pool {w['pool_max'] if w['pooled'] else 'none'}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "trace.json"))
