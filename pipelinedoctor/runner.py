"""Runner: run a build command, diagnose a failure, and retry only when it is explicitly allowed.

    pipelinedoctor run -- mvn -B package                      # diagnose only, never retries
    pipelinedoctor run --allow-retry -- mvn -B package        # caller says the command is safe to repeat

Safety contract:
- The command's own exit code is always what `run` returns. A crash inside the diagnosis is
  reported separately and never changes or hides that exit code.
- Nothing is retried by default. A retry needs BOTH a rule marked `retryable: true` that matched
  the log AND the caller declaring the command repeatable with `--allow-retry`. A matching rule on
  its own is not enough, and a model's diagnosis never triggers a retry.
- With a team policy (policy.yaml), the policy must also allow retries for this exact step
  (`--step`), and its attempt and time limits cap the command-line ones. This is checked here,
  at the moment of retrying, not only when the command line is parsed.
- Timeouts, signals, start errors and Ctrl-C are never retried.
- Every attempt keeps its own log file inside a unique run directory.
- With a state store (lifecycle.py), each run has a durable record. A duplicate of a finished
  run is not run again, a run another worker holds is not started (exit code 75), and a retry is
  written down before it starts. A crash that leaves a non-repeatable command in an unknown state
  stops as needs_reconciliation (exit code 75). The store never changes the command's exit code.
"""

import os
import random
import shlex
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable, List, Optional, TextIO

from pipelinedoctor import redact
from pipelinedoctor.agents import Doctor
from pipelinedoctor.lifecycle import NoLedger
from pipelinedoctor.models import Diagnosis
from pipelinedoctor.policy import GENERIC, TeamPolicy

# Exit codes for failures that happen around the command, following common shell conventions.
EXIT_TIMEOUT = 124
EXIT_CANNOT_EXECUTE = 126
EXIT_NOT_FOUND = 127
EXIT_INTERRUPTED = 130
EXIT_BLOCKED = 75  # not run: another worker holds it, or a crash needs a person to reconcile (EX_TEMPFAIL)


@dataclass
class RetryPolicy:
    """When automatic retries are allowed. Disabled unless the caller opts in."""

    enabled: bool = False  # the caller declares the command safe to run more than once
    max_retries: int = 2
    backoff: float = 5.0  # seconds before the first retry; doubles each time
    max_elapsed: float = 600.0  # total seconds the whole run may take before retries stop
    jitter: bool = True  # randomise each wait (50-100%) so parallel jobs don't retry in lockstep


@dataclass
class CommandOutcome:
    exit_code: int
    status: str  # "succeeded", "failed", "timeout", "signal", "start_error" or "interrupted"
    detail: str = ""


@dataclass
class Attempt:
    number: int
    exit_code: int
    outcome: str  # "succeeded", "retried" or "stopped"
    detail: str = ""
    rule_id: Optional[str] = None
    command_status: str = "succeeded"
    log_file: str = ""
    diagnosis: Optional[dict] = None  # short summary of this attempt's diagnosis
    diagnostic_error: str = ""


@dataclass
class RunResult:
    command: str
    run_dir: str = ""
    attempts: List[Attempt] = field(default_factory=list)
    diagnosis: Optional[Diagnosis] = None
    run_key: Optional[str] = None
    state: Optional[str] = None  # final lifecycle state in the store (None without a store)
    exit_override: Optional[int] = None  # recorded or blocked result when the command was not run
    logs_deleted: bool = False

    @property
    def exit_code(self) -> int:
        if self.exit_override is not None:
            return self.exit_override
        return self.attempts[-1].exit_code if self.attempts else 1

    @property
    def succeeded(self) -> bool:
        return self.exit_code == 0

    @property
    def healed(self) -> bool:
        return self.succeeded and len(self.attempts) > 1


def display_command(command: List[str], shell: bool) -> str:
    """The command as shown in reports and summaries, with secrets in its arguments masked."""
    if shell:
        text = command[0]
    else:
        text = subprocess.list2cmdline(command) if os.name == "nt" else shlex.join(command)
    return redact.redact(text)


def _kill_tree(process: subprocess.Popen) -> None:
    """Stop the command and any children it started."""
    if process.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    else:
        try:
            os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=3)
            return
        except (ProcessLookupError, PermissionError):
            return
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
    try:
        process.kill()
    except OSError:
        pass


def run_once(command: List[str], log_path: Path, shell: bool = False,
             timeout: Optional[float] = None, out: TextIO = sys.stdout) -> CommandOutcome:
    """Run the command once, streaming its output to `out` and to the log file.

    With shell=True, `command` must hold exactly one string: the full shell command line.
    """
    target = command[0] if shell else command
    group = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt"
             else {"start_new_session": True})
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "w", encoding="utf-8") as log:
        try:
            process = subprocess.Popen(
                target, shell=shell, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace", bufsize=1, **group,
            )
        except OSError as exc:
            code = EXIT_NOT_FOUND if isinstance(exc, FileNotFoundError) else EXIT_CANNOT_EXECUTE
            message = f"pipelinedoctor: could not start command: {exc}\n"
            out.write(message)
            log.write(message)
            return CommandOutcome(code, "start_error", str(exc))

        def copy_output() -> None:
            assert process.stdout is not None
            try:
                for line in process.stdout:
                    out.write(line)
                    log.write(line)
                out.flush()
            except ValueError:  # log closed because a leftover background process kept the pipe open
                pass

        reader = threading.Thread(target=copy_output, daemon=True)
        reader.start()
        try:
            code = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_tree(process)
            process.wait()
            reader.join(timeout=5)
            message = f"\npipelinedoctor: command exceeded the {timeout:g}s timeout and was stopped\n"
            out.write(message)
            log.write(message)
            return CommandOutcome(EXIT_TIMEOUT, "timeout", f"exceeded {timeout:g}s")
        except KeyboardInterrupt:
            _kill_tree(process)
            process.wait()
            reader.join(timeout=5)
            return CommandOutcome(EXIT_INTERRUPTED, "interrupted", "stopped with Ctrl-C")
        reader.join(timeout=5)

    if code == 0:
        return CommandOutcome(0, "succeeded")
    if code < 0:  # POSIX: killed by a signal
        try:
            name = signal.Signals(-code).name
        except ValueError:
            name = f"signal {-code}"
        return CommandOutcome(128 - code, "signal", f"killed by {name}")
    return CommandOutcome(code, "failed")


def _summary(diagnosis: Diagnosis) -> dict:
    return {"status": diagnosis.status, "rule_id": diagnosis.rule_id,
            "category": diagnosis.category, "source": diagnosis.source}


def run_with_healing(
    command: List[str],
    doctor: Doctor,
    run_dir: Path,
    policy: Optional[RetryPolicy] = None,
    use_llm: bool = True,
    shell: bool = False,
    timeout: Optional[float] = None,
    out: TextIO = sys.stdout,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    rand: Callable[[], float] = random.random,
    team_policy: Optional[TeamPolicy] = None,
    step: Optional[str] = None,
    ledger=None,
) -> RunResult:
    policy = policy or RetryPolicy()
    team = team_policy or GENERIC
    ledger = ledger or NoLedger()
    result = RunResult(command=display_command(command, shell), run_dir=str(run_dir), run_key=ledger.run_key)

    def say(message: str) -> None:
        out.write(f"[pipelinedoctor] {message}\n")
        out.flush()

    opening = ledger.open(repeatable=team.retry_refusal(step, policy.enabled) is None)
    if opening.message:
        say(opening.message)
    try:
        if opening.action == "run":
            _attempts(command, doctor, run_dir, policy, team, step, ledger, result, use_llm, shell, timeout,
                      out, say, sleep, clock, rand)
        else:
            result.exit_override = opening.exit_code if opening.action == "finished" else EXIT_BLOCKED
    finally:
        result.state = ledger.state
        if not team.retain_raw_logs:
            result.logs_deleted = _delete_logs(result, run_dir)
        ledger.close()
    return result


def _delete_logs(result: RunResult, run_dir: Path) -> bool:
    """Policy retention.retain_raw_logs: false. Only this run's attempt logs, only inside its folder."""
    root = run_dir.resolve()
    for attempt in result.attempts:
        path = Path(attempt.log_file)
        if path.is_file() and not path.is_symlink() and path.resolve().is_relative_to(root):
            path.unlink()
    try:
        run_dir.rmdir()
    except OSError:
        pass
    return bool(result.attempts)


def _attempts(command, doctor, run_dir, policy, team, step, ledger, result, use_llm, shell, timeout,
              out, say, sleep, clock, rand) -> None:
    rules = {rule.id: rule for rule in doctor.rules}
    max_attempts = 1 + (max(0, policy.max_retries) if policy.enabled else 0)
    if team.max_attempts is not None:
        max_attempts = min(max_attempts, team.max_attempts)
    if team.max_retry_seconds is not None:
        policy = replace(policy, max_elapsed=min(policy.max_elapsed, team.max_retry_seconds))
    started = clock()

    for number in range(1, max_attempts + 1):
        log_path = run_dir / f"attempt-{number}.log"
        say(f"attempt {number}: {result.command}")
        ledger.attempt_started(number, str(log_path))
        outcome = run_once(command, log_path, shell=shell, timeout=timeout, out=out)
        ledger.attempt_finished(number, outcome.exit_code, outcome.status)
        attempt = Attempt(number, outcome.exit_code, "stopped", outcome.detail,
                          command_status=outcome.status, log_file=str(log_path))
        result.attempts.append(attempt)

        if outcome.status == "succeeded":
            attempt.outcome = "succeeded"
            return
        if outcome.status == "interrupted":
            attempt.detail = "stopped with Ctrl-C; not retried"
            say(attempt.detail)
            return

        # Diagnose. A failure here must never change the command's exit code.
        try:
            diagnosis = doctor.diagnose(str(log_path), use_llm=use_llm)
        except KeyboardInterrupt:
            ledger.cancel()
            attempt.detail = "diagnosis stopped with Ctrl-C"
            say(attempt.detail)
            return
        except Exception as exc:  # report it, keep the original result
            ledger.diagnosed("error")
            attempt.diagnostic_error = redact.redact(f"{type(exc).__name__}: {exc}")
            attempt.detail = "diagnosis failed; the command's exit code is unchanged"
            say(f"{attempt.detail} ({attempt.diagnostic_error})")
            return
        ledger.diagnosed(diagnosis.status)
        result.diagnosis = diagnosis
        attempt.diagnosis = _summary(diagnosis)
        attempt.rule_id = diagnosis.rule_id

        retry, detail, wait = _decide(diagnosis, rules, policy, outcome, number, max_attempts,
                                      clock() - started, rand, team, step)
        if retry and not ledger.retry_intent(number, result.command):
            retry, detail = False, f"{detail.split(';')[0]}; not retried, because the retry could not be recorded first"
        attempt.detail = detail
        say(detail)
        if not retry:
            ledger.gave_up()
            return
        attempt.outcome = "retried"
        try:
            sleep(wait)
        except KeyboardInterrupt:
            ledger.cancel()
            attempt.outcome = "stopped"
            attempt.detail = "stopped with Ctrl-C while waiting to retry"
            say(attempt.detail)
            return


def _decide(diagnosis: Diagnosis, rules: dict, policy: RetryPolicy, outcome: CommandOutcome,
            number: int, max_attempts: int, elapsed: float, rand: Callable[[], float],
            team: TeamPolicy = GENERIC, step: Optional[str] = None):
    """Return (retry?, reason, seconds to wait). Every 'no' explains why."""
    rule = rules.get(diagnosis.rule_id) if diagnosis.source == "rules" else None
    if outcome.status != "failed":
        return False, f"command ended with '{outcome.status}' ({outcome.detail}); not retried", 0.0
    if not (rule and rule.retryable):
        if diagnosis.status == "diagnosed":
            return False, (f"{diagnosis.rule_id or diagnosis.category} is not safe to retry; "
                           "needs a human (see the fix hints)"), 0.0
        return False, "unknown failure; not retried", 0.0
    refusal = team.retry_refusal(step, declared_repeatable=policy.enabled)
    if refusal:
        return False, f"{rule.id} looks transient, but {refusal}", 0.0
    if number >= max_attempts:
        return False, f"{rule.id} is transient but it failed {number} times; giving up", 0.0
    wait = policy.backoff * (2 ** (number - 1))
    if policy.jitter:
        wait *= 0.5 + 0.5 * rand()
    if elapsed + wait > policy.max_elapsed:
        return False, (f"{rule.id} is transient but the {policy.max_elapsed:g}s retry budget "
                       "would be exceeded; giving up"), 0.0
    return True, f"{rule.id} is a transient failure; retrying in {wait:g}s", wait


def run_summary_markdown(result: RunResult, diagnosis_markdown: str = "") -> str:
    if result.healed:
        title = f"recovered automatically after {len(result.attempts) - 1} retry(s)"
    elif result.succeeded:
        title = "succeeded"
    else:
        title = f"failed (exit code {result.exit_code})"
    rows = "\n".join(
        f"| {a.number} | {a.exit_code} | {a.outcome} | {_md(a.detail or '-')} |" for a in result.attempts
    )
    command = result.command.replace("`", "'")
    return (
        f"## PipelineDoctor run: {title}\n\n`{command}`\n\n"
        f"| Attempt | Exit code | Outcome | Detail |\n| --- | --- | --- | --- |\n{rows}\n\n"
        + (f"### Diagnosis of the failure\n\n{diagnosis_markdown}" if diagnosis_markdown else "")
    )


def _md(text: str) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")
