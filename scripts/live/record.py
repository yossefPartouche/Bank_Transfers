"""Record real traffic through our real API + Postgres into one trace file, for the replay.

Run:   python -m scripts.live.record --version today --workload everyday --transfers 2000
       python -m scripts.live.record --scenario all     (the small cases of scenarios.py)
       python -m scripts.live.check trace.json        (is the trace complete and correct?)

What happens
    1. app/ of that version (any commit, via versions.py's git archive cache) and its schema; 1,000 accounts
       seeded by versions.py (A, B rich; C = 10.00).
    2. servers × workers uvicorn processes, each wrapped by probe.py (records every step of
       every transfer, see its docstring). Nothing in app/ changes.
    3. `clients` threads send exactly `transfers` POST /transfers, each tagged `x-trace: <n>`,
       and record when they sent it and when the answer came back (same clock as the probe).
    A short warm-up runs first (untraced, between two ordinary accounts), so the first recorded
    transfers meet a server already running, as in real life.
    4. Servers stopped, worker files merged, and the database checked: money total, checker
       invariants, completed transfers in the DB vs 201 answers.

A scenario (scenarios.py) instead: only its people in the database, one client per transfer, all
sent at the same instant, re-recorded until what the case is about really happened.

The code versions, materialize(), the workloads and the seed live in versions.py.
"""
import argparse
import contextlib
import io
import json
import os
import platform
import random
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections import Counter
from pathlib import Path

import httpx
import psycopg

from scripts.live.versions import (ACCOUNTS, BY_ID, DATABASE_URL, DEFAULT_BALANCE, ROOT, SEED, VERSIONS,
                                  WORKLOADS, materialize, resolve_versions)
from scripts.live import check, scenarios

HERE = Path(__file__).resolve().parent          # scripts/live: probe.py lives here
FIRST_API_PORT = 8300                           # the API servers of a recording
PG_CONTAINER = os.environ.get("PG_CONTAINER", "wallet-db")   # its log tells the refused connections
clock = time.perf_counter_ns                    # the probe's clock (system-wide on macOS)


# ---------- database ----------

def reset_db(vdir, balances=None):
    """That version's schema, then accounts funded by the bank, in order (owner -> cents; default:
    versions.py's 1,000 accounts). Returns their ids in that order, and the bank's."""
    from scripts.seed import seed
    with psycopg.connect(DATABASE_URL, application_name="live-reset") as conn:
        conn.execute((vdir / "db" / "schema.sql").read_text())
    balances = balances or {f"bot-{i}": SEED.get(f"bot-{i}", DEFAULT_BALANCE) for i in range(ACCOUNTS)}
    with contextlib.redirect_stdout(io.StringIO()):
        ids = seed(balances)
    return [ids[owner] for owner in balances], ids["bank"]


def counts():
    with psycopg.connect(DATABASE_URL, application_name="live-check") as conn:
        return dict(conn.execute(
            "SELECT status, count(*) FROM transfers WHERE sender_id <> (SELECT id FROM accounts WHERE is_system) "
            "GROUP BY status").fetchall())


def db_facts(ids, base):
    """What the database says after the run: the ground truth the trace is checked against.
    `ids`: the accounts whose final balance is kept. `base`: transfers made by the warm-up."""
    from tests.checker import check
    with psycopg.connect(DATABASE_URL, application_name="live-check") as conn:
        one = lambda sql, p=(): conn.execute(sql, p).fetchone()[0]
        facts = {
            "money_total": int(one("SELECT coalesce(sum(balance), 0) FROM accounts")),
            "completed": one("SELECT count(*) FROM transfers WHERE status = 'completed' AND sender_id <> "
                             "(SELECT id FROM accounts WHERE is_system)") - base.get("completed", 0),
            "refused": one("SELECT count(*) FROM transfers WHERE status = 'refused'") - base.get("refused", 0),
            "warmup": base,
            "balances": {str(i): b for i, b in conn.execute(
                "SELECT id, balance FROM accounts WHERE id = ANY(%s)", (ids,)).fetchall()},
            "max_connections": int(one("SHOW max_connections")),
        }
    facts["invariants_broken"] = [name for name, _ in check()]
    return facts


def pg_refused(since):
    """New connections Postgres refused since then ("too many clients", over max_connections).
    Read from the Docker container's log; None when that log cannot be read."""
    try:
        out = subprocess.run(["docker", "logs", "--since", since, PG_CONTAINER], capture_output=True,
                             text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode != 0:
        return None
    return (out.stdout + out.stderr).count("too many clients")


# ---------- API servers ----------

def start_servers(v, setup, trace_dir):
    vdir = materialize(v)
    procs = []
    for i in range(setup["servers"]):
        port = FIRST_API_PORT + i
        env = {**os.environ, "LIVE_PORT": str(port), "DB_POOL_MAX": str(setup["pool"]),
               "TRACE_DIR": str(trace_dir), "RECORDER_PID": str(os.getpid()),
               "PYTHONPATH": os.pathsep.join([str(HERE), str(vdir)])}
        if setup.get("crash"):
            env["CRASH_AFTER"] = setup["crash"]           # probe.py kills the worker there
        procs.append((port, subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "probe:api_factory", "--factory", "--port", str(port),
             "--workers", str(setup["workers"]), "--log-level", "warning"],
            cwd=vdir, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)))
    for port, proc in procs:
        with httpx.Client(base_url=f"http://localhost:{port}", timeout=2) as c:
            for _ in range(150):
                if proc.poll() is not None:
                    raise RuntimeError(f"server :{port} exited (code {v['label']}). Is Postgres up?")
                try:
                    if c.get("/health").status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                time.sleep(0.2)
            else:
                raise RuntimeError(f"server :{port} did not answer /health")
    # Every worker must be up (one file each) before traffic starts, or the first requests
    # would all land on the worker that happened to start first.
    want = setup["servers"] * setup["workers"]
    for _ in range(100):
        if len(list(trace_dir.glob("*.jsonl"))) >= want:
            break
        time.sleep(0.1)
    return procs


def stop_servers(procs):
    for _, proc in procs:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGTERM)
    for _, proc in procs:
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()


def warm_up(ports, x, y, setup):
    """A few untraced transfers first, so the recording shows a server already running, not one
    still waking up (first imports, first SQL). Between two accounts nobody watches.
    A new TCP connection per request, so the OS spreads them over every worker."""
    n = setup["workers"] * 6

    def one(port, k):
        for i in range(n):
            body = {"sender_id": x, "receiver_id": y, "amount": 1} if (i + k) % 2 else \
                   {"sender_id": y, "receiver_id": x, "amount": 1}
            httpx.post(f"http://localhost:{port}/transfers", json=body, timeout=30,
                       headers={"Idempotency-Key": str(uuid.uuid4())})      # step 5: required

    threads = [threading.Thread(target=one, args=(p, k)) for p in ports for k in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()


# ---------- load: each client sends, waits for the answer, sends again ----------

def send_one(api, n, client, port, sender, receiver, amount, key=None):
    """POST one traced transfer; the client-side record of it (when sent, when answered, code).
    `key`: its Idempotency-Key (step 5), a new one unless given (a double click resends the same)."""
    key = key or str(uuid.uuid4())
    rec = {"id": n, "client": client, "port": port, "sender": sender, "receiver": receiver, "amount": amount,
           "key": key}
    t_send = clock()
    try:
        r = api.post("/transfers", headers={"x-trace": str(n), "Idempotency-Key": key},
                     json={"sender_id": sender, "receiver_id": receiver, "amount": amount})
        rec["code"] = r.status_code
        if r.status_code == 201:
            rec["db_id"] = r.json().get("id")
    except httpx.HTTPError as e:
        rec["code"], rec["error"] = None, type(e).__name__
    rec["client_events"] = [(t_send, "send"), (clock(), "answer")]
    return rec


def run_load(ports, ids, workload, clients, total, keepalive=True, amount=None):
    pick = WORKLOADS[workload][2]
    counter = iter(range(total))                # next() on a shared iterator: each number once
    lock = threading.Lock()
    sent = {}                                   # trace -> client-side record

    def client(i):
        rng = random.Random(i * 7919)
        port = ports[i % len(ports)]            # our "load balancer": client i always to the same server
        api = httpx.Client(base_url=f"http://localhost:{port}", timeout=30)
        try:
            while True:
                with lock:
                    n = next(counter, None)
                if n is None:
                    return
                sender, receiver, cents = pick(rng, i, ids)
                rec = sent[n] = send_one(api, n, i, port, sender, receiver, amount or cents)
                if not keepalive or rec["code"] is None or rec["code"] >= 500:
                    # After a 500 the server may drop this keep-alive connection: start fresh.
                    api.close()
                    api = httpx.Client(base_url=f"http://localhost:{port}", timeout=30)
        finally:
            api.close()

    threads = [threading.Thread(target=client, args=(i,), daemon=True) for i in range(clients)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return sent


def send_read(api, n, client, port, account, reader):
    """GET one traced balance: the client-side record (when sent, when answered, the balance seen)."""
    rec = {"id": n, "client": client, "port": port, "kind": "read", "reader": reader, "account": account}
    t_send = clock()
    try:
        r = api.get(f"/accounts/{account}", headers={"x-trace": str(n)})
        rec["code"] = r.status_code
        if r.status_code == 200:
            rec["seen"] = r.json()["balance"]
    except httpx.HTTPError as e:
        rec["code"], rec["error"] = None, type(e).__name__
    rec["client_events"] = [(t_send, "send"), (clock(), "answer")]
    return rec


def run_at_once(ports, transfers, reads=(), one_key=False):
    """One client per transfer, each already connected, all sent at the same instant.
    A transfer is (sender, receiver, amount) or (sender, receiver, amount, server index).
    A read is (account, delay in ms, reader's name): sent that long after the starting line.
    `one_key`: every transfer carries the same Idempotency-Key (a double click)."""
    key = str(uuid.uuid4()) if one_key else None
    start = threading.Barrier(len(transfers) + len(reads))
    sent = {}

    def client(i, sender, receiver, amount, server=0):
        port = ports[server]
        with httpx.Client(base_url=f"http://localhost:{port}", timeout=30) as api:
            api.get("/health")                  # connected (keep-alive) before the starting line
            start.wait()
            sent[i + 1] = send_one(api, i + 1, i, port, sender, receiver, amount, key)   # #1, #2…

    def reader(i, account, delay_ms, who):
        port = ports[0]
        with httpx.Client(base_url=f"http://localhost:{port}", timeout=30) as api:
            api.get("/health")
            start.wait()
            time.sleep(delay_ms / 1000)          # not a busy loop: it would hold the GIL and delay the transfers' own sends
            sent[i + 1] = send_read(api, i + 1, i, port, account, who)

    threads = [threading.Thread(target=client, args=(i, *t)) for i, t in enumerate(transfers)]
    threads += [threading.Thread(target=reader, args=(len(transfers) + j, *r)) for j, r in enumerate(reads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return sent


# ---------- power cut: when does Postgres drop the dead worker's transaction? ----------
# Seen from outside, without touching the rows: pg_stat_activity lists every API connection that is
# inside a transaction. The killed worker's one disappears when Postgres notices the connection died
# and throws its transaction away (rows unlocked). Each sample: (clock after the query, pids).

def watch_transactions(stop, seen):
    with psycopg.connect(DATABASE_URL, autocommit=True, application_name="live-watch") as conn:
        while not stop.is_set():
            rows = conn.execute("SELECT pid FROM pg_stat_activity WHERE application_name LIKE 'api-%%' "
                                "AND xact_start IS NOT NULL").fetchall()
            seen.append((clock(), {r[0] for r in rows}))


def wait_until_dropped(seen, timeout=3.0):
    """The first moment a transaction seen open is no longer there (None if it never goes)."""
    t_end = time.time() + timeout
    while time.time() < t_end:
        opened = set().union(*(p for _, p in seen)) if seen else set()
        for pid in opened:
            last = max(i for i, (_, p) in enumerate(seen) if pid in p)
            if last + 1 < len(seen):
                return seen[last + 1][0]
        time.sleep(0.005)
    return None


# ---------- merge ----------

def merge(sent, trace_dir):
    """One record per transfer: client events + worker events, times in ms since the first send."""
    t0 = min(rec["client_events"][0][0] for rec in sent.values())
    ms = lambda t: round((t - t0) / 1e6, 3)
    workers, by_trace = [], {}
    for path in sorted(trace_dir.glob("*.jsonl")):
        lines = path.read_text().splitlines()
        header = json.loads(lines[0])
        header["events"] = len(lines) - 1
        workers.append(header)
        for line in lines[1:]:
            t, trace, kind, data = json.loads(line)
            by_trace.setdefault(trace, {"pid": header["worker"], "ev": []})["ev"].append((t, kind, data))
    transfers = []
    for n in sorted(sent):
        rec = sent[n]
        w = by_trace.get(n, {"pid": None, "ev": []})
        events = [(t, k, None) for t, k in rec.pop("client_events")] + w["ev"]
        events.sort(key=lambda e: e[0])
        rec["pid"] = w["pid"]
        rec["events"] = [[ms(t), k, d] if d is not None else [ms(t), k] for t, k, d in events]
        transfers.append(rec)
    return workers, transfers


def record_once(v, setup, balances, load, watched):
    """Fresh database and servers, warm-up, `load(ports, ids)`, then everything merged and checked.
    `balances`: owner -> cents, in id order, the last two used only by the warm-up."""
    ids, bank = reset_db(materialize(v), balances)
    since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())     # Z: UTC, or Docker reads local time
    trace_dir = Path(tempfile.mkdtemp(prefix="live-"))
    procs = start_servers(v, setup, trace_dir)
    try:
        warm_up([p for p, _ in procs], ids[-1], ids[-2], setup)
        base = counts()
        t0, wall0 = clock(), time.time()
        sent = load([p for p, _ in procs], ids)
        t1 = clock()
        time.sleep(0.6)                          # let the probes write their last batch (every 0.2 s)
    finally:
        stop_servers(procs)
    workers, transfers = merge(sent, trace_dir)
    for f in trace_dir.glob("*.jsonl"):
        f.unlink()
    trace_dir.rmdir()
    return {
        "ids": ids, "bank": bank,
        "run": {"recorded_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(wall0)),
                "duration_ms": round((t1 - t0) / 1e6, 1)},
        "workers": workers, "transfers": transfers,
        "db": {**db_facts(watched(ids), base), "refused_connections": pg_refused(since)},
        "codes": dict(Counter(str(t["code"]) for t in transfers)),
    }


def code_state(v):
    """Which code ran: its commit, and for today's working tree, whether app/ or db/ had changes not
    committed yet (then the commit alone doesn't tell the whole code)."""
    if v["ref"] is not None:
        return {"commit": v["sha"], "branch": v["ref"], "changes": False}
    git = lambda *a: subprocess.run(["git", *a], cwd=ROOT, capture_output=True, text=True).stdout.strip()
    return {"commit": git("rev-parse", "--short", "HEAD"), "branch": git("branch", "--show-current"),
            "changes": bool(git("status", "--porcelain", "--", "app", "db"))}


def verify(out):
    """Run check.py on the saved trace and keep its verdict inside the trace: the page shows it."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        bad = check.main(str(out))
    tr = json.loads(out.read_text())
    db = tr["db"]
    ok = not bad and db["money_total"] == 0 and not db["invariants_broken"]
    report = buf.getvalue().split("\n\nWhere")[0].split("\n\nRow-lock")[0].strip()
    tr["meta"]["check"] = {"ok": ok, "report": report.split("\n", 1)[-1].strip()}
    out.write_text(json.dumps(tr, separators=(",", ":")))
    return ok


def save(meta, rec, out):
    trace = {"meta": {**meta, **rec["run"],
                      "machine": {"cpu": platform.processor() or platform.machine(), "cores": os.cpu_count(),
                                  "python": platform.python_version()},
                      "clock": "perf_counter, ms since the first send"},
             "workers": rec["workers"], "db": rec["db"], "codes": rec["codes"], "transfers": rec["transfers"]}
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(trace, separators=(",", ":")))
    return trace


def record_workload(v, a):
    setup = {"servers": max(1, min(a.servers, 4)), "workers": max(1, min(a.workers, 4)),
             "pool": max(1, min(a.pool, 30))}
    amount = round(a.amount * 100) if a.amount else None
    print(f"code {v['label']} ({v['sha']}) · {setup['servers']} server × {setup['workers']} worker × "
          f"pool {setup['pool']} · {WORKLOADS[a.workload][0]} · {a.transfers} transfers, {a.clients} clients"
          + (f" · {a.amount:g} € each" if amount else ""))
    balances = {f"bot-{i}": SEED.get(f"bot-{i}", DEFAULT_BALANCE) for i in range(ACCOUNTS)}
    rec = record_once(v, setup, balances, watched=lambda ids: ids[:3],
                      load=lambda ports, ids: run_load(ports, ids, a.workload, a.clients, a.transfers,
                                                       not a.no_keepalive, amount))
    ids = rec["ids"]
    meta = {"version": {k: v.get(k) for k in ("id", "label", "sha", "what")}, "code": code_state(v),
            "setup": setup, "workload": a.workload, "workload_label": WORKLOADS[a.workload][0],
            "clients": a.clients, "keepalive": not a.no_keepalive, "transfers": a.transfers,
            "accounts": {"A": ids[0], "B": ids[1], "C": ids[2], "bank": rec["bank"], "count": len(ids)},
            # who is who and how much they had at the start (cents); everyone else: start_default
            "people": {ids[0]: "Alice", ids[1]: "Bob", ids[2]: "Carol"},
            "start": {ids[k]: balances[f"bot-{k}"] for k in range(3)}, "start_default": DEFAULT_BALANCE}
    out = Path(a.out or HERE / "traces" / f"{a.version}-{a.workload}-{a.transfers}.json")
    trace = save(meta, rec, out)
    print(("✓ checked" if verify(out) else "✗ check failed: python -m scripts.live.check " + str(out)))
    rate = a.transfers / (trace["meta"]["duration_ms"] / 1000)
    print(f"{a.transfers} transfers in {trace['meta']['duration_ms'] / 1000:.2f} s ({rate:.0f}/s) · "
          f"answers {rec['codes']} · {sum(w['events'] for w in rec['workers'])} events · "
          f"{out} ({out.stat().st_size / 1e6:.1f} MB)")


def record_scenario(v, sc, tries):
    """Re-record until what the case is about really happened (at most `tries` times)."""
    setup = {"servers": sc.get("servers", 1), "workers": sc["workers"], "pool": sc["pool"]}
    if sc.get("crash"):
        setup["crash"] = sc["crash"]
    names = list(sc["people"])
    balances = {**sc["people"], "warm-up 1": 100_00, "warm-up 2": 100_00}
    print(f"case {sc['n']} · {sc['title']} · code {v['label']} ({v['sha']})")
    for attempt in range(1, tries + 1):
        def load(ports, ids):
            who = dict(zip(names, ids))
            calls = [(who[t[0]], who[t[1]], *t[2:]) for t in sc["transfers"]]
            reads = [(who[acct], random.uniform(*span), reader) for reader, acct, span in sc.get("reads", ())]
            if not sc.get("crash"):
                return run_at_once(ports, calls, reads, sc.get("one_key", False))
            seen, stop = [], threading.Event()
            watcher = threading.Thread(target=watch_transactions, args=(stop, seen))
            watcher.start()
            sent = run_at_once(ports, calls)
            gone = wait_until_dropped(seen)
            stop.set()
            watcher.join()
            if gone is not None:
                sent[1]["client_events"].append((gone, "pg_gone"))
            return sent
        rec = record_once(v, setup, balances, load, watched=lambda ids: ids[:len(names)])
        people = dict(zip(names, rec["ids"]))
        ok, why = scenarios.happened(sc, rec["transfers"], people)
        print(f"   try {attempt}: {why}{'' if ok else ', again'}")
        if ok or "needs" not in sc:
            break
    else:
        sys.exit(f"   not seen in {tries} tries: nothing saved")
    meta = {"version": {k: v.get(k) for k in ("id", "label", "sha", "what")}, "code": code_state(v),
            "setup": setup, "workload": sc["id"], "workload_label": sc["title"],
            "clients": len(sc["transfers"]) + len(sc.get("reads", ())), "keepalive": True,
            "transfers": len(sc["transfers"]), "reads": len(sc.get("reads", ())),
            "accounts": {"bank": rec["bank"], "count": len(names)},
            "people": {people[n]: n for n in names},
            "start": {people[n]: sc["people"][n] for n in names}, "start_default": None,
            "scenario": {"id": sc["id"], "n": sc["n"], "title": sc["title"], "watch": sc["watch"],
                         "needs": sc.get("needs"), "tries": attempt, "moments": sc["moments"],
                         "tags": sc.get("tags")}}
    out = HERE / "traces" / f"case{sc['n']}-{sc['id']}.json"
    save(meta, rec, out)
    ok = verify(out)
    print(f"   answers {rec['codes']} · {out.relative_to(HERE.parent.parent)} · "
          + ("✓ checked" if ok else f"✗ check failed: python -m scripts.live.check {out}"))
    if not ok:
        sys.exit(1)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", default="today", choices=[v["id"] for v in VERSIONS])
    ap.add_argument("--scenario", choices=["all"] + list(scenarios.BY_ID),
                    help="a small case of scenarios.py (ignores the load options below)")
    ap.add_argument("--tries", type=int, default=30, help="scenario: re-record until it happened, at most N times")
    ap.add_argument("--workload", default="everyday", choices=list(WORKLOADS))
    ap.add_argument("--transfers", type=int, default=2000)
    ap.add_argument("--clients", type=int, default=20)
    ap.add_argument("--servers", type=int, default=1)
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--pool", type=int, default=10)
    ap.add_argument("--amount", type=float, help="euros per transfer (default: the workload's, 0.01 €)")
    ap.add_argument("--no-keepalive", action="store_true", help="a new TCP connection per transfer")
    ap.add_argument("--out", help="default: scripts/live/traces/<version>-<workload>-<transfers>.json")
    a = ap.parse_args()

    resolve_versions()
    v = BY_ID[a.version]
    if not v["ok"]:
        sys.exit(f"version {v['label']} not found in git ({v['ref']})")
    if a.scenario:
        for sc in scenarios.SCENARIOS if a.scenario == "all" else [scenarios.BY_ID[a.scenario]]:
            record_scenario(v, sc, a.tries)
    else:
        record_workload(v, a)


if __name__ == "__main__":
    main()
