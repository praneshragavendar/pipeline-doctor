---
name: pipeline-execution-safety
description: Review and implement safe CI execution, retry eligibility, durable operation identity, crash recovery, subprocess handling and exit-code preservation.
---

# Pipeline Execution Safety

## Load first
Read AGENTS.md; inspect runner.py, cli.py, rules_engine.py, models.py, and runner tests. Load bundled design-an-interface and python-design-patterns. For a review, use adversarial-review independently.

## Workflow
1. Draw the command lifecycle and separate build, diagnosis, and action results. Locate where the original exit code is captured and every exception that can replace it. Reproduce before editing.
2. Classify the operation: read-only, explicitly repeatable, provider-idempotent, reconcilable, or unknown/non-repeatable. A transient log signature is not authorization. Require trusted policy plus verified repeatability and bounded retries; default deny. No automatic migration/deployment/destructive action.
3. Keep invocation identity, attempt identity, diagnostic cache identity and external operation identity distinct. Use atomic claims and compare-and-set transitions; persist intent before dispatch. A crash or lease expiry is not proof the action failed. Reconcile ambiguous outcomes; if impossible, stop.
4. Set command and global deadlines, cancellation, process-tree cleanup, retry jitter, output limits. Preserve each attempt's log in a unique path. Machine-readable stdout must contain only the final structured result; diagnostics go to stderr.
5. Preserve original command exit code even if analysis, reporting or persistence fails; document signal/start/timeout semantics separately. A requested diagnostic must not be permitted to trigger arbitrary commands.

## Required tests
- Recovered 503 followed by permanent compile failure: no retry.
- Quoted YAML false rejected; no policy => no retry.
- Explicit repeatable step succeeds after bounded transient retries.
- Non-repeatable step with a transient error never repeats.
- Exception in diagnosis preserves original exit code.
- Hung subprocess/child cancellation; two concurrent runs; clean JSON stdout.
- Crash after dispatch before recording result; stale lease; duplicate events; unknown external effect stops.

## Output / gate
State which invariant each change preserves, what retry evidence exists, operation identity, and tests actually executed. No universal exactly-once guarantee. Reject P0 safety issues before release.
