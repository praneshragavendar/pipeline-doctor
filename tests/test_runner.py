"""Tests for `pipelinedoctor run`, using small Python scripts as fake builds."""

import json
import os
import sys
import time

import pytest

from pipelinedoctor.agents import Doctor
from pipelinedoctor.cli import EXIT_INPUT_ERROR, main
from pipelinedoctor.linter import lint_rules
from pipelinedoctor.runner import (
    EXIT_NOT_FOUND, EXIT_TIMEOUT, RetryPolicy, run_with_healing,
)


def script(tmp_path, body, name="build.py"):
    path = tmp_path / name
    path.write_text(body, encoding="utf-8")
    return [sys.executable, str(path)]


FLAKY = """
import pathlib, sys
marker = pathlib.Path(__file__).with_name("ran_once")
if not marker.exists():
    marker.write_text("x")
    print("Downloading dependencies...")
    print("error: Connection reset by peer")
    sys.exit(1)
print("BUILD SUCCESS")
"""

ALLOW = RetryPolicy(enabled=True, max_retries=2, backoff=3, jitter=False)


def run(tmp_path, cmd, **kwargs):
    kwargs.setdefault("use_llm", False)
    kwargs.setdefault("sleep", lambda s: None)
    return run_with_healing(cmd, Doctor(), tmp_path / "run", **kwargs)


def test_success_needs_one_attempt(tmp_path):
    result = run(tmp_path, script(tmp_path, "print('BUILD SUCCESS')"))
    assert result.succeeded and not result.healed and len(result.attempts) == 1


def test_transient_failure_is_not_retried_by_default(tmp_path):
    # A02: a retryable rule alone is not permission to run the command again.
    result = run(tmp_path, script(tmp_path, FLAKY))
    assert [a.outcome for a in result.attempts] == ["stopped"]
    assert "--allow-retry" in result.attempts[0].detail and result.exit_code == 1


def test_transient_failure_is_retried_when_allowed(tmp_path):
    waits = []
    result = run(tmp_path, script(tmp_path, FLAKY), policy=ALLOW, sleep=waits.append)
    assert result.healed and result.exit_code == 0
    assert [a.outcome for a in result.attempts] == ["retried", "succeeded"]
    assert result.attempts[0].rule_id == "TRANSIENT_NETWORK_ERROR"
    assert waits == [3]


def test_recovered_run_keeps_the_first_attempt_log(tmp_path):
    result = run(tmp_path, script(tmp_path, FLAKY), policy=ALLOW)
    first, second = (open(a.log_file, encoding="utf-8").read() for a in result.attempts)
    assert "Connection reset by peer" in first and "BUILD SUCCESS" in second
    assert result.attempts[0].diagnosis["rule_id"] == "TRANSIENT_NETWORK_ERROR"


def test_non_retryable_failure_is_not_retried_even_when_allowed(tmp_path):
    body = "import sys\nprint('Foo.java:3: error: cannot find symbol')\nsys.exit(1)\n"
    result = run(tmp_path, script(tmp_path, body), policy=ALLOW)
    assert len(result.attempts) == 1 and result.attempts[0].outcome == "stopped"
    assert result.diagnosis.rule_id == "JAVA_COMPILE_ERROR"
    assert "needs a human" in result.attempts[0].detail and result.exit_code == 1


def test_retries_stop_after_the_limit_with_backoff_doubling(tmp_path):
    body = "import sys\nprint('ETIMEDOUT while fetching')\nsys.exit(7)\n"
    waits = []
    policy = RetryPolicy(enabled=True, max_retries=2, backoff=1, jitter=False)
    result = run(tmp_path, script(tmp_path, body), policy=policy, sleep=waits.append)
    assert [a.outcome for a in result.attempts] == ["retried", "retried", "stopped"]
    assert waits == [1, 2] and result.exit_code == 7


def test_jitter_uses_injected_randomness(tmp_path):
    waits = []
    policy = RetryPolicy(enabled=True, max_retries=1, backoff=4, jitter=True)
    run(tmp_path, script(tmp_path, FLAKY), policy=policy, sleep=waits.append, rand=lambda: 0.0)
    assert waits == [2.0]  # 50% of 4s when the random draw is 0


def test_retry_budget_stops_retries(tmp_path):
    ticks = iter([0.0, 1000.0])
    policy = RetryPolicy(enabled=True, max_retries=5, backoff=1, max_elapsed=60, jitter=False)
    result = run(tmp_path, script(tmp_path, FLAKY), policy=policy, clock=lambda: next(ticks))
    assert len(result.attempts) == 1 and "budget" in result.attempts[0].detail


def test_diagnosis_crash_keeps_the_original_exit_code(tmp_path, monkeypatch):
    # A03: a bug in the diagnosis must not hide that the build failed.
    def boom(self, *a, **k):
        raise RuntimeError("diagnosis exploded")
    monkeypatch.setattr(Doctor, "diagnose", boom)
    result = run(tmp_path, script(tmp_path, "import sys\nsys.exit(5)\n"), policy=ALLOW)
    assert result.exit_code == 5
    assert "diagnosis exploded" in result.attempts[0].diagnostic_error


def test_hanging_command_is_stopped_at_the_timeout(tmp_path):
    body = "import time\nprint('starting', flush=True)\ntime.sleep(60)\n"
    started = time.monotonic()
    result = run(tmp_path, script(tmp_path, body), policy=ALLOW, timeout=1)
    assert time.monotonic() - started < 20
    assert result.exit_code == EXIT_TIMEOUT
    assert result.attempts[0].command_status == "timeout" and len(result.attempts) == 1


@pytest.mark.skipif(os.name == "nt", reason="POSIX process groups")
def test_timeout_also_stops_child_processes(tmp_path):
    pid_file = tmp_path / "child.pid"
    body = (
        "import subprocess, sys, time\n"
        f"child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open(r'{pid_file}', 'w').write(str(child.pid))\n"
        "time.sleep(60)\n"
    )
    run(tmp_path, script(tmp_path, body), timeout=1)
    child = int(pid_file.read_text())
    time.sleep(0.5)
    assert not _alive(child)


def _alive(pid):
    """True if the process still runs. A zombie (dead, not yet reaped by init) counts as dead."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    status = f"/proc/{pid}/status"
    if os.path.exists(status):
        with open(status) as f:
            return "\tZ" not in next(line for line in f if line.startswith("State"))
    return True


@pytest.mark.skipif(os.name == "nt", reason="POSIX signals")
def test_signal_exit_is_reported_and_not_retried(tmp_path):
    body = "import os, signal\nprint('Connection reset by peer', flush=True)\nos.kill(os.getpid(), signal.SIGTERM)\n"
    result = run(tmp_path, script(tmp_path, body), policy=ALLOW)
    assert result.exit_code == 128 + 15 and result.attempts[0].command_status == "signal"
    assert len(result.attempts) == 1


def test_missing_program_is_a_start_error(tmp_path):
    result = run(tmp_path, ["definitely-not-a-real-program-xyz"], policy=ALLOW)
    assert result.exit_code == EXIT_NOT_FOUND
    assert result.attempts[0].command_status == "start_error" and len(result.attempts) == 1


def test_cli_json_stdout_is_only_json(tmp_path, capsys):
    # A04: the whole of stdout must parse; build output and progress go to stderr.
    cmd = script(tmp_path, FLAKY)
    code = main(["run", "--allow-retry", "--backoff", "0", "--log-dir", str(tmp_path / "logs"),
                 "--no-llm", "--format", "json", "--"] + cmd)
    captured = capsys.readouterr()
    data = json.loads(captured.out)
    assert code == 0 and data["schema_version"] == 2 and data["healed"] is True
    assert "Connection reset by peer" in captured.err


def test_cli_run_passes_exit_code_and_writes_summary(tmp_path, monkeypatch, capsys):
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    cmd = script(tmp_path, FLAKY)
    code = main(["run", "--allow-retry", "--backoff", "0", "--log-dir", str(tmp_path / "logs"),
                 "--no-llm", "--github-summary", "--"] + cmd)
    assert code == 0
    assert "recovered automatically after 1 retry" in summary.read_text(encoding="utf-8")


def test_each_run_gets_its_own_log_directory(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    cmd = script(tmp_path, "print('ok')")
    for _ in range(2):
        assert main(["run", "--no-llm", "--format", "json", "--"] + cmd) == 0
    runs = sorted((tmp_path / ".pipelinedoctor" / "runs").iterdir())
    assert len(runs) == 2 and all((r / "attempt-1.log").is_file() for r in runs)


def test_shell_mode_needs_one_command_string(tmp_path, capsys):
    assert main(["run", "--shell", "--", "echo", "a"]) == EXIT_INPUT_ERROR
    assert "one quoted argument" in capsys.readouterr().err


def test_shell_mode_keeps_spaces_and_metacharacters(tmp_path, capsys):
    target = tmp_path / "out file.txt"
    line = f'{sys.executable} -c "print(1)" > "{target}" && echo done'
    code = main(["run", "--shell", "--no-llm", "--log-dir", str(tmp_path / "logs"), "--", line])
    assert code == 0 and target.read_text().strip() == "1"


def test_cli_run_without_command():
    assert main(["run"]) == EXIT_INPUT_ERROR


def test_linter_rejects_non_boolean_retryable(tmp_path):
    path = tmp_path / "r.yaml"
    path.write_text("rules:\n  - id: X_RULE\n    category: c\n    severity: low\n    retryable: maybe\n"
                    "    patterns: ['some long pattern']\n    cause: x\n    fix_hints: [a, b]\n", encoding="utf-8")
    assert any("retryable" in i.message and i.level == "error" for i in lint_rules(str(path)))


def test_negative_timeout_means_no_limit(tmp_path):
    cmd = script(tmp_path, "print('ok')")
    assert main(["run", "--timeout", "-5", "--no-llm", "--log-dir", str(tmp_path / "l"), "--"] + cmd) == 0
