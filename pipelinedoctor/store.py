"""Local state store: a small SQLite file (standard library only) that makes `run` durable.

What it records (metadata only; never log text, never raw secrets):
- runs:        one row per run, with its identity, lifecycle state, lease owner and fencing token
- attempts:    each attempt's exit code, status and the path of its (local) log file
- operations:  side effects PipelineDoctor itself starts (today: retries), written as an intent
               BEFORE they start and updated with the result afterwards
- cache:       finished diagnoses, keyed by everything that could change the answer
- feedback:    engineers' verdicts on diagnoses (feedback.py), unverified until a second person checks

Lifecycle (A12):
    received -> executing -> completed
                          -> investigating -> diagnosed | unknown | error
                                              -> action_pending -> executing -> verifying -> completed
                                                                                          -> investigating ...
    plus failed (gave up after retrying), cancelled (Ctrl-C) and needs_reconciliation (a crash left
    a side effect in an unknown state; a human must check before anything else happens).

Concurrency: a worker claims a run with a lease (owner + expiry). Every write checks the owner and
a fencing token that increases on each claim, so a worker whose lease was taken over cannot write.
A lease expiring is NOT proof that a command did not run; the recovery rules in runner.py decide.
No exactly-once guarantee for arbitrary commands is claimed.
"""

import hashlib
import json
import os
import sqlite3
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

SCHEMA_VERSION = 2
BUSY_TIMEOUT_MS = 5000

TRANSITIONS: Dict[str, Tuple[str, ...]] = {
    "received": ("executing", "cancelled"),
    "executing": ("completed", "investigating", "verifying", "cancelled", "needs_reconciliation"),
    "investigating": ("diagnosed", "unknown", "error", "cancelled"),
    "diagnosed": ("action_pending", "failed"),
    "unknown": ("action_pending", "failed"),
    "error": ("action_pending", "failed"),
    "action_pending": ("executing", "failed", "cancelled", "needs_reconciliation"),
    "verifying": ("completed", "investigating"),
    "completed": (),
    "failed": (),
    "cancelled": (),
    "needs_reconciliation": (),
}
# States in which nothing more will happen on its own (a duplicate just reports the result).
FINISHED = ("completed", "failed", "cancelled", "diagnosed", "unknown", "error")
OPERATION_TRANSITIONS = {"intent": ("dispatched", "failed"), "dispatched": ("succeeded", "failed", "unknown")}

MIGRATIONS = [
    # 1: initial schema
    """
    CREATE TABLE runs (
        run_key TEXT PRIMARY KEY,
        identity TEXT NOT NULL,
        state TEXT NOT NULL,
        owner TEXT NOT NULL,
        lease_until REAL NOT NULL,
        fence INTEGER NOT NULL,
        exit_code INTEGER,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    );
    CREATE TABLE attempts (
        run_key TEXT NOT NULL REFERENCES runs(run_key) ON DELETE CASCADE,
        number INTEGER NOT NULL,
        log_path TEXT NOT NULL,
        exit_code INTEGER,
        status TEXT,
        started_at REAL NOT NULL,
        ended_at REAL,
        log_deleted INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (run_key, number)
    );
    CREATE TABLE operations (
        op_key TEXT PRIMARY KEY,
        run_key TEXT NOT NULL REFERENCES runs(run_key) ON DELETE CASCADE,
        action TEXT NOT NULL,
        params_digest TEXT NOT NULL,
        state TEXT NOT NULL,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    );
    CREATE TABLE cache (
        cache_key TEXT PRIMARY KEY,
        diagnosis TEXT NOT NULL,
        created_at REAL NOT NULL
    );
    """,
    # 2: engineer feedback (feedback.py)
    """
    CREATE TABLE feedback (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        subject TEXT NOT NULL,
        diagnosis TEXT NOT NULL,
        verdict TEXT NOT NULL,
        cause TEXT,
        fix TEXT,
        source TEXT NOT NULL,
        reporter TEXT NOT NULL,
        context_digest TEXT,
        harness INTEGER NOT NULL,
        status TEXT NOT NULL,
        verified_by TEXT,
        approved_by TEXT,
        incident_id TEXT,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    );
    CREATE INDEX feedback_subject ON feedback (subject);
    """,
]


class StoreError(Exception):
    """The store cannot be used or a write was refused."""


class Busy(StoreError):
    """Another worker holds a valid lease on this run."""


class StaleOwner(StoreError):
    """This worker's lease was taken over; it must stop acting on the run."""


@dataclass
class RunRecord:
    run_key: str
    state: str
    owner: str
    lease_until: float
    fence: int
    exit_code: Optional[int]


@dataclass
class RunIdentity:
    identity: Dict[str, str]
    run_key: str  # this run (includes the CI re-run attempt)
    logical_key: str  # the logical run/step (no attempt): scopes operation keys
    stable: bool  # False = a fresh local UUID, so duplicates can't be detected


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def run_identity(operation_id: Optional[str], step: Optional[str], env=os.environ,
                 command: str = "") -> RunIdentity:
    """Who this run is: a caller-given operation ID, the GitHub Actions run/job/step, or a new UUID.

    The GitHub identity is only used with an explicit --step, and it includes the command, so two
    different `pipelinedoctor run` calls in one job are never mistaken for duplicates.
    """
    if operation_id:
        ident = {"namespace": "cli", "operation_id": operation_id, "step": step or ""}
        stable = True
    elif step and env.get("GITHUB_ACTIONS") == "true" and env.get("GITHUB_RUN_ID"):
        ident = {"namespace": "ci", "provider": "github", "repo": env.get("GITHUB_REPOSITORY", ""),
                 "run": env.get("GITHUB_RUN_ID", ""), "job": env.get("GITHUB_JOB", ""), "step": step,
                 "command": hashlib.sha256(command.encode()).hexdigest()}
        stable = True
    else:
        ident = {"namespace": "local", "uuid": uuid.uuid4().hex, "step": step or ""}
        stable = False
    logical = _digest(ident)
    attempt = env.get("GITHUB_RUN_ATTEMPT", "") if ident.get("provider") == "github" else ""
    full = dict(ident, attempt=attempt) if attempt else ident
    return RunIdentity(full, _digest(full), logical, stable)


def operation_key(logical_key: str, step: Optional[str], action: str, params: Dict[str, Any]) -> str:
    """Identity of one side effect: logical run + step + action + canonical parameters (never the attempt)."""
    return _digest({"run": logical_key, "step": step or "", "action": action, "params": _digest(params)})


class Store:
    def __init__(self, path: str, clock: Optional[Callable[[], float]] = None):
        self.clock = clock or (lambda: time.time())
        try:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            self.conn = sqlite3.connect(path, timeout=BUSY_TIMEOUT_MS / 1000, isolation_level=None,
                                        check_same_thread=False)
            self.conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
            self.conn.execute("PRAGMA foreign_keys = ON")
            self._migrate()
        except sqlite3.Error as exc:
            raise StoreError(f"cannot open the state store {path}: {exc}") from exc

    def close(self) -> None:
        self.conn.close()

    def schema_version(self) -> int:
        return self.conn.execute("PRAGMA user_version").fetchone()[0]

    def _migrate(self) -> None:
        with self._tx():
            version = self.schema_version()
            if version > SCHEMA_VERSION:
                raise StoreError(f"the state store was made by a newer PipelineDoctor (schema {version})")
            for number in range(version, SCHEMA_VERSION):
                # executescript() would commit on its own, so run statements one by one inside this transaction.
                for statement in MIGRATIONS[number].split(";"):
                    if statement.strip():
                        self.conn.execute(statement)
                self.conn.execute(f"PRAGMA user_version = {number + 1}")

    def _tx(self):
        store = self

        class Tx:
            def __enter__(self):
                store.conn.execute("BEGIN IMMEDIATE")  # take the write lock now: claims can't interleave

            def __exit__(self, kind, exc, tb):
                store.conn.execute("ROLLBACK" if kind else "COMMIT")
                if isinstance(exc, sqlite3.Error):
                    raise StoreError(f"state store error: {exc}") from exc
                return False

        return Tx()

    # --- runs ---------------------------------------------------------------------------------

    def run(self, run_key: str) -> Optional[RunRecord]:
        row = self.conn.execute("SELECT run_key, state, owner, lease_until, fence, exit_code FROM runs "
                                "WHERE run_key = ?", (run_key,)).fetchone()
        return RunRecord(*row) if row else None

    def claim(self, run_key: str, identity: Dict[str, str], owner: str, ttl: float) -> Tuple[RunRecord, str]:
        """Take the run's lease. Returns (record, 'new' | 'resumed'). Raises Busy if someone else holds it."""
        now = self.clock()
        with self._tx():
            current = self.run(run_key)
            if current is None:
                self.conn.execute("INSERT INTO runs VALUES (?, ?, 'received', ?, ?, 1, NULL, ?, ?)",
                                  (run_key, json.dumps(identity, sort_keys=True), owner, now + ttl, now, now))
                return RunRecord(run_key, "received", owner, now + ttl, 1, None), "new"
            if current.owner != owner and current.lease_until > now:
                raise Busy(f"another worker ({current.owner}) holds this run until its lease expires")
            fence = current.fence + 1
            self.conn.execute("UPDATE runs SET owner = ?, lease_until = ?, fence = ?, updated_at = ? "
                              "WHERE run_key = ?", (owner, now + ttl, fence, now, run_key))
            return RunRecord(run_key, current.state, owner, now + ttl, fence, current.exit_code), "resumed"

    def _check_owner(self, run_key: str, owner: str, fence: int) -> RunRecord:
        current = self.run(run_key)
        if current is None or current.owner != owner or current.fence != fence:
            raise StaleOwner("another worker took over this run; this worker stops acting on it")
        return current

    def transition(self, run_key: str, owner: str, fence: int, to_state: str, ttl: Optional[float] = None,
                   exit_code: Optional[int] = None) -> int:
        """Compare-and-set the state. Returns the new fencing token."""
        now = self.clock()
        with self._tx():
            current = self._check_owner(run_key, owner, fence)
            if to_state not in TRANSITIONS[current.state]:
                raise StoreError(f"a run cannot go from {current.state} to {to_state}")
            lease = now + ttl if ttl is not None else current.lease_until
            updated = self.conn.execute(
                "UPDATE runs SET state = ?, lease_until = ?, fence = fence + 1, updated_at = ?, "
                "exit_code = COALESCE(?, exit_code) WHERE run_key = ? AND owner = ? AND fence = ?",
                (to_state, lease, now, exit_code, run_key, owner, fence)).rowcount
            if updated != 1:
                raise StaleOwner("another worker took over this run; this worker stops acting on it")
            return fence + 1

    def expire(self, run_key: str, seconds_from_now: float = 0) -> None:
        """Move the lease expiry (used by tests and by `run` when it finishes)."""
        with self._tx():
            self.conn.execute("UPDATE runs SET lease_until = ? WHERE run_key = ?",
                              (self.clock() + seconds_from_now, run_key))

    # --- attempts -----------------------------------------------------------------------------

    def add_attempt(self, run_key: str, owner: str, fence: int, number: int, log_path: str) -> None:
        with self._tx():
            self._check_owner(run_key, owner, fence)
            self.conn.execute("INSERT OR REPLACE INTO attempts (run_key, number, log_path, started_at) "
                              "VALUES (?, ?, ?, ?)", (run_key, number, log_path, self.clock()))

    def finish_attempt(self, run_key: str, owner: str, fence: int, number: int, exit_code: int, status: str) -> None:
        with self._tx():
            self._check_owner(run_key, owner, fence)
            self.conn.execute("UPDATE attempts SET exit_code = ?, status = ?, ended_at = ? "
                              "WHERE run_key = ? AND number = ?", (exit_code, status, self.clock(), run_key, number))

    # --- operations (side effects) ------------------------------------------------------------

    def begin_operation(self, op_key: str, run_key: str, action: str, params_digest: str, owner: str,
                        fence: int) -> str:
        """Record the intent to act. Returns 'new', or the state of an existing record with this key."""
        now = self.clock()
        with self._tx():
            self._check_owner(run_key, owner, fence)
            row = self.conn.execute("SELECT state FROM operations WHERE op_key = ?", (op_key,)).fetchone()
            if row:
                return row[0]
            self.conn.execute("INSERT INTO operations VALUES (?, ?, ?, ?, 'intent', ?, ?)",
                              (op_key, run_key, action, params_digest, now, now))
            return "new"

    def set_operation(self, op_key: str, state: str, owner: str, fence: int) -> None:
        with self._tx():
            row = self.conn.execute("SELECT run_key, state FROM operations WHERE op_key = ?", (op_key,)).fetchone()
            if row is None:
                raise StoreError(f"unknown operation {op_key}")
            self._check_owner(row[0], owner, fence)
            if state not in OPERATION_TRANSITIONS.get(row[1], ()):
                raise StoreError(f"an operation cannot go from {row[1]} to {state}")
            self.conn.execute("UPDATE operations SET state = ?, updated_at = ? WHERE op_key = ?",
                              (state, self.clock(), op_key))

    def unfinished_operations(self, run_key: str) -> List[Tuple[str, str]]:
        return [tuple(r) for r in self.conn.execute(
            "SELECT op_key, state FROM operations WHERE run_key = ? AND state IN ('intent', 'dispatched') "
            "ORDER BY created_at", (run_key,))]

    def operations(self, run_key: str) -> List[Tuple[str, str]]:
        return [tuple(r) for r in self.conn.execute(
            "SELECT action, state FROM operations WHERE run_key = ? ORDER BY created_at", (run_key,))]

    # --- diagnosis cache ----------------------------------------------------------------------

    def cache_get(self, key: str) -> Optional[dict]:
        row = self.conn.execute("SELECT diagnosis FROM cache WHERE cache_key = ?", (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def cache_put(self, key: str, diagnosis: dict) -> None:
        with self._tx():
            self.conn.execute("INSERT OR REPLACE INTO cache VALUES (?, ?, ?)",
                              (key, json.dumps(diagnosis), self.clock()))

    # --- retention ----------------------------------------------------------------------------

    def cleanup(self, days: int, runs_root: str) -> int:
        """Delete attempt logs (and the metadata) of finished runs older than `days`.

        Only files inside `runs_root` are ever deleted; runs that are not finished are kept.
        """
        cutoff = self.clock() - days * 86400
        root = Path(runs_root).resolve()
        deleted = 0
        with self._tx():
            rows = self.conn.execute(
                "SELECT a.run_key, a.number, a.log_path FROM attempts a JOIN runs r ON r.run_key = a.run_key "
                f"WHERE r.updated_at < ? AND r.state IN ({','.join('?' * len(FINISHED))}) AND a.log_deleted = 0",
                (cutoff, *FINISHED)).fetchall()
            for run_key, number, log_path in rows:
                path = Path(log_path).resolve()
                if path.is_relative_to(root) and path.is_file() and not Path(log_path).is_symlink():
                    path.unlink()
                    deleted += 1
                    try:
                        path.parent.rmdir()  # only removes the run folder if it is now empty
                    except OSError:
                        pass
                self.conn.execute("UPDATE attempts SET log_deleted = 1 WHERE run_key = ? AND number = ?",
                                  (run_key, number))
            self.conn.execute(
                f"DELETE FROM runs WHERE updated_at < ? AND state IN ({','.join('?' * len(FINISHED))})",
                (cutoff, *FINISHED))
            self.conn.execute("DELETE FROM cache WHERE created_at < ?", (cutoff,))
        return deleted
