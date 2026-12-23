# Engineering status

Tracks backlog items from `AGENTS.md`. An item is done only with evidence (tests, commands, results).

| ID | Item | Status | Evidence |
|---|---|---|---|
| A01 | Strict shared schema for rules and knowledge base | Done | `tests/test_config_validation.py` (bad shapes, duplicate ids, invalid/empty regex, quoted `'false'`, wrong types, flag vs env precedence, missing explicit KB); `tests/test_knowledge.py` |
| A02 | Retry needs explicit opt-in (`--allow-retry`); default no retry | Done | `tests/test_runner.py`: `test_transient_failure_is_not_retried_by_default`, `..._retried_when_allowed`, `..._not_retried_even_when_allowed`, `test_retry_budget_stops_retries`, limit and backoff tests |
| A03 | Original exit code preserved; deadlines; start/timeout/signal/Ctrl-C handling | Done | `tests/test_runner.py`: `test_diagnosis_crash_keeps_the_original_exit_code`, `test_hanging_command_is_stopped_at_the_timeout`, `test_timeout_also_stops_child_processes`, `test_signal_exit_is_reported_and_not_retried`, `test_missing_program_is_a_start_error`, `test_jitter_uses_injected_randomness` |
| A04 | Machine output contract, per-attempt logs, safe shell mode, safe reports | Done | `tests/test_runner.py`: `test_cli_json_stdout_is_only_json` (`json.loads` of full stdout), `test_recovered_run_keeps_the_first_attempt_log`, `test_each_run_gets_its_own_log_directory`, shell-mode tests; `tests/test_report_xml.py`: terminal colour codes in JUnit, Markdown fence break-out |
| A05 | Evidence: line numbers, recovered transient errors don't win, bounded input, literal agent search | Done | `tests/test_evidence.py` (recovered 503 then compile error, run not retried, transient at the end, line numbers, clean log stays unknown, UTF-16, long lines, huge log keeps the end, catastrophic regex treated as text, JSON fields) |
| A06 | Redaction boundary before prompts/reports/summaries; external AI opt-in; fail closed | Done | `tests/test_privacy.py` (no seeded secret in text/JSON/Markdown/JUnit or in the LLM prompt, env-var values, key alone ≠ opt-in, redaction failure stops analysis and never calls the LLM, secrets in the `run` command line are masked); all 8 sample logs give unchanged diagnoses with no false masking |
| A07 | Optional team context: trusted folders (`--context`, layered) or a git revision (`--context-revision`); provenance (path, scope, revision, sha256); bounded, text-only, redacted; explicit service/environment selection; generic mode when absent; fail closed when unreadable | Done | `tests/test_context.py` (generic mode, missing files, missing folder fails closed, provenance and digest stability, secret masked + lint error, oversized, binary, stale review date, symlinked context/policy/runbook, runbook path traversal, section retrieval, service scope, conflicting layers keep both, agent reads context and report records it, PR working-tree change ignored with trusted revision, unknown revision, symlink committed in git, option-like revision, literal folder names, unreadable context never stops `run`) |
| A08 | Policy schema v1 (investigation budgets/tools/egress, retry steps/repeatability/limits, `diagnose_only`, retention, redaction); one validator for lint and runtime; tighten-only layering; enforcement at tool dispatch, before each model call and at the retry decision, with reasons | Done | `tests/test_policy.py` (example policy valid, 13 malformed cases, child tightens, inheritance, first file grants only what it says, scopes tighten, scope can't grant, scope selection required, retry refusals with reasons, CLI retry allowed/denied/capped, malformed policy keeps exit code, disallowed tool refused at dispatch, tool/model/time budgets, external AI blocked while local works, policy text not in prompt, `lint --context`) |
| A09 | Harness contract: typed tool arguments and final schema, qualitative certainty (no percentages), reply/response size limits, NaN/Infinity rejected, one global deadline passed to every model call, fallback skipped without time, transient-only provider retry, named outcomes, instructions in the system message and log/tool text in data blocks | Done | `tests/test_harness.py` (12 invalid actions incl. NaN/Infinity/`{}`/wrong types/extra args/unknown tool, 9 invalid finals, invented and unseen line IDs, ranges, one-shot must cite shown lines, certainty caps, rules certainty and schema v2, clean log stays unknown, timeout/provider/malformed outcomes, tool crash recorded, call counts, remaining time per call, no fallback after deadline, transient retry once / permanent never / no time no retry, malformed Ollama and Anthropic responses, HTTP 503 vs 401, log injection stays inside the data block) |
| A10 | Read-only repo tools at one commit (`read_repo_file`, `get_commit_diff`, `get_pipeline_config`), `compare_runs` interface (no provider yet), evidence IDs with source, line range and sha256, deterministic reference checks, alternatives and missing evidence, unsafe suggestions removed, abstain without a real log line | Done | `tests/test_repo_tools.py` (commit not working tree, older commit and line window, secrets masked in files and diffs, diff vs parent and vs base, CI files listed, 7 path escapes, symlink, large and binary files, repository diff drivers never run, unknown commit, agent cites a diff with provenance, tool result alone abstains, invented E IDs rejected, tools not offered without `--repo`, unsafe hints removed or rejected, CLI flags and bad repo warning) |
| A11 | Local SQLite store (standard library) with migrations; run identity from `--operation-id`, GitHub run/job/step (+ re-run attempt), or a local UUID; operation keys from logical run + step + action + canonical parameters (no attempt number); investigation cache keyed by log, rules, knowledge base, context/policy, repo commit, harness and model; metadata only; retention | Done | `tests/test_store.py` (migration and reopen, newer schema refused, corrupt file, failed transition changes nothing, cleanup keeps recent/unfinished runs and files outside the runs folder), `tests/test_lifecycle.py` (no log text or seeded secret in the database, raw logs deleted by policy, old logs cleaned at the next run, cache reuse, cache key changes with the model, failed investigations not cached) |
| A12 | Durable states with claims, leases, compare-and-set transitions and fencing; retry intent written before it starts and its result after; crash recovery that stops when the outcome is unknown | Done | `tests/test_store.py` (new/resume/busy claims, stale owner can't write, full state path, 8 simultaneous workers → 1 claim, operation intent recorded once, unfinished operations found), `tests/test_lifecycle.py` (completed/diagnosed/recovered runs, duplicate of a finished run not re-run, duplicate while running exits 75, crash before start runs, crash mid-command → needs_reconciliation or re-run if repeatable, planned retry not replayed, dispatched retry with unknown result stops, crash after diagnosis returns recorded exit code, unusable/locked store with and without `--operation-id`, store failure before a retry → no retry, stale owner mid-run → no retry, `--no-state`) |
| A13 | GitHub provider adapter (`github.py`) and `analyze-run`: run/job metadata, job logs, last comparable successful run; pagination on the API host only, bounded responses and logs, timeouts and one deadline, rate limits, auth errors, run/repo and PR ownership checks; token never sent to the log storage host; reusable workflow that never checks out PR code | Done | `tests/test_github.py` (token required, run ownership, 4 bad repo names incl. `../etc`, pagination stops at a foreign host, log redirect without the token, non-HTTPS redirect refused, 429/401/403/404/500 kinds, oversized response, timeout and deadline, PR in this repo vs fork vs push, comparable run is earlier, only failed jobs diagnosed, unknown job; CLI: exit 0 with a failed build, job summary, no comment unless asked, no PR → comment skipped, API failure → 3, no token → 3, token never printed). All against a fake GitHub; no live run yet |
| A14 | Idempotent report publication and `compare_runs`: one PR comment per PR and workflow found by a marker and updated, lost create responses reconciled, race duplicates cleaned, other users' comments untouched, Markdown sanitized; job summary first, comment opt-in; compare_runs reports new error lines or missing history honestly | Done | `tests/test_github.py` (create then update, lost response not re-posted, failed create not retried, race cleanup keeps the oldest, foreign marker untouched, sanitize: mentions, images, HTML, marker spoof, code blocks kept, size cap; compare_runs: new lines, nothing new, no history, wrong job, API error; agent cites a line found by compare_runs) |
| A15 | Engineer feedback (correct/incorrect/unknown, confirmed cause and fix, source, reporter, date) stored as unverified; verification by a second person; human-approved promotion into a user's knowledge base with dedupe, provenance, conflict and stale checks; no automatic rule or policy change | Done | `tests/test_feedback.py` (stored unverified, correct takes the diagnosis cause, 4 invalid inputs, source required, secrets masked, reporter can't verify, rejected can't be verified, unverified/verified listed apart, conflicting feedback blocks promotion until rejected, agreeing feedback isn't a conflict, stale context needs --accept-stale, only verified/known verdicts promoted, reporter can't approve, incident added with provenance and comments kept, same fix deduplicated, bundled KB never written, invalid or non-list KB not overwritten, rules unchanged; CLI flow, analyze-run job selection, errors exit 3); `tests/test_store.py` (a PR5 database upgrades to schema 2) |
| A16–A17 | Remaining backlog | Not started | – |

## Checks for PR6b

- `python -m pytest -q`: 391 passed (Linux, Python 3.13), also with GitHub Actions variables set
- `pipelinedoctor lint --strict`, `compileall`, `git diff --check`: clean
- CLI smoke: analyze → feedback add → reporter's own verify refused → verify → promote → new KB file passes `lint --strict`
- Dockerfile fixed (exact runtime versions from `requirements.lock`, git installed, writable `/work` for the non-root user); not built locally (no Docker engine here), built by the CI `docker` job

## Checks for PR6a

- `python -m pytest -q`: 364 passed (Linux, Python 3.13), also with GitHub Actions variables set
- `pipelinedoctor lint --strict`, `compileall`, `git diff --check`: clean
- Not done here: a live `analyze-run` against a real failed run (needs a token; the sandbox can't reach GitHub)

## Checks for PR5

- `python -m pytest -q`: 328 passed (Linux, Python 3.13), also with GitHub Actions variables set
- `pipelinedoctor lint --strict`, `compileall`, `git diff --check`: clean
- Fixed after the first CI run: in GitHub Actions every `run` in a job got the same identity, so a second, different command would have been skipped as a duplicate. The automatic identity now needs `--step` and includes the command (`test_two_commands_in_one_github_job_both_run`)
- Tests use a private state store each (`PIPELINEDOCTOR_STATE_DB` set in `tests/conftest.py`), so nothing is written into the repository

## Checks for PR4

- `python -m pytest -q`: 280 passed (Linux, Python 3.13)
- `pipelinedoctor lint --strict` and `lint --strict --context engineering-skills/examples/.pipelinedoctor`: 0 errors, 0 warnings
- `compileall`, `git diff --check`: clean
- Sample logs (rules only): same rule for all 8 logs as before; certainty `high`/`medium` instead of 90%/80%
- Not run here: the CI `agent` job with a real Ollama model (needs the model download); it now prints certainty, outcome and cited lines

## Checks for PR3

- `python -m pytest -q`: 204 passed (Linux, Python 3.13)
- `pipelinedoctor lint --strict`: 0 errors, 0 warnings; `pipelinedoctor lint --strict --context engineering-skills/examples/.pipelinedoctor`: 0 errors, 0 warnings
- `compileall`, `git diff --check`: clean
- CLI smoke: example context without `--environment` turns retries off with a warning; `--environment staging` records policy + context sha256 in JSON; policy refuses `--allow-retry` with the reason; a missing `--context` folder keeps the command's exit code (5)

## Checks for PR2

- `python -m pytest -q`: 133 passed (Linux, Python 3.12)
- `pipelinedoctor lint --strict`, `compileall`, `git diff --check`: clean
- Sample logs: same rule for all 8 logs before and after; no `[REDACTED]` in their reports

## Checks for PR1

- `python -m pytest -q`: 113 passed (Linux, Python 3.12)
- `pipelinedoctor lint --strict`: 0 errors, 0 warnings
- `python -m compileall -q pipelinedoctor`: OK
- `git diff --check`: clean
- Windows: verified by the CI matrix on PR #2 (all checks green).

## Known limits and open questions

- Ctrl-C handling was implemented but not tested automatically (needs a real terminal).
- Redaction is pattern-based and cannot catch every secret; raw output stays in the console and local attempt logs.
- Rule certainty (`high` with several evidence lines, `medium` with one) is still a heuristic label, not measured accuracy; measuring it is the M4 evaluation work.
- Evidence verification checks that references are real and were shown to the agent. It does not yet score whether the cited lines support or contradict the cause; a model verifier is only worth adding if the M4 evaluation shows it helps.
- The stricter final-answer schema (evidence + certainty) is new for small local models; the CI `agent` job is the check that `qwen2.5:7b` still follows it.
- `get_commit_diff` output is cut at 60 KB and shown to the agent in 1500-character pieces; very large commits are only partly visible.
- A git process that hangs while its output is being read is not killed by the timeout (reads are size-bounded, not time-bounded).
- On Windows, child processes are stopped with `taskkill /T /F`; there is no graceful-stop phase.
- `--allow-retry` is still required as the repeatability declaration; a team policy adds per-step permission on top (`--step`).
- Retention deletes only attempt logs PipelineDoctor recorded in the store; logs from runs made with `--no-state` are not cleaned up.
- A run's lease lasts its timeout × attempts + 5 minutes. With `--timeout 0` (no limit) a very long command can outlive its lease; a duplicate would then see a possible crash and stop as `needs_reconciliation` (safe, but needs a person).
- A retry is marked as started just before the backoff wait, so a crash during the wait is treated as "may have run" (the cautious choice).
- Recovery has no provider to ask what really happened; unknown outcomes always stop unless the step is declared repeatable.
- `analyze-run` uses job logs (plain text), not the run-level ZIP archive. A job whose log GitHub no longer keeps (expired retention) gives a 404 → exit 3.
- Comparable run = same workflow, branch and event, latest earlier success in the first 30 results; same-named job. No environment or matrix matching yet.
- Two publishers racing can briefly create two comments; the next publish keeps the oldest and deletes the other (only comments by the configured author).
- The reusable workflow installs PipelineDoctor from this Git repository at a ref (no PyPI release yet); pin a commit SHA for reproducible runs.
- Feedback names (reporter, reviewer, approver) are typed in, not authenticated; the two-person rule stops honest mistakes, not someone typing a colleague's name.
- "Same diagnosis" for conflicts means the same evidence lines and stated cause; feedback on a re-run with slightly different log lines is treated as a separate diagnosis.
- `requirements.lock` was generated on Python 3.13; the image uses 3.12 (the CI build is the check that every pinned version installs there).
- Only `anthropic` counts as external AI. An `OLLAMA_HOST` pointing at another machine is not treated as egress.
- `lint --context-revision` checks policy.yaml and CONTEXT.md in that revision, but lists runbooks/services/environments files only for folders on disk.
- `git ls-tree` did not glob folder names in testing; `--literal-pathspecs` is kept as a defence anyway.
- Context is not split into sections per call beyond headings; the agent asks for one heading at a time (`get_context`).
- Breaking change: `run` no longer retries by default and `--log` was replaced by `--log-dir` (documented in the README).
