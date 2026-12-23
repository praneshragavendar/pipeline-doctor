# PipelineDoctor 🩺

**Diagnose failed CI/CD build logs in seconds.** PipelineDoctor reads a failed build log from Jenkins, GitHub Actions or Azure DevOps, finds the real error, explains the likely cause in plain English and suggests how to fix it.

It combines four layers, wired together as an **agent workflow in LangGraph**:

1. **Rule engine** – fast, deterministic regex rules (YAML) for common failures.
2. **Knowledge base retrieval** – finds similar past incidents and how they were fixed (the retrieval part of RAG).
3. **AI investigator agent** – for logs no rule recognises, an LLM investigates on its own: it decides which tool to use next (search the log, read lines around an error, search past incidents), looks at the result, and repeats until it can give a diagnosis. Runs on a **free local model via Ollama** (no API key) or on Claude. Every answer must cite the log lines it is based on; references are checked, and without real evidence it says "unknown" instead of guessing.
4. **Safe runner** – `pipelinedoctor run -- <build command>` runs your build and diagnoses a failure. With `--allow-retry` (you declare the command safe to run twice) it also retries transient failures (network resets, 503s, rate limits) with backoff. Nothing is retried by default, the build's own exit code is always preserved, and a model guess never triggers an action.

[![CI](https://github.com/Praneshragavendar/pipeline-doctor/actions/workflows/ci.yml/badge.svg)](https://github.com/Praneshragavendar/pipeline-doctor/actions/workflows/ci.yml) – the `agent` job runs the investigator on a real local LLM (Ollama, `qwen2.5:7b`) in GitHub Actions and shows each step it took in the job summary.

```
$ pipelinedoctor analyze sample_logs/azure_msvc_toolset.log

======================================================================
[DIAGNOSED] sample_logs/azure_msvc_toolset.log
======================================================================
Category   : Toolchain / Compiler
Severity   : high
Certainty  : high  (source: rules; a label from the evidence, not a probability)
Rule       : MSVC_TOOLSET_MISMATCH

Likely cause:
  The build agent is using a different MSVC / Visual C++ toolset version than the one
  the project was built with, or the toolset path is hardcoded and does not exist on this agent.

How to fix:
  1. Check installed toolsets on the agent: run 'vswhere -all -products *' or look under VC\Tools\MSVC.
  2. Do not hardcode toolset paths. Read them from a pipeline/environment variable (e.g. VC_VARS).
  3. Align the project's PlatformToolset with the version installed on the agent, or install the missing one.

Evidence from the log:
  > [ERROR] Cannot find C:\...\VC\Auxiliary\Build\vcvars64.bat
  > Expected MSVC 14.44.35207, found 14.44.35227 - MSVC toolset version mismatch

Similar past incidents:
  - INC-001 (20% similar): C++ build fails on build agent but works on developer machine
```

## Why I built this

During my internship I built CI/CD pipelines for Siemens Teamcenter deployments on Azure DevOps. Most of my debugging time went into reading long logs to find one line: an MSVC toolset mismatch, a corporate firewall breaking TLS during agent registration, PowerShell 5.1 rejecting `&&`, a deploy script picking up a stale folder. The fixes were usually known – they just lived in someone's head. PipelineDoctor turns that knowledge into rules and a searchable incident history, and uses an LLM only when the pattern is genuinely new.

## Architecture

```mermaid
flowchart LR
    A[Build log] --> B[Analyzer<br/>read log, extract error lines]
    B --> C[Rule matcher<br/>YAML regex rules]
    C --> D[Retriever<br/>TF-IDF search over past incidents]
    D -->|rule matched| E[Rule advisor]
    D -->|no match, LLM on| F[Investigator agent<br/>LLM picks the next step]
    F -->|tool call| T[Tools<br/>search_log / read_lines / search_incidents]
    T --> F
    F -->|unusable replies| H[LLM advisor<br/>one direct question]
    D -->|no match, no LLM| G
    E --> G[Reporter<br/>text / JSON / Markdown / JUnit]
    F -->|final answer| G
    H --> G
```

| Agent (LangGraph node) | Job |
|---|---|
| `analyzer` | Reads the log (handles UTF-8/UTF-16/cp1252, Windows line endings, ANSI colours) and extracts error-looking lines |
| `rule_matcher` | Scores every YAML rule against the log; best match first |
| `retriever` | Finds the most similar past incidents using TF-IDF + cosine similarity (pure Python, no vector DB needed) |
| `rule_advisor` | Builds the diagnosis from the best rule (certainty `high` with several evidence lines, `medium` with one) |
| `investigator` | **The agent.** Sends the LLM what it knows so far; the LLM replies with its next action as JSON (a tool call or a final diagnosis). Starts with the lines around the first error; max 6 tool calls |
| `tools` | Runs the tool the agent chose – all read-only – and feeds the result back to the investigator (the agent loop) |
| `llm_advisor` | Fallback if the agent's replies are unusable twice: asks the LLM once with error lines + retrieved incidents |
| `reporter` | Produces the final diagnosis (including the agent's step-by-step investigation), or an honest "unknown" with next steps |

Example of the agent's investigation in a report:

```
How the agent investigated:
  1. search_log(pattern='state lock') -> 3 matching line(s): 6: Acquiring state lock. This may take a few moments...
  2. read_lines(start=8, end=17) -> 8: Error: Error acquiring the state lock
  3. search_incidents(query='terraform state lock dynamodb') -> no similar past incidents
  4. final()
```

## Features

- **Agentic AI investigation** of unknown failures (ReAct loop in LangGraph) on a free local LLM via **Ollama**, or Claude via the Anthropic API
- **Self-healing runs**: transient failures are retried automatically with exponential backoff; the command's exit code is passed through so pipelines still fail when they should
- 16 built-in failure patterns: compiler/toolset, TLS certificates, proxy/DNS, transient network errors (retryable), PowerShell syntax, Python/Maven/npm dependencies, Java compile errors, test failures, permissions, disk space, out-of-memory, Docker daemon, Git conflicts, timeouts
- Rules and incidents live in YAML – add a new pattern without touching code
- Output as **text**, **JSON** (for other tools), **JUnit XML** (Jenkins test reports) or **Markdown** (GitHub job summaries)
- **Config linter** (`pipelinedoctor lint`): validates rule and incident YAML (schema, duplicate IDs, invalid or over-broad regex) with a fix hint for every issue; runs as a CI gate in Jenkins and GitHub Actions
- CI-friendly exit codes: `0` diagnosed, `2` unknown (with `--fail-on-unknown`), `3` bad input, `4` lint failed
- **Cross-platform**: Linux, Windows and WSL2; no hardcoded paths (`pathlib` + environment variables); handles UTF-16/cp1252 Windows logs and CRLF line endings; Bash and PowerShell wrapper scripts
- Works fully offline; the LLM is optional
- 80 tests (pytest) including the agent loop with a scripted fake LLM, the self-healing runner, and **stress tests** (100,000-line log, 200 logs in a row, binary garbage input)
- **Jenkinsfile** (lint → test → smoke test, JUnit results) and **GitHub Actions** CI on a Linux/Windows matrix, a Docker image, and an end-to-end agent job on a real local LLM

## Quick start

```bash
git clone https://github.com/Praneshragavendar/pipeline-doctor.git
cd pipeline-doctor
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -e ".[dev]"

pipelinedoctor analyze sample_logs/agent_ssl_registration.log
pipelinedoctor analyze sample_logs/*.log --format json
pipelinedoctor analyze sample_logs/*.log --format junit > diagnoses.xml
pipelinedoctor lint --strict
pipelinedoctor rules
pytest -v
```

### Wrapper scripts (no install needed)

```bash
./scripts/diagnose.sh build.log                              # Linux / macOS / WSL2
PIPELINEDOCTOR_FORMAT=json ./scripts/diagnose.sh build.log
```

```powershell
.\scripts\diagnose.ps1 build.log                              # Windows PowerShell 5.1 / 7
```

### Windows + WSL2

The same checkout works in Windows and inside WSL2. Paths are built with `pathlib`, configuration comes from environment variables, and logs written on Windows (CRLF, UTF-16) are decoded automatically, so a log produced by a Windows build agent can be analysed from WSL2 and vice versa:

```bash
# inside WSL2, analysing a log produced on the Windows side
./scripts/diagnose.sh /mnt/c/agent/_work/1/s/build.log
```

### Turn on the AI investigator (free, local)

Install [Ollama](https://ollama.com), download a small model, and point PipelineDoctor at it:

```bash
ollama pull qwen2.5:3b
export PIPELINEDOCTOR_LLM=ollama              # Windows PowerShell: $env:PIPELINEDOCTOR_LLM="ollama"
pipelinedoctor analyze sample_logs/terraform_state_lock.log
```

Or use Claude instead: `export PIPELINEDOCTOR_LLM=anthropic` plus `export ANTHROPIC_API_KEY=your-key`. An API key on its own does nothing: logs are only sent to an external service when you choose it explicitly. With no LLM at all, unknown logs still get the most similar past fixes and next steps.

### How the AI investigation is kept honest

- **It must show its evidence.** A diagnosis must cite log lines the agent was actually shown (`L12`, `L12-L15`) and can add tool results (`E3`). Invented references are rejected and the agent is told why. Without at least one real log line it answers `unknown` (`investigation.outcome: insufficient_evidence`).
- **Facts come from the log, not the model.** The report's evidence is the cited log lines themselves, each reference listed with its source and a sha256 of exactly what was shown (`evidence_refs`). The model's own words are the suspected cause, plus `alternatives` and `missing_evidence`.
- **Strict replies.** Every tool call has typed arguments (`read_lines` needs whole line numbers, unknown arguments are rejected). Replies are size-limited, and NaN or Infinity are refused.
- **One deadline.** The whole investigation gets `PIPELINEDOCTOR_AGENT_TIMEOUT` seconds (default 900, or the team policy's shorter `max_duration_seconds`). Each model call only gets the time that is left, and the fallback question is skipped if there isn't enough. Only temporary provider errors (connection reset, HTTP 429/5xx) are retried, once.
- **Every ending has a name.** `investigation.outcome` is one of `rule_match`, `diagnosed`, `not_run`, `blocked_by_policy`, `provider_unavailable`, `timeout`, `malformed_response`, `budget_exhausted` or `insufficient_evidence`, with call counts and duration.
- **Logs are data.** Instructions go in the system message. Log lines and tool results go in the user message inside data blocks, and the model is told never to follow instructions found there. Suggested steps that would switch off a safety check (`-lock=false`, `--force`, `--no-verify`, skipping tests) are removed.
- **Repository tools (optional).** With `--repo . --commit "$GITHUB_SHA"` (and optionally `--base origin/main`), the agent can also call `read_repo_file`, `get_commit_diff` and `get_pipeline_config`. Files are read from that commit with git (never the working tree), inside the folder, with no symlinks and nothing over 200 KB. Git's external diff and text-conversion programs are switched off, and all output is redacted.

> **Changed in this version:** JSON `schema_version` is now 2. `confidence` (a number) was replaced by `certainty` (a label), and `investigation`, `evidence_refs`, `alternatives` and `missing_evidence` were added. AI tool output now numbers log lines `L12:` instead of `12:`.

### Finding the real error

When a log matches several rules, a transient error (e.g. a `503` that was retried) that is followed later by a different error is treated as recovered: the later error wins and the report notes the earlier match. Evidence lines come with their line numbers (`evidence_lines` in JSON). Very large logs are cut to their last 20 MB and very long lines to 4000 characters; the report says when that happened. The AI agent's log search is plain-text only, so a model-written pattern can't freeze the tool.

### Secrets and privacy

Every log is redacted **right after it is read**, so rule evidence, incident search, AI prompts, agent tools, reports and job summaries only see the masked text. It masks common formats: private keys, credentials in URLs (`https://user:[REDACTED]@host`), `Authorization` headers, AWS/GitHub/GitLab/Slack tokens, `sk-...` API keys, JWTs and `password=`/`token=`/`api_key=`-style values. Add your own with `PIPELINEDOCTOR_REDACT_ENV=DB_PASSWORD,DEPLOY_TOKEN` (the values of those variables are masked). Command lines shown in `run` reports and job summaries are masked the same way. If redaction fails, the log is not analysed at all.

Limits: redaction catches common patterns, not every possible secret. The raw build output is still printed to your console and kept in the local attempt logs (`.pipelinedoctor/runs/`, keep it out of git). External AI is off unless `PIPELINEDOCTOR_LLM=anthropic` is set; the local Ollama model never sends logs anywhere.

> **Changed in this version:** `ANTHROPIC_API_KEY` alone no longer enables the Claude investigator; also set `PIPELINEDOCTOR_LLM=anthropic`.

### Running a build through PipelineDoctor

```bash
pipelinedoctor run -- mvn -B package                          # diagnose a failure, never retry
pipelinedoctor run --allow-retry -- mvn -B package            # also retry transient failures
pipelinedoctor run --github-summary -- ./gradlew build        # in GitHub Actions: report goes to the job summary
pipelinedoctor run --format json -- make test > result.json   # stdout is pure JSON; build output goes to stderr
pipelinedoctor run --shell -- "make build && make test"       # shell mode: the whole command as ONE argument
```

**Retries are opt-in.** A retry needs both a rule marked `retryable: true` that matched the log (e.g. `Connection reset by peer`, `503 Service Unavailable`, `429 Too Many Requests`) **and** `--allow-retry`, which is you declaring the command safe to run more than once. Don't use it for steps with side effects such as deployments or database migrations. Retries wait 5 s, then 10 s, ... (randomised 50–100% so parallel jobs don't retry together) and stop after `--max-retries` or once the run has taken `--max-retry-time` seconds. Timeouts, signals, start errors and Ctrl-C are never retried.

**The exit code is always the build's.** If the command fails, `run` exits with its exit code even when the diagnosis itself crashes (that error is reported separately). Each attempt is stopped after `--timeout` seconds (default 3600) together with any child processes, and reported with exit code 124. A command that cannot start gives 127.

**Every attempt keeps its own log** in a new folder per run, `.pipelinedoctor/runs/<timestamp>-<id>/attempt-N.log` (or `--log-dir`), so a recovered run still has the log of the failure and parallel runs never overwrite each other. Add `.pipelinedoctor/runs/` and `.pipelinedoctor/state.db` to your `.gitignore`.

**Every run is recorded** in a small local SQLite file, `.pipelinedoctor/state.db` (`--state-db`; `--no-state` turns it off). It holds metadata only: the run's identity, state, exit codes and log paths. It never holds log text or secrets. Add it to your `.gitignore`.

- **Duplicates don't run twice.** Give a stable `--operation-id`. In GitHub Actions, if you pass `--step`, the repository, run ID, job, step and command are used automatically; without `--step` every call is treated as new, so two different `pipelinedoctor run` lines in one job never block each other. Repeating a finished run returns its recorded exit code without running the command. If another worker is still running it, `run` exits with code **75** and does nothing.
- **Retries are written down first.** Before a retry starts, its intent is saved; afterwards, its result. If the store can't be written, there is no retry.
- **Crashes stop rather than guess.** If an earlier worker crashed before the command started, the run goes ahead. If it crashed while the command (or a retry) may have been running, nobody knows what it already did: a step declared repeatable is run again, anything else is marked `needs_reconciliation` and `run` exits with **75** until a person checks. A retry that was only planned is not replayed.
- **Leases and fencing.** A worker holds a lease on its run, and every write checks a fencing token, so a worker whose lease was taken over can't change the record. A lease expiring is not treated as proof that a command didn't run. There's no exactly-once promise for arbitrary commands.
- **The store never changes the build's exit code.** If it can't be opened, the run still happens (just unrecorded), unless you asked for duplicate protection with `--operation-id`; then `run` exits with 75 rather than risk running twice.
- **Retention.** With a team policy, `retention.attempt_log_days` deletes attempt logs and records of finished runs older than that (only files PipelineDoctor recorded, only inside the runs folder), and `retention.retain_raw_logs: false` deletes this run's attempt logs once it is diagnosed.
- **Diagnosis cache.** `analyze --state-db FILE` reuses a finished diagnosis when nothing that could change it changed (log content, rules, knowledge base, team context and policy, repository commit, harness version, model). Timeouts and provider failures are never cached, and retry decisions are never reused.

Lifecycle states: `received → executing → completed`, or `executing → investigating → diagnosed / unknown / error → action_pending → executing → verifying → completed`, plus `failed`, `cancelled` and `needs_reconciliation`. `run --format json` shows `run_key` and `state`.

**JSON output** (`analyze` and `run`) includes `"schema_version": 2`. `analyze` prints one object for one log and a list for several logs.

> **Changed in this version:** `run` no longer retries unless `--allow-retry` is given, and `--log FILE` was replaced by `--log-dir DIR`. Add `--allow-retry` to keep the old behaviour for commands that are safe to repeat.

### Team context and policy

Optionally, a team can give PipelineDoctor notes about their setup and rules for what it may do, in a `.pipelinedoctor/` folder ([example](engineering-skills/examples/.pipelinedoctor)):

```
.pipelinedoctor/
  CONTEXT.md              architecture, build steps, who to escalate to (with a "Last reviewed: YYYY-MM-DD" line)
  policy.yaml             what PipelineDoctor may do (schema v1, below)
  runbooks/<name>.md      approved runbooks the AI agent can read
  services/<name>.md      notes for one service (used with --service)
  environments/<name>.md  notes for one environment (used with --environment)
```

```bash
pipelinedoctor lint --strict --context .pipelinedoctor                         # validate it
pipelinedoctor analyze build.log --context .pipelinedoctor --environment staging
# In a pull request job, read the policy from main so the PR cannot change its own rules:
pipelinedoctor run --context .pipelinedoctor --context-revision origin/main \
    --environment staging --step build --allow-retry -- mvn -B package
```

- **Only from a folder you name.** Nothing is picked up automatically. Without `--context` (or `PIPELINEDOCTOR_CONTEXT`), PipelineDoctor works exactly as before. Pass `--context` more than once for layers, outermost first (e.g. an org folder, then the repo's).
- **The policy decides, not the model.** `policy.yaml` sets the agent's budgets (`max_duration_seconds`, `max_tool_calls`, `max_llm_calls`), which tools it may use, whether logs may go to an external AI (`allow_external_llm`), and when `run` may retry (`retry.enabled`, `allowed_steps`, `denied_steps`, `max_attempts`, `max_elapsed_seconds`). These are checked before every model call, every tool call and every retry, and each refusal says why. The policy text never goes into a prompt.
- **Later layers can only tighten.** The first policy file grants permissions explicitly. Later folders and the `--service` / `--environment` scopes can only remove them: deny wins, allow lists intersect, budgets take the minimum. If the policy defines scopes, you must pick one explicitly, or retries and external AI are switched off.
- **Retries under a policy** need all three: the policy allows the step (`--step build`), a `retryable` rule matched, and `--allow-retry`.
- **Fails closed.** If a named folder is missing, or `policy.yaml` is invalid, a symlink or unreadable, retries and external AI are switched off. Diagnosis still runs, and the build's exit code is unchanged.
- **Safe reads.** Symlinks, paths outside the folder, binary files and files over 20 KB are refused. Context text is redacted (`redaction.env_vars` adds variables whose values are masked). Every file used is listed in the report with its path, scope, git revision and sha256.
- **Context is not proof.** The agent reads it through `get_context` / `get_runbook` to decide where to look; the log is the evidence.

`retention` settings are validated and recorded, but old run folders are not cleaned up yet (planned with the run-lifecycle work).

### Docker

```bash
docker build -t pipelinedoctor .
docker run --rm -v "$PWD/sample_logs:/logs" pipelinedoctor analyze /logs/docker_disk_full.log
```

## Configuration

| Setting | Flag | Environment variable | Default |
|---|---|---|---|
| Rules file | `--rules` | `PIPELINEDOCTOR_RULES` | bundled `pipelinedoctor/data/rules.yaml` |
| Knowledge base | `--kb` | `PIPELINEDOCTOR_KB` | bundled `pipelinedoctor/data/past_incidents.yaml` |
| LLM provider | – | `PIPELINEDOCTOR_LLM` (`ollama`, `anthropic`, `off`) | off (must be chosen explicitly) |
| Ollama model / host | – | `PIPELINEDOCTOR_OLLAMA_MODEL` / `OLLAMA_HOST` | `qwen2.5:3b` / `http://localhost:11434` |
| Anthropic key / model | – | `ANTHROPIC_API_KEY` / `PIPELINEDOCTOR_MODEL` | not set / `claude-haiku-5-5` |
| LLM timeout (seconds) | – | `PIPELINEDOCTOR_LLM_TIMEOUT` | 300 for Ollama, 60 for Anthropic |
| Disable LLM | `--no-llm` (always wins) | – | off |
| Extra values to redact | – | `PIPELINEDOCTOR_REDACT_ENV` (comma-separated env var names) | none |
| Allow retries (`run`) | `--allow-retry` | – | off |
| Retries / backoff / retry time limit (`run`) | `--max-retries` / `--backoff` / `--max-retry-time` | – | 2 / 5 s / 600 s |
| Attempt timeout (`run`) | `--timeout` (0 = none) | – | 3600 s |
| Attempt logs (`run`) | `--log-dir` | – | new `.pipelinedoctor/runs/<id>/` |
| Team context folders | `--context` (repeatable) | `PIPELINEDOCTOR_CONTEXT` (path-separator list) | none (generic mode) |
| Read context from a git revision | `--context-revision` | `PIPELINEDOCTOR_CONTEXT_REVISION` | working tree |
| Service / environment scope | `--service` / `--environment` | `PIPELINEDOCTOR_SERVICE` / `PIPELINEDOCTOR_ENVIRONMENT` | none |
| Pipeline step name (`run`) | `--step` | `PIPELINEDOCTOR_STEP` | none |
| Repository for the agent's repo tools | `--repo` / `--commit` / `--base` | `PIPELINEDOCTOR_REPO` / `PIPELINEDOCTOR_COMMIT` / `PIPELINEDOCTOR_BASE` | none / `HEAD` / the commit's parent |
| Deadline for one AI investigation (seconds) | – | `PIPELINEDOCTOR_AGENT_TIMEOUT` | 900 |
| State store (`run`; cache for `analyze`) | `--state-db` / `--no-state` | `PIPELINEDOCTOR_STATE_DB` | `.pipelinedoctor/state.db` for `run`; none for `analyze` |
| Operation ID (`run`) | `--operation-id` | – | in GitHub Actions with `--step`: run/job/step/command; otherwise a new ID each time |

### Adding a rule

```yaml
- id: MY_NEW_FAILURE
  category: Dependencies
  severity: medium
  priority: 60
  retryable: false        # true only for temporary failures that pass on a re-run
  patterns:
    - "some error text from the log"
  cause: Plain-English explanation of why this happens.
  fix_hints:
    - First thing to try.
    - Second thing to try.
```

Rules and incidents are validated on load with the same checks as `pipelinedoctor lint` (required fields, types, unique ids, valid non-empty regex, real `true`/`false` for `retryable`), so a bad file fails fast with a clear message instead of being silently coerced. A file passed with `--kb` or `PIPELINEDOCTOR_KB` must exist; flags win over environment variables.

## Teach it from your fixes

When a diagnosis was wrong (or right), record it. Once a second person confirms it, it can become a new incident in your team's knowledge base, so the next similar failure finds it.

```bash
pipelinedoctor analyze build.log --format json > diagnosis.json
pipelinedoctor feedback add --diagnosis diagnosis.json --verdict incorrect \
    --cause "The asset store token expired." --fix "Rotated the token." --source OPS-12 --reporter asha
pipelinedoctor feedback verify 1 --reviewer ravi                      # someone other than the reporter
pipelinedoctor feedback promote 1 --approver meena --kb team-incidents.yaml
pipelinedoctor analyze next.log --kb team-incidents.yaml              # now uses it
```

- **Nothing changes on its own.** Feedback starts `unverified`. Only a different person can verify it, only verified feedback can be promoted, and the approver can't be the reporter. Rules and policy are never changed by feedback or by the model.
- **Conflicts wait.** If two people disagree about the same diagnosis (correct vs incorrect, or different causes), promotion is blocked until one side is rejected. `feedback list` marks them `CONFLICT`.
- **Stale feedback is flagged.** Feedback given under different team context (pass `--context`) or an older harness is `STALE`, and promoting it needs `--accept-stale`.
- **Promotion is careful with your file.** It only appends to your own knowledge base (never the bundled one), keeps your comments, checks the result is valid before writing, writes it all at once, and skips a fix that's already there. Each promoted incident records who reported, verified and approved it, and the source.
- Feedback lives in the state store (`.pipelinedoctor/state.db`). Text is redacted before it's saved.

## Use it in your pipeline

### Diagnose a failed GitHub Actions run

```bash
GITHUB_TOKEN=... pipelinedoctor analyze-run --repo owner/name --run-id 123456 --github-summary [--comment]
```

To run it automatically, copy [examples/diagnose-failed-runs.yml](examples/diagnose-failed-runs.yml) into your repository. When your `CI` workflow fails, it calls the reusable workflow [`pipelinedoctor-diagnose.yml`](.github/workflows/pipelinedoctor-diagnose.yml).

- **It only reads.** It fetches the run, its failed jobs and their logs through the GitHub API. It never checks out or runs the code being diagnosed, so it's safe in a privileged `workflow_run` job, even for fork PRs.
- **Token permissions:** `actions: read`, plus `pull-requests: write` only for `--comment`. The token comes from `GITHUB_TOKEN` or `GH_TOKEN`, never a flag.
- **Compares with the last good run.** The agent's `compare_runs` tool looks at the same job in the last earlier successful run of the same workflow, branch and event, and lists the error lines that are new. If there is no such run, it says so.
- **Job summary by default; PR comment opt-in.** With `--comment` there is one comment per pull request and workflow. A hidden marker finds it again, so reruns update it instead of adding another. A create whose response was lost is checked on GitHub before anything is posted again. Comments by other users are never edited. Mentions, images and raw HTML in the report are neutralised.
- **Pushes and fork PRs have no pull request in your repository**, so the comment is skipped there and the job summary still has the report.
- **Its exit code is about itself:** 0 when it diagnosed the run, 3 when it couldn't read it. Your CI keeps its own red status.
- **Limits:** requests time out after 30 s and the whole fetch after 5 minutes. JSON responses are capped at 5 MB and logs at 20 MB. Pagination is followed on the API host only, and log downloads follow GitHub's redirect without sending the token. Rate limits are reported, not retried.

- **Jenkins:** see the [`Jenkinsfile`](Jenkinsfile). It lints the rule files (`pipelinedoctor lint --strict`), runs the tests, diagnoses sample logs and publishes JUnit XML results. In your own pipeline, add `pipelinedoctor analyze build.log --format junit > diagnosis.xml` in a `post { failure { ... } }` block and publish it with the `junit` step.
- **GitHub Actions:** see [`examples/github-actions-diagnose-on-failure.yml`](examples/github-actions-diagnose-on-failure.yml). The build runs through `pipelinedoctor run --allow-retry`, so network blips are retried and any other failure is diagnosed in the job summary.

## Project structure

```
pipelinedoctor/
  cli.py            command-line interface and exit codes
  agents.py         LangGraph workflow (analyzer -> matcher -> retriever -> advisor/agent -> reporter)
  investigator.py   the AI agent: prompt, action parsing and read-only tools
  runner.py         self-healing `run` command (retry transient failures with backoff)
  context.py        team context: trusted folders or git revision, safe reads, provenance
  policy.py         team policy schema v1: validation, layering, refusals
  repo.py           read-only repository view at one commit (repo tools)
  store.py          local SQLite state store: runs, attempts, operations, cache, retention
  lifecycle.py      run ledger: duplicates, crash recovery, retry intents
  github.py         read-mostly GitHub REST client (runs, jobs, logs, comments)
  ghrun.py          analyze-run: failed jobs, compare_runs, idempotent report publication
  feedback.py       engineer feedback, two-person verification, promotion into a knowledge base
  log_reader.py     robust log reading and error-line extraction
  rules_engine.py   YAML rule loading, validation and matching
  knowledge.py      TF-IDF retrieval over past incidents
  llm.py            LLM providers (Ollama, Anthropic), prompts and output validation
  report.py         text / JSON / JUnit XML / Markdown output
  linter.py         YAML config linter (CI gate)
  data/             rules.yaml and past_incidents.yaml
scripts/            diagnose.sh (Linux/WSL2), diagnose.ps1 (Windows), flaky_build.py (self-healing demo)
examples/           how to plug PipelineDoctor into your own GitHub Actions pipeline
sample_logs/        realistic failed logs for demos and tests
tests/              unit, CLI, XML and stress tests
Jenkinsfile         Jenkins pipeline: lint -> test -> smoke test -> JUnit results
```

## Design decisions

- **Rules before AI.** Known failures are answered deterministically, instantly and for free. The LLM is only used for genuinely new patterns, and its certainty is capped at `medium` so it never outranks a rule match.
- **Evidence, not percentages.** Results carry a certainty label (`high`, `medium`, `low`, `none`) based on how much evidence was cited, because a made-up "80%" looks like a measured probability and isn't.
- **Agent tools are read-only; actions are rule-driven.** The investigator can search and read, but cannot change anything. Retrying needs a `retryable: true` rule **and** an explicit `--allow-retry` from the user, never a model guess, so a hallucination can't trigger an action.
- **Policy outside the model.** Team rules are parsed by plain code and enforced where actions happen (tool dispatch, model calls, retries). The model only sees which tools it may call, so a prompt injection in a log can't grant itself permissions.
- **Bounded agent loop.** At most 6 tool calls (or the team policy's limit) and one deadline for the whole investigation; then the agent must answer. Two unusable replies fall back to a single direct question, if there is time left. Ollama's JSON mode keeps small local models on the expected format.
- **Validate AI output.** The LLM must return JSON; the reply is parsed, type-checked and clipped. A malformed or failed reply degrades to "unknown" instead of crashing the pipeline.
- **No vector database.** With tens of incidents, TF-IDF in plain Python is fast enough and keeps the tool dependency-light. Swapping in embeddings + a vector store (e.g. ChromaDB) is a contained change in `knowledge.py`.
- **Helpful errors.** Every failure message includes a fix hint (missing file, bad YAML, invalid regex).
- **Lint the knowledge, not just the code.** Rules are data, so a typo in a regex can silently break detection. The linter catches it in CI before it is merged.

## Roadmap

- Embedding-based retrieval with ChromaDB for larger incident histories
- Learn new incidents automatically from resolved failures
- Post diagnoses as pull-request comments
- An MCP server so AI assistants can call PipelineDoctor as a tool
- More safe self-healing actions (e.g. clean the workspace and retry on "No space left on device")

## License

MIT
