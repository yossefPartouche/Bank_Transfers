"""The code versions a recording can run, and the default accounts and workloads of a big run.

A version is app/ and db/ as they were at a commit, extracted once with `git archive` into a temp
folder (your working tree and branches are never touched). "today" is the working tree itself.
"""
import io
import os
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()
DATABASE_URL = os.environ["DATABASE_URL"]
ROOT = Path(__file__).resolve().parents[2]                  # the repository
CACHE = Path(tempfile.gettempdir()) / "bank-transfers-live"


# ---------- the code versions: app/ as it was when each step got fixed ----------

VERSIONS = [
    {"id": "naive", "label": "Naive", "ref": "d1ce01d",
     "what": "Before step 1. Every SQL statement commits on its own, nothing is locked."},
    {"id": "step1", "label": "Step 1", "ref": "103516f",
     "what": "One transaction per transfer. Balances still computed in Python, no lock."},
    {"id": "step2", "label": "Step 2", "ref": "a79d831",
     "what": "+ both rows locked with SELECT … FOR UPDATE, balance computed by Postgres. Sender locked first."},
    {"id": "step3", "label": "Step 3", "ref": "6cff308",
     "what": "+ rows locked in id order. Still a new connection per request."},
    {"id": "today", "label": "Today", "ref": None,
     "what": "Your working tree: + one connection pool per worker (step 4)."},
    {"id": "step5", "label": "Step 5 WIP", "ref": "origin/fix/step-05-retry",
     "what": "Yossi's branch: the Idempotency-Key is stored and looked up. Built on step 3: no pool yet."},
]
BY_ID = {v["id"]: v for v in VERSIONS}


def resolve_versions():
    for v in VERSIONS:
        if v["ref"] is None:
            v.update(ok=True, sha="working tree", dir=ROOT)
            continue
        r = subprocess.run(["git", "rev-parse", "--verify", "--quiet", v["ref"] + "^{commit}"],
                           cwd=ROOT, capture_output=True, text=True)
        v["ok"] = r.returncode == 0
        if v["ok"]:
            full = r.stdout.strip()
            v.update(full=full, sha=full[:7], dir=CACHE / full[:12])


def materialize(v):
    """app/ and db/ of that commit, extracted once into a temp folder. Returns the folder."""
    d = v["dir"]
    if v["ref"] is None or (d / "app" / "main.py").exists():
        return d
    tar = subprocess.run(["git", "archive", "--format=tar", v["full"], "app", "db"],
                         cwd=ROOT, capture_output=True, check=True).stdout
    tmp = d.with_name(d.name + ".tmp")
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    with tarfile.open(fileobj=io.BytesIO(tar)) as t:
        t.extractall(tmp, filter="data")
    shutil.rmtree(d, ignore_errors=True)
    tmp.rename(d)
    return d


# ---------- big runs: 1,000 accounts and who pays whom ----------
# pick(rng, client_index, ids) -> (sender, receiver, amount). A = ids[0], B = ids[1], C = ids[2].

ACCOUNTS = 1000
SEED = {"bot-0": 1_000_000, "bot-1": 1_000_000, "bot-2": 1_000}   # A and B rich, C has 10.00
DEFAULT_BALANCE = 10_000                                          # everyone else: 100.00


def _own_pair(rng, i, ids):
    k = 3 + 2 * (i % ((len(ids) - 3) // 2))
    x, y = ids[k], ids[k + 1]
    return (x, y, 1) if rng.random() < 0.5 else (y, x, 1)


WORKLOADS = {
    "everyday": ("Ordinary day", "Two random customers out of 1,000 per transfer: they rarely share an account.",
                 lambda rng, i, ids: (*rng.sample(ids, 2), 1)),
    "pairs": ("Own pairs", "Each client pays a friend back and forth on its own two accounts: no account is shared.",
              _own_pair),
    "hot": ("Everyone pays A", "A popular shop on Black Friday: every transfer credits account A.",
            lambda rng, i, ids: (rng.choice(ids[3:]), ids[0], 1)),
    "crossed": ("A ↔ B", "Half the clients send A → B, the other half B → A, at the same time.",
                lambda rng, i, ids: (ids[0], ids[1], 1) if i % 2 else (ids[1], ids[0], 1)),
    "drain": ("C overspends", "Account C holds 10.00 and pays 0.07 to everyone, as fast as it can.",
              lambda rng, i, ids: (ids[2], rng.choice(ids[3:]), 7)),
}
