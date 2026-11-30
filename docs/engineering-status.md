# Engineering status

Tracks backlog items from `AGENTS.md`. An item is done only with evidence (tests, commands, results).

| ID | Item | Status | Evidence |
|---|---|---|---|
| A01 | Strict shared schema for rules and knowledge base | Done | `tests/test_config_validation.py` (bad shapes, duplicate ids, invalid/empty regex, quoted `'false'`, wrong types, flag vs env precedence, missing explicit KB); `tests/test_knowledge.py` |
| A02 | Retry needs explicit opt-in (`--allow-retry`); default no retry | Done | `tests/test_runner.py`: `test_transient_failure_is_not_retried_by_default`, `..._retried_when_allowed`, `..._not_retried_even_when_allowed`, `test_retry_budget_stops_retries`, limit and backoff tests |
| A03 | Original exit code preserved; deadlines; start/timeout/signal/Ctrl-C handling | Done | `tests/test_runner.py`: `test_diagnosis_crash_keeps_the_original_exit_code`, `test_hanging_command_is_stopped_at_the_timeout`, `test_timeout_also_stops_child_processes`, `test_signal_exit_is_reported_and_not_retried`, `test_missing_program_is_a_start_error`, `test_jitter_uses_injected_randomness` |
| A04 | Machine output contract, per-attempt logs, safe shell mode, safe reports | Done | `tests/test_runner.py`: `test_cli_json_stdout_is_only_json` (`json.loads` of full stdout), `test_recovered_run_keeps_the_first_attempt_log`, `test_each_run_gets_its_own_log_directory`, shell-mode tests; `tests/test_report_xml.py`: terminal colour codes in JUnit, Markdown fence break-out |
| A05–A17 | Remaining backlog | Not started | – |

## Checks for PR1

- `python -m pytest -q`: 113 passed (Linux, Python 3.12)
- `pipelinedoctor lint --strict`: 0 errors, 0 warnings
- `python -m compileall -q pipelinedoctor`: OK
- `git diff --check`: clean
- Windows: not run locally; covered by the CI matrix. POSIX-only tests (process groups, signals) are skipped on Windows.

## Known limits and open questions

- Ctrl-C handling was implemented but not tested automatically (needs a real terminal).
- On Windows, child processes are stopped with `taskkill /T /F`; there is no graceful-stop phase.
- `--allow-retry` is a per-command declaration. Per-step policy from `.pipelinedoctor/policy.yaml` arrives with A07/A08.
- Breaking change: `run` no longer retries by default and `--log` was replaced by `--log-dir` (documented in the README).
