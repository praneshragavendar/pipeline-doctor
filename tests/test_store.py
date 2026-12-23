"""A11/A12: the local SQLite store - migrations, claims, leases, fencing, operation keys, cache, retention."""

import sqlite3
import threading

import pytest

from pipelinedoctor import store as st
from pipelinedoctor.store import Busy, StaleOwner, Store, StoreError, operation_key, run_identity


class Clock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


@pytest.fixture
def db(tmp_path):
    return str(tmp_path / "state.db")


IDENTITY = {"operation_id": "op-1"}


# --- schema and transactions ---------------------------------------------------------------------

def test_new_store_is_migrated_and_reopening_is_safe(db):
    Store(db).close()
    s = Store(db)
    assert s.schema_version() == st.SCHEMA_VERSION
    s.close()


def test_newer_schema_is_refused(db):
    Store(db).close()
    with sqlite3.connect(db) as conn:
        conn.execute("PRAGMA user_version = 99")
    with pytest.raises(StoreError, match="newer"):
        Store(db)


def test_corrupt_file_is_a_store_error(tmp_path):
    bad = tmp_path / "state.db"
    bad.write_bytes(b"this is not a database" * 100)
    with pytest.raises(StoreError):
        Store(str(bad))


def test_failed_transition_changes_nothing(db):
    s = Store(db)
    rec, _ = s.claim("r1", IDENTITY, "w1", ttl=60)
    with pytest.raises(StoreError, match="cannot go"):
        s.transition("r1", "w1", rec.fence, "completed")  # received -> completed is not allowed
    assert s.run("r1").state == "received" and s.run("r1").fence == rec.fence


# --- claims, leases, fencing -------------------------------------------------------------------

def test_claim_new_resume_and_busy(db):
    clock = Clock()
    s = Store(db, clock=clock)
    rec, how = s.claim("r1", IDENTITY, "w1", ttl=60)
    assert how == "new" and rec.state == "received" and rec.fence == 1
    with pytest.raises(Busy):
        s.claim("r1", IDENTITY, "w2", ttl=60)  # w1's lease is still valid
    clock.now += 61
    rec2, how2 = s.claim("r1", IDENTITY, "w2", ttl=60)
    assert how2 == "resumed" and rec2.owner == "w2" and rec2.fence == 2 and rec2.state == "received"


def test_stale_owner_cannot_write(db):
    clock = Clock()
    s = Store(db, clock=clock)
    old, _ = s.claim("r1", IDENTITY, "w1", ttl=60)
    clock.now += 61
    s.claim("r1", IDENTITY, "w2", ttl=60)
    with pytest.raises(StaleOwner):
        s.transition("r1", "w1", old.fence, "executing")
    assert s.run("r1").state == "received" and s.run("r1").owner == "w2"


def test_transitions_follow_the_state_machine(db):
    s = Store(db)
    rec, _ = s.claim("r1", IDENTITY, "w1", ttl=60)
    fence = rec.fence
    for state in ("executing", "investigating", "diagnosed", "action_pending", "executing", "verifying", "completed"):
        fence = s.transition("r1", "w1", fence, state, ttl=60)
    assert s.run("r1").state == "completed"
    with pytest.raises(StoreError):
        s.transition("r1", "w1", fence, "executing")  # completed is final


def test_simultaneous_workers_only_one_claims(db):
    Store(db).close()
    results = []

    def worker(name):
        s = Store(db)
        try:
            s.claim("r1", IDENTITY, name, ttl=60)
            results.append(("won", name))
        except Busy:
            results.append(("busy", name))
        finally:
            s.close()

    threads = [threading.Thread(target=worker, args=(f"w{i}",)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(1 for r in results if r[0] == "won") == 1 and len(results) == 8


# --- identities --------------------------------------------------------------------------------

def test_operation_key_ignores_attempts_and_depends_on_parameters():
    a = operation_key("logical-1", "build", "retry", {"command": "make", "sequence": 1})
    assert a == operation_key("logical-1", "build", "retry", {"sequence": 1, "command": "make"})  # canonical
    assert a != operation_key("logical-1", "build", "retry", {"command": "make", "sequence": 2})
    assert a != operation_key("logical-2", "build", "retry", {"command": "make", "sequence": 1})


def test_github_identity_run_attempt_changes_run_but_not_logical_key():
    env = {"GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": "o/r", "GITHUB_RUN_ID": "42", "GITHUB_JOB": "build",
           "GITHUB_RUN_ATTEMPT": "1"}
    first = run_identity(None, "build", env, command="make")
    second = run_identity(None, "build", dict(env, GITHUB_RUN_ATTEMPT="2"), command="make")
    assert first.run_key != second.run_key and first.logical_key == second.logical_key
    assert first.identity["provider"] == "github" and first.stable


def test_github_identity_needs_a_step_and_tells_commands_apart():
    env = {"GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": "o/r", "GITHUB_RUN_ID": "42", "GITHUB_JOB": "build"}
    assert not run_identity(None, None, env, command="make build").stable  # no --step: never a duplicate
    build = run_identity(None, "ci", env, command="make build")
    test = run_identity(None, "ci", env, command="make test")
    assert build.run_key != test.run_key


def test_operation_id_and_fallback_identity():
    given = run_identity("deploy-123", "build", {})
    assert given.stable and given.run_key == run_identity("deploy-123", "build", {}).run_key
    local = run_identity(None, None, {})
    assert not local.stable and local.run_key != run_identity(None, None, {}).run_key  # a fresh UUID each time


# --- operations (side-effect intents) ----------------------------------------------------------

def test_operation_intent_is_recorded_once(db):
    s = Store(db)
    rec, _ = s.claim("r1", IDENTITY, "w1", ttl=60)
    assert s.begin_operation("op", "r1", "retry", "digest", "w1", rec.fence) == "new"
    assert s.begin_operation("op", "r1", "retry", "digest", "w1", rec.fence) == "intent"  # duplicate: existing state
    s.set_operation("op", "dispatched", "w1", rec.fence)
    s.set_operation("op", "succeeded", "w1", rec.fence)
    with pytest.raises(StoreError):
        s.set_operation("op", "dispatched", "w1", rec.fence)  # no going back
    assert s.unfinished_operations("r1") == []


def test_unfinished_operations_are_found(db):
    s = Store(db)
    rec, _ = s.claim("r1", IDENTITY, "w1", ttl=60)
    s.begin_operation("op", "r1", "retry", "d", "w1", rec.fence)
    s.set_operation("op", "dispatched", "w1", rec.fence)
    assert s.unfinished_operations("r1") == [("op", "dispatched")]


# --- cache and retention -----------------------------------------------------------------------

def test_cache_round_trip(db):
    s = Store(db)
    assert s.cache_get("k") is None
    s.cache_put("k", {"status": "diagnosed"})
    assert s.cache_get("k") == {"status": "diagnosed"}


def test_cleanup_deletes_only_old_finished_logs_inside_the_runs_folder(db, tmp_path):
    clock = Clock()
    s = Store(db, clock=clock)
    runs = tmp_path / "runs"
    old_log, new_log, busy_log = (runs / name / "attempt-1.log" for name in ("old", "new", "busy"))
    outside = tmp_path / "keep-me.log"
    for path in (old_log, new_log, busy_log, outside):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("log", encoding="utf-8")

    def finished_run(key, log, finish):
        rec, _ = s.claim(key, {"operation_id": key}, "w", ttl=60)
        fence = s.transition(key, "w", rec.fence, "executing", ttl=60)
        s.add_attempt(key, "w", fence, 1, str(log))
        s.finish_attempt(key, "w", fence, 1, 0, "succeeded")
        if finish:
            s.transition(key, "w", fence, "completed")

    finished_run("old", old_log, True)
    finished_run("escape", outside, True)
    finished_run("busy", busy_log, False)
    clock.now += 20 * 86400
    finished_run("new", new_log, True)
    deleted = s.cleanup(days=14, runs_root=str(runs))
    assert deleted == 1 and not old_log.exists()
    assert new_log.exists() and busy_log.exists() and outside.exists()
    assert s.run("old") is None and s.run("busy") is not None  # metadata of old finished runs goes too


def test_an_older_store_is_upgraded_in_place(db):
    s = Store(db)
    rec, _ = s.claim("r1", IDENTITY, "w1", ttl=60)
    s.conn.execute("DROP TABLE feedback")
    s.conn.execute("PRAGMA user_version = 1")  # as a PR5 database looked
    s.close()
    upgraded = Store(db)
    assert upgraded.schema_version() == st.SCHEMA_VERSION and upgraded.run("r1").state == "received"
    assert upgraded.conn.execute("SELECT count(*) FROM feedback").fetchone()[0] == 0
