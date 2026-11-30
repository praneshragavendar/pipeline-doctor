"""Run ledger: connects `pipelinedoctor run` to the state store (store.py).

The runner tells the ledger what happens (attempt started, finished, diagnosed, retry wanted).
The ledger records it and answers the questions that need history:

- Has this run already happened? A duplicate of a finished run returns the recorded exit code
  without running the command again. A run another worker is still handling is not started.
- Did a worker crash? If it crashed before the command started, run normally. If the command may
  have been running (or a retry may have started), nobody can know what it already did, so:
  run it again only if the step is declared repeatable, otherwise stop as needs_reconciliation.
  A retry that was only intended (never started) is not replayed: policy is re-checked on a new run.
- May we retry? Only after the intent is safely written. If the store fails or another worker took
  over, no further side effects happen.

The ledger never changes the command's exit code. Store problems are reported as warnings.
"""

from dataclasses import dataclass
from typing import Callable, Optional

from pipelinedoctor.store import FINISHED, Busy, RunIdentity, StaleOwner, Store, StoreError, operation_key

LEASE_MARGIN_SECONDS = 300


@dataclass
class Opening:
    action: str  # "run", "finished" (report the recorded result) or "blocked" (do nothing)
    exit_code: Optional[int] = None
    message: str = ""


class RunLedger:
    def __init__(self, store: Store, ident: RunIdentity, owner: str, step: Optional[str],
                 lease_seconds: float, warn: Callable[[str], None]):
        self.store, self.ident, self.owner, self.step = store, ident, owner, step
        self.ttl = lease_seconds + LEASE_MARGIN_SECONDS
        self.warn = warn
        self.fence = 0
        self.state: Optional[str] = None
        self.op_key: Optional[str] = None  # the retry currently being carried out
        self.retried = False
        self.broken: Optional[str] = None

    @property
    def run_key(self) -> str:
        return self.ident.run_key

    def _safe(self, what: str, call: Callable[[], object]) -> bool:
        if self.broken:
            return False
        try:
            call()
            return True
        except (StaleOwner, StoreError) as exc:
            self.broken = str(exc)
            self.warn(f"state store: could not record {what} ({exc}); no further retries will run")
            return False

    def _move(self, to_state: str, exit_code: Optional[int] = None) -> bool:
        def do():
            self.fence = self.store.transition(self.run_key, self.owner, self.fence, to_state, self.ttl, exit_code)
            self.state = to_state
        return self._safe(f"state {to_state}", do)

    # --- start / recovery ---------------------------------------------------------------------

    def open(self, repeatable: bool) -> Opening:
        try:
            return self._open(repeatable)
        except (StaleOwner, StoreError) as exc:
            self.broken = str(exc)
            if not self.ident.stable:  # nothing to de-duplicate against: run, just unrecorded
                self.warn(f"state store unavailable, this run is not recorded: {exc}")
                return Opening("run")
            return Opening("blocked", message=f"the state store could not be used ({exc})")

    def _open(self, repeatable: bool) -> Opening:
        try:
            record, how = self.store.claim(self.run_key, self.ident.identity, self.owner, self.ttl)
        except Busy:
            return Opening("blocked", message="another worker is running this operation; not started again")
        self.fence, self.state = record.fence, record.state
        if how == "new" or record.state == "received":
            return Opening("run")
        if record.state in FINISHED:
            code = 1 if record.exit_code is None else record.exit_code
            return Opening("finished", code, f"this operation already finished ({record.state}, exit code {code}); "
                                             "not run again")
        if record.state == "needs_reconciliation":
            return Opening("blocked", message="this operation is in needs_reconciliation; a person must check "
                                              "what the earlier attempt did before it can run again")
        unfinished = self.store.unfinished_operations(self.run_key)
        dispatched = [key for key, state in unfinished if state == "dispatched"]
        if record.state == "action_pending" and not dispatched:
            for key, _ in unfinished:
                self.store.set_operation(key, "failed", self.owner, self.fence)
            self._move("failed")
            code = 1 if record.exit_code is None else record.exit_code
            return Opening("finished", code, "a retry from a worker that crashed was only planned, never started; "
                                             "it is not replayed (run again to re-check the policy)")
        if record.state in ("executing", "action_pending"):
            if repeatable:
                for key in dispatched:
                    self.store.set_operation(key, "unknown", self.owner, self.fence)
                return Opening("run", message="an earlier worker crashed while the command may have been running; "
                                              "running it again because the step is declared repeatable")
            for key in dispatched:
                self.store.set_operation(key, "unknown", self.owner, self.fence)
            self._move("needs_reconciliation")
            return Opening("blocked", message="an earlier worker crashed while the command may have been running, "
                                              "and the step is not declared repeatable: marked needs_reconciliation")
        # verifying / investigating: the command finished and its exit code is recorded.
        code = 1 if record.exit_code is None else record.exit_code
        return Opening("finished", code, f"an earlier worker stopped after the command finished (exit code {code}); "
                                         "not run again")

    # --- events from the runner ---------------------------------------------------------------

    def attempt_started(self, number: int, log_path: str) -> None:
        if self.state != "executing":
            self._move("executing")
        self._safe("the attempt", lambda: self.store.add_attempt(self.run_key, self.owner, self.fence, number, log_path))

    def attempt_finished(self, number: int, exit_code: int, status: str) -> None:
        self._safe("the attempt result",
                   lambda: self.store.finish_attempt(self.run_key, self.owner, self.fence, number, exit_code, status))
        if self.op_key:
            self._move("verifying")
            op = self.op_key
            self._safe("the retry result", lambda: self.store.set_operation(
                op, "succeeded" if exit_code == 0 else "failed", self.owner, self.fence))
            self.op_key = None
        if status == "succeeded":
            self._move("completed", 0)
        elif status == "interrupted":
            self._move("cancelled", exit_code)
        else:
            self._move("investigating", exit_code)

    def diagnosed(self, status: str) -> None:
        self._move(status if status in ("diagnosed", "unknown") else "error")

    def retry_intent(self, sequence: int, command: str) -> bool:
        """Write down the retry BEFORE it starts. False = don't retry."""
        if self.broken:
            return False
        key = operation_key(self.ident.logical_key, self.step, "retry", {"command": command, "sequence": sequence})
        if not self._move("action_pending"):
            return False
        result = {}
        if not self._safe("the retry intent", lambda: result.setdefault(
                "state", self.store.begin_operation(key, self.run_key, "retry", key, self.owner, self.fence))):
            return False
        if result["state"] != "new":
            self.warn(f"state store: this retry was already recorded ({result['state']}); not repeated")
            self._move("failed")
            return False
        if not self._safe("the retry start", lambda: self.store.set_operation(key, "dispatched", self.owner, self.fence)):
            return False
        self.op_key, self.retried = key, True
        return True

    def cancel(self) -> None:
        if self.state in ("received", "executing", "investigating", "action_pending"):
            self._move("cancelled")

    def gave_up(self) -> None:
        if self.retried and self.state in ("diagnosed", "unknown", "error"):
            self._move("failed")

    def close(self) -> None:
        """Release the lease so a later duplicate sees the final state at once."""
        if not self.broken:
            try:
                self.store.expire(self.run_key, 0)
            except StoreError:
                pass
        self.store.close()


class NoLedger:
    """Used with --no-state, or when the store is unavailable for a run without a stable identity."""

    run_key: Optional[str] = None
    state: Optional[str] = None
    broken: Optional[str] = None

    def open(self, repeatable: bool) -> Opening:
        return Opening("run")

    def attempt_started(self, number: int, log_path: str) -> None:
        pass

    def attempt_finished(self, number: int, exit_code: int, status: str) -> None:
        pass

    def diagnosed(self, status: str) -> None:
        pass

    def retry_intent(self, sequence: int, command: str) -> bool:
        return True

    def gave_up(self) -> None:
        pass

    def cancel(self) -> None:
        pass

    def close(self) -> None:
        pass
