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
| A07–A17 | Remaining backlog | Not started | – |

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
- Generic-rule confidence values are still heuristic (A09/A10 replace them with evidence-based results).
- On Windows, child processes are stopped with `taskkill /T /F`; there is no graceful-stop phase.
- `--allow-retry` is a per-command declaration. Per-step policy from `.pipelinedoctor/policy.yaml` arrives with A07/A08.
- Breaking change: `run` no longer retries by default and `--log` was replaced by `--log-dir` (documented in the README).
