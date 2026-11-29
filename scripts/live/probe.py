"""Runs inside every API worker process: `uvicorn probe:api_factory --factory`.

Standalone on purpose (imports nothing from scripts/): it runs next to ANY version of app/,
including old commits that have no connection pool. app/ is never modified.

What it records, per transfer (the client sends `x-trace: <n>`, the number of the transfer):
    arrive            the HTTP request reached this worker (event loop)
    thread / thread_end   our sync route got a worker thread / gave it back
    conn_wait / conn_got / conn_back      pool: asked for a connection / got one / gave it back
    conn_timeout                          pool: no connection within the timeout (→ 503)
    connect / connect_end / conn_close    no pool: opened its own connection / closed it
    sql {op, acct} / sql_end              one SQL statement (op: lock, read, update, ledger, insert...)
    commit / commit_end, rollback / rollback_end   only when a transaction was really open
    respond {code} / done                 status sent / last byte handed to the network
Every event: (perf_counter_ns, trace, kind, data). perf_counter is system-wide on macOS, so the
recorder's own timestamps (send, answer) are on the same clock.

Events go to a buffer (one deque.append) and a thread writes them to TRACE_DIR/<port>-<pid>.jsonl
every 0.2 s. The cost of one event is measured at startup and written in the file's first line.

Power cut (a small case only): CRASH_AFTER=<op>:<n> kills this worker with SIGKILL right after the
n-th statement <op> of a traced transfer (e.g. update:1 = Nina debited, Alice not yet credited).
The buffer is written first, then `crash` is the last event this worker ever records. Nothing is
cleaned up: Postgres finds out on its own that the connection died.
"""
import contextvars
import json
import os
import signal
import threading
import time
from collections import deque

TRACE = contextvars.ContextVar("trace", default=None)   # copied into the worker thread by anyio
_buf = deque()                                           # append/popleft: thread-safe
_clock = time.perf_counter_ns
_out, _out_lock = None, threading.Lock()                 # the trace file, shared with crash()
_crash = os.environ.get("CRASH_AFTER")                   # "<op>:<n>", see the docstring
_crash_seen = {}                                         # trace -> statements <op> done so far


def emit(kind, data=None):
    t = TRACE.get()
    if t is not None:
        _buf.append((_clock(), t, kind, data))


def _write_buffer():
    with _out_lock:
        batch = [_buf.popleft() for _ in range(len(_buf))]   # never loses one appended meanwhile
        if batch and _out is not None:
            _out.write("".join(json.dumps(e) + "\n" for e in batch))
            _out.flush()


def _maybe_crash(op):
    if not _crash:
        return
    want, n = _crash.split(":")
    t = TRACE.get()
    if op == want:
        _crash_seen[t] = _crash_seen.get(t, 0) + 1
        if _crash_seen[t] == int(n):
            emit("crash", {"after": f"{op} #{n}"})
            _write_buffer()
            os.kill(os.getpid(), signal.SIGKILL)       # like a power cut: no cleanup, no COMMIT


def _classify(query, params):
    """A short name for a statement + the account it touches (from the params)."""
    q = " ".join(str(query).split()).upper()
    p = list(params or ())
    if "FOR UPDATE" in q:
        return {"op": "lock", "acct": p[0] if p else None}
    if q.startswith("SELECT") and "FROM ACCOUNTS" in q:
        return {"op": "read", "acct": p[0] if p else None}
    if q.startswith("UPDATE ACCOUNTS"):
        return {"op": "update", "acct": p[-1] if p else None}
    if q.startswith("INSERT INTO LEDGER_ENTRIES"):
        return {"op": "ledger", "acct": p[1] if len(p) > 1 else None}
    if q.startswith("INSERT INTO TRANSFERS"):
        return {"op": "insert", "status": "refused" if "'REFUSED'" in q else "completed"}
    if q.startswith("SELECT") and "FROM TRANSFERS" in q:
        return {"op": "lookup"}                       # step 5: the Idempotency-Key lookup
    return {"op": "sql", "text": q[:40]}


def install():
    """Wrap psycopg, the pool and the thread hop. Must run BEFORE app/ is imported."""
    import anyio.to_thread
    import psycopg

    # --- SQL statements, commit, rollback, close ---
    Conn = psycopg.Connection
    orig_execute, orig_commit, orig_rollback, orig_close = Conn.execute, Conn.commit, Conn.rollback, Conn.close
    IDLE = psycopg.pq.TransactionStatus.IDLE

    def execute(self, query, params=None, *a, **k):
        if TRACE.get() is None:
            return orig_execute(self, query, params, *a, **k)
        what = _classify(query, params)
        emit("sql", what)
        try:
            return orig_execute(self, query, params, *a, **k)
        finally:
            emit("sql_end")
            _maybe_crash(what["op"])

    def _ending(orig, name):
        def wrapped(self):
            # The app commits explicitly, then `with conn:` commits again: the second one sends
            # nothing to Postgres, so only record a commit/rollback when a transaction is open.
            if TRACE.get() is None or self.closed or self.pgconn.transaction_status == IDLE:
                return orig(self)
            emit(name)
            try:
                return orig(self)
            finally:
                emit(name + "_end")
        return wrapped

    def close(self):
        if TRACE.get() is not None and not self.closed:
            emit("conn_close", {"pg": self.info.backend_pid})
        return orig_close(self)

    Conn.execute, Conn.close = execute, close
    Conn.commit, Conn.rollback = _ending(orig_commit, "commit"), _ending(orig_rollback, "rollback")

    # --- no pool (old code): psycopg.connect() per request ---
    orig_connect = psycopg.connect

    def connect(*a, **k):
        if TRACE.get() is None:
            return orig_connect(*a, **k)
        emit("connect")
        conn = orig_connect(*a, **k)
        emit("connect_end", {"pg": conn.info.backend_pid})
        return conn

    psycopg.connect = connect

    # --- pool (step 4 and later) ---
    try:
        from psycopg_pool import ConnectionPool, PoolTimeout
    except ImportError:
        ConnectionPool = None
    if ConnectionPool is not None:
        orig_get, orig_put = ConnectionPool.getconn, ConnectionPool.putconn

        def getconn(self, timeout=None):
            if TRACE.get() is None:
                return orig_get(self, timeout)
            emit("conn_wait")
            try:
                conn = orig_get(self, timeout)
            except PoolTimeout:
                emit("conn_timeout")
                raise
            emit("conn_got", {"pg": conn.info.backend_pid})
            return conn

        def putconn(self, conn):
            emit("conn_back", {"pg": conn.info.backend_pid})
            return orig_put(self, conn)

        ConnectionPool.getconn, ConnectionPool.putconn = getconn, putconn

    # --- the hop from the event loop to a worker thread (FastAPI runs `def` routes there) ---
    orig_run_sync = anyio.to_thread.run_sync

    async def run_sync(func, *args, **kw):
        if TRACE.get() is None:
            return await orig_run_sync(func, *args, **kw)

        def in_thread(*a):
            emit("thread", {"th": threading.get_ident()})
            try:
                return func(*a)
            finally:
                emit("thread_end")
        return await orig_run_sync(in_thread, *args, **kw)

    anyio.to_thread.run_sync = run_sync


class TraceApp:
    """ASGI wrapper: reads x-trace, records arrival and response. Requests reach the app unchanged."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        trace = next((v for k, v in scope["headers"] if k == b"x-trace"), None)
        if trace is None:                                   # /health and other calls: not traced
            return await self.app(scope, receive, send)
        token = TRACE.set(int(trace))
        emit("arrive")

        async def traced_send(msg):
            if msg["type"] == "http.response.start":
                emit("respond", {"code": msg["status"]})
            if msg["type"] == "http.response.body" and not msg.get("more_body"):
                emit("done")          # before the last byte leaves: the client may read it at once
            await send(msg)
        try:
            await self.app(scope, receive, traced_send)
        finally:
            TRACE.reset(token)


def _event_cost_ns():
    """What one recorded event costs this worker (the probe's overhead), measured, not guessed."""
    token = TRACE.set(-1)
    n = 20000
    t0 = time.perf_counter_ns()
    for _ in range(n):
        emit("x")
    cost = (time.perf_counter_ns() - t0) / n
    TRACE.reset(token)
    _buf.clear()
    return round(cost, 1)


def _writer(path, header):
    global _out
    recorder = int(os.environ.get("RECORDER_PID", "0"))
    with open(path, "w") as f:
        f.write(json.dumps(header) + "\n")
        f.flush()
        _out = f
        while True:
            time.sleep(0.2)
            _write_buffer()
            if recorder:
                try:
                    os.kill(recorder, 0)
                except ProcessLookupError:
                    # The recorder died without cleanup: take this server down (same process group).
                    os.killpg(os.getpgid(0), signal.SIGTERM)


def api_factory():
    port = os.environ.get("LIVE_PORT", "0")
    os.environ["PGAPPNAME"] = f"api-{port}-w{os.getpid()}"
    install()
    try:
        from app.db import pool          # step 4 and later: one pool per worker
    except ImportError:
        pool = None                      # older code: a new connection per request
    from app.main import app
    header = {"worker": os.getpid(), "port": int(port), "pooled": pool is not None,
              "pool_max": getattr(pool, "max_size", None), "event_ns": _event_cost_ns(),
              "clock_ns": time.perf_counter_ns()}
    path = os.path.join(os.environ["TRACE_DIR"], f"{port}-{os.getpid()}.jsonl")
    threading.Thread(target=_writer, args=(path, header), daemon=True).start()
    return TraceApp(app)
