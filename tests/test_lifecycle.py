"""A12: durable run lifecycle for `pipelinedoctor run` - duplicates, crashes, stale owners, store failures."""

import json
import sys

import pytest

from pipelinedoctor import llm, store as st
from pipelinedoctor.cli import main
from pipelinedoctor.runner import EXIT_BLOCKED
from pipelinedoctor.store import Store, run_identity

from test_agent import UNKNOWN, scripted

COUNTING = """
import pathlib, sys
count = pathlib.Path(sys.argv[1])
count.write_text(str(int(count.read_text() or 0) + 1) if count.exists() else "1")
print("BUILD SUCCESS" if sys.argv[2] == "0" else "error: Connection reset by peer")
sys.exit(int(sys.argv[2]))
"""

FLAKY = """
import pathlib, sys
count = pathlib.Path(sys.argv[1])
n = int(count.read_text()) + 1 if count.exists() else 1
count.write_text(str(n))
print("error: Connection reset by peer" if n == 1 else "BUILD SUCCESS")
sys.exit(1 if n == 1 else 0)
"""


@pytest.fixture
def env(tmp_path):
    script = tmp_path / "build.py"
    script.write_text(COUNTING, encoding="utf-8")
    flaky = tmp_path / "flaky.py"
    flaky.write_text(FLAKY, encoding="utf-8")
    return {"tmp": tmp_path, "db": str(tmp_path / "state.db"), "count": tmp_path / "count",
            "script": str(script), "flaky": str(flaky)}


def run(env, capsys, *extra, code="0", script=None):
    argv = ["run", "--format", "json", "--no-llm", "--backoff", "0", "--state-db", env["db"],
            "--log-dir", str(env["tmp"] / "logs" / str(len(list((env["tmp"]).glob("logs/*"))))), *extra, "--",
            sys.executable, script or env["script"], str(env["count"])]
    if script is None:
        argv.append(code)
    exit_code = main(argv)
    captured = capsys.readouterr()
    out = json.loads(captured.out) if captured.out.strip() else None
    return exit_code, out, captured.err


def runs_of(env):
    return int(env["count"].read_text()) if env["count"].exists() else 0


def seed(env, op_id, state, owner="crashed-worker", lease_left=-1, op_state=None, exit_code=None):
    """Leave the store as a crashed (or still-running) worker would have."""
    ident = run_identity(op_id, None, {})
    s = Store(env["db"])
    rec, _ = s.claim(ident.run_key, ident.identity, owner, ttl=60)
    fence = rec.fence
    path = {"executing": ["executing"], "diagnosed": ["executing", "investigating", "diagnosed"],
            "action_pending": ["executing", "investigating", "diagnosed", "action_pending"]}.get(state, [])
    for step in path:
        fence = s.transition(ident.run_key, owner, fence, step, ttl=60,
                             exit_code=exit_code if step == "investigating" else None)
    if op_state:
        s.begin_operation("op-x", ident.run_key, "retry", "d", owner, fence)
        if op_state == "dispatched":
            s.set_operation("op-x", "dispatched", owner, fence)
    s.expire(ident.run_key, seconds_from_now=lease_left)
    s.close()
    return ident


# --- normal runs are recorded ------------------------------------------------------------------

def test_successful_run_is_completed(env, capsys):
    code, out, _ = run(env, capsys, "--operation-id", "op-1")
    record = Store(env["db"]).run(out["run_key"])
    assert code == 0 and out["state"] == "completed" and record.state == "completed" and record.exit_code == 0


def test_failed_run_ends_with_its_diagnosis_state(env, capsys):
    code, out, _ = run(env, capsys, "--operation-id", "op-2", code="1")
    assert code == 1 and out["state"] == "diagnosed"


def test_recovered_run_records_the_retry_operation(env, capsys):
    code, out, _ = run(env, capsys, "--operation-id", "op-3", "--allow-retry", script=env["flaky"])
    s = Store(env["db"])
    assert code == 0 and out["state"] == "completed" and len(out["attempts"]) == 2
    assert s.operations(out["run_key"]) == [("retry", "succeeded")]


def test_store_holds_no_log_text_or_secrets(env, capsys):
    run(env, capsys, "--operation-id", "op-4", "--allow-retry", script=env["flaky"])
    secret = "ghp_" + "c" * 36
    main(["run", "--no-llm", "--state-db", env["db"], "--log-dir", str(env["tmp"] / "s"), "--",
          sys.executable, "-c", f"print('token={secret}'); import sys; sys.exit(3)", secret])
    capsys.readouterr()
    raw = open(env["db"], "rb").read()
    assert secret.encode() not in raw and b"Connection reset by peer" not in raw


# --- duplicate events --------------------------------------------------------------------------

def test_duplicate_of_a_finished_run_does_not_run_again(env, capsys):
    first, _, _ = run(env, capsys, "--operation-id", "dup", code="5")
    second, out, err = run(env, capsys, "--operation-id", "dup", code="0")
    assert first == 5 and second == 5 and runs_of(env) == 1
    assert "already finished" in err and out["state"] == "diagnosed"


def test_duplicate_while_another_worker_runs_is_blocked(env, capsys):
    seed(env, "busy", "executing", owner="other", lease_left=600)
    code, _, err = run(env, capsys, "--operation-id", "busy")
    assert code == EXIT_BLOCKED and runs_of(env) == 0 and "another worker" in err


def test_without_operation_id_every_invocation_is_new(env, capsys):
    run(env, capsys)
    run(env, capsys)
    assert runs_of(env) == 2


# --- crash recovery ----------------------------------------------------------------------------

def test_crash_before_the_command_started_runs_normally(env, capsys):
    seed(env, "early", "received")
    code, out, _ = run(env, capsys, "--operation-id", "early")
    assert code == 0 and runs_of(env) == 1 and out["state"] == "completed"


def test_crash_while_command_was_running_stops_for_a_human(env, capsys):
    seed(env, "mid", "executing")
    code, _, err = run(env, capsys, "--operation-id", "mid")
    ident = run_identity("mid", None, {})
    assert code == EXIT_BLOCKED and runs_of(env) == 0 and "needs_reconciliation" in err
    assert Store(env["db"]).run(ident.run_key).state == "needs_reconciliation"


def test_crash_while_a_repeatable_command_was_running_runs_it_again(env, capsys):
    seed(env, "mid-ok", "executing")
    code, out, err = run(env, capsys, "--operation-id", "mid-ok", "--allow-retry")
    assert code == 0 and runs_of(env) == 1 and "declared repeatable" in err


def test_retry_intent_without_dispatch_is_not_replayed(env, capsys):
    seed(env, "intent", "action_pending", op_state="intent", exit_code=1)
    code, out, err = run(env, capsys, "--operation-id", "intent", "--allow-retry")
    assert code == 1 and runs_of(env) == 0 and out["state"] == "failed"
    assert "not replayed" in err


def test_retry_dispatched_with_unknown_result_stops(env, capsys):
    seed(env, "dispatched", "action_pending", op_state="dispatched", exit_code=1)
    code, _, err = run(env, capsys, "--operation-id", "dispatched")
    assert code == EXIT_BLOCKED and runs_of(env) == 0 and "needs_reconciliation" in err


def test_crash_after_diagnosis_returns_the_recorded_exit_code(env, capsys):
    seed(env, "after", "diagnosed", exit_code=4)
    code, _, _ = run(env, capsys, "--operation-id", "after")
    assert code == 4 and runs_of(env) == 0


# --- the store failing never changes the build's result ----------------------------------------

def test_unusable_store_without_operation_id_still_runs(env, capsys):
    env["db"] = str(env["tmp"])  # a directory, not a database file
    code, out, err = run(env, capsys, code="3")
    assert code == 3 and runs_of(env) == 1 and "state store" in err


def test_unusable_store_with_operation_id_refuses(env, capsys):
    env["db"] = str(env["tmp"])
    code, _, err = run(env, capsys, "--operation-id", "x")
    assert code == EXIT_BLOCKED and runs_of(env) == 0 and "state store" in err


def test_store_failure_before_a_retry_means_no_retry(env, capsys, monkeypatch):
    def broken(*a, **k):
        raise st.StoreError("disk full")

    monkeypatch.setattr(Store, "begin_operation", broken)
    code, out, err = run(env, capsys, "--operation-id", "nofs", "--allow-retry", script=env["flaky"])
    assert code == 1 and runs_of(env) == 1 and "could not record" in err


def test_stale_owner_mid_run_stops_retries(env, capsys, monkeypatch):
    original = Store.transition

    def lose_lease(self, run_key, owner, fence, to_state, *rest, **k):
        if to_state == "investigating":
            raise st.StaleOwner("another worker took over")
        return original(self, run_key, owner, fence, to_state, *rest, **k)

    monkeypatch.setattr(Store, "transition", lose_lease)
    code, _, err = run(env, capsys, "--operation-id", "stale", "--allow-retry", script=env["flaky"])
    assert code == 1 and runs_of(env) == 1 and "took over" in err


def test_no_state_flag_turns_the_store_off(env, capsys):
    code, out, _ = run(env, capsys, "--no-state", code="2")
    assert code == 2 and out["state"] is None


# --- retention ---------------------------------------------------------------------------------

def policy_dir(env, text):
    folder = env["tmp"] / "ctx"
    folder.mkdir(exist_ok=True)
    (folder / "policy.yaml").write_text(text, encoding="utf-8")
    return str(folder)


def test_raw_logs_are_deleted_when_the_policy_says_so(env, capsys):
    ctx = policy_dir(env, "version: 1\nretention:\n  retain_raw_logs: false\n")
    code, out, _ = run(env, capsys, "--context", ctx, code="1")
    assert code == 1 and out["logs_deleted"] is True
    assert all(not __import__("os").path.exists(a["log_file"]) for a in out["attempts"])


def test_old_logs_are_cleaned_up_at_the_next_run(env, capsys, monkeypatch):
    ctx = policy_dir(env, "version: 1\nretention:\n  attempt_log_days: 1\n")
    _, first, _ = run(env, capsys, "--context", ctx, code="1")
    real_time = st.time.time
    monkeypatch.setattr(st.time, "time", lambda: real_time() + 3 * 86400)
    run(env, capsys, "--context", ctx)
    assert not __import__("os").path.exists(first["attempts"][0]["log_file"])


# --- investigation cache -----------------------------------------------------------------------

def test_analyze_reuses_a_cached_diagnosis(env, capsys, monkeypatch):
    final = {"thought": "d", "action": "final", "args": {"category": "Deployment", "cause": "QX-417 failed.",
             "fix_hints": ["Look up QX-417"], "evidence": ["L4"], "certainty": "low"}}
    prompts = scripted(monkeypatch, [final, final])
    main(["analyze", UNKNOWN, "--state-db", env["db"], "--format", "json"])
    first = json.loads(capsys.readouterr().out)
    main(["analyze", UNKNOWN, "--state-db", env["db"], "--format", "json"])
    second = json.loads(capsys.readouterr().out)
    assert len(prompts) == 1 and second["cause"] == first["cause"]
    assert any("cached" in n for n in second["notes"])


def test_cache_key_changes_with_inputs(env, monkeypatch):
    from pipelinedoctor.agents import Doctor
    plain = Doctor().cache_key(UNKNOWN, use_llm=False)
    monkeypatch.setenv("PIPELINEDOCTOR_LLM", "ollama")
    assert Doctor().cache_key(UNKNOWN, use_llm=True) != plain


def test_failed_investigations_are_not_cached(env, capsys, monkeypatch):
    monkeypatch.setenv("PIPELINEDOCTOR_LLM", "ollama")
    calls = []

    def down(*a, **k):
        calls.append(1)
        raise llm.LLMProviderError("connection refused", transient=False)

    monkeypatch.setattr(llm, "chat", down)
    main(["analyze", UNKNOWN, "--state-db", env["db"]])
    main(["analyze", UNKNOWN, "--state-db", env["db"]])
    capsys.readouterr()
    assert len(calls) == 2


def test_locked_store_does_not_block_a_run_without_an_id(env, capsys, monkeypatch):
    def locked(*a, **k):
        raise st.StoreError("database is locked")

    monkeypatch.setattr(Store, "claim", locked)
    code, _, err = run(env, capsys, code="0")
    assert code == 0 and runs_of(env) == 1 and "not recorded" in err


def test_locked_store_blocks_a_run_with_an_id(env, capsys, monkeypatch):
    monkeypatch.setattr(Store, "claim", lambda *a, **k: (_ for _ in ()).throw(st.StoreError("database is locked")))
    code, _, err = run(env, capsys, "--operation-id", "locked")
    assert code == EXIT_BLOCKED and runs_of(env) == 0


def test_two_commands_in_one_github_job_both_run(env, capsys, monkeypatch):
    for name, value in {"GITHUB_ACTIONS": "true", "GITHUB_RUN_ID": "7", "GITHUB_JOB": "ci",
                        "GITHUB_REPOSITORY": "o/r", "GITHUB_RUN_ATTEMPT": "1"}.items():
        monkeypatch.setenv(name, value)
    run(env, capsys, code="0")  # no --step
    run(env, capsys, code="1")
    run(env, capsys, "--step", "build", code="0")
    run(env, capsys, "--step", "build", code="1")  # same step, different command
    assert runs_of(env) == 4


def test_same_step_and_command_in_one_github_job_is_a_duplicate(env, capsys, monkeypatch):
    for name, value in {"GITHUB_ACTIONS": "true", "GITHUB_RUN_ID": "8", "GITHUB_JOB": "ci",
                        "GITHUB_REPOSITORY": "o/r"}.items():
        monkeypatch.setenv(name, value)
    first, _, _ = run(env, capsys, "--step", "build", code="2")
    second, _, _ = run(env, capsys, "--step", "build", code="2")
    assert first == second == 2 and runs_of(env) == 1
