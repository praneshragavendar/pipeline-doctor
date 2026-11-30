# PipelineDoctor: from side project to dependable product

**Audience:** a fresher or engineer joining the project. **Baseline:** main commit `614be82cfa974737070a8ffc1b9631af11f5611d`, reviewed November 29, 2026. The repository's workflow run on November 27 was green. Findings are from static review; independent subagent and local integration validation were not performed.

## What are we building?

When a CI pipeline fails, engineers spend time reading logs, finding the responsible change, and deciding what to do. PipelineDoctor should shorten the time from failure to a correct, actionable explanation, without making the pipeline less safe.

Today it is a Python CLI: give it a failed log, or wrap a command with `pipelinedoctor run`. It scans YAML regex rules, retrieves similar incidents using TF-IDF, and optionally uses an Ollama or Anthropic model to inspect unknown failures. It retries commands if the winning rule is marked retryable. Reports can be text, JSON, Markdown or JUnit XML (the runner supports text, JSON and Markdown). It is not yet a CI monitoring service or a general infrastructure agent.

## What needs improvement today?

| Problem | Simple explanation | What good looks like |
|---|---|---|
| Wrong root cause | A log may contain a recovered network error and a later compilation error. The highest-priority regex can win even when unrelated to the actual failure. | Analyze the failed step and distinguish primary errors from consequences. |
| Unsafe retry | Repeating a command can duplicate a deployment or database write. A temporary network error does not make the entire command safe. | Explicitly authorize retry-safe steps; never retry an uncertain side effect. |
| Lost evidence | Each retry overwrites the previous attempt's log; a crashed process has no durable history. | Keep separate attempt logs and a durable record of what happened. |
| Diagnosis can fail | A diagnostic exception can obscure the original command's exit code. A hanging command or tool can consume unlimited time. | Preserve the build result and independently report diagnostic errors; enforce deadlines. |
| Secret exposure | Logs can contain passwords, tokens or internal URLs; AI prompts and reports lack a unified redaction stage. | Redact before external calls and report publication. External AI is explicit opt-in. |
| Misleading confidence | 80%/90% is assigned from match count, not measured accuracy. | Show evidence, uncertainty and measured accuracy on independent examples. |
| Generic advice | A GCP database failure needs different investigation from a local Docker database failure. | Understand each team's environment, runbooks and recent changes. |
| Integration friction | Engineers must supply a log or change build commands. | Analyze a failed GitHub Actions job directly, without wrapping the build. |

These are engineering risks, not evidence that incidents have already happened in production.

## Where should the product go?

**Stage 1: reliable diagnosis.** Fix the safety and output contracts, preserve evidence, and measure correctness. Keep the local CLI useful.

**Stage 2: context-aware diagnosis.** Understand the repository, failing step, commit diff, previous good run and team-specific infrastructure. Give evidence-backed hypotheses rather than a generic error description.

**Stage 3: GitHub-native workflow.** Automatically diagnose failed jobs and publish a concise report where engineers already work. Start with read-only log collection and a narrowly scoped reporting permission. Jenkins/Azure can come later.

**Stage 4: organizational memory.** Record verified engineer resolutions, cluster repeat failures and recommend preventive work. Do not automatically promote an AI guess into a trusted incident or retry rule.

**Later:** human-approved patches or explicitly authorized recovery operations. Do not build autonomous production remediation before proving safety. A dashboard, vector database, multiple agents, Kubernetes or a hosted SaaS are not prerequisites.

## How a team teaches PipelineDoctor about its system

A proposed `.pipelinedoctor/CONTEXT.md` describes architecture, dependency relationships, deployment conventions, owners and runbooks. It is optional: missing context should not break generic diagnosis. `.pipelinedoctor/policy.yaml` separately specifies enforceable permissions, data handling, budgets and retry permissions. Context cannot grant permissions. Load policy and authoritative context from an approved revision, not a potentially malicious PR. The failed commit's files are evidence only. Record provenance and versions; never store secrets in these files.

Example: a team says its order service runs on GCP managed instance groups, uses PostgreSQL and RabbitMQ, and migrations run before deployments. Now a connection failure can be investigated against the right services and runbooks. The agent still needs evidence; context is not proof of a cause.

## What happens after a failure?

Capture the failed step and exit code → redact and normalize evidence → resolve team context → generate hypotheses → investigate relevant files/logs/run history → verify evidence and report uncertainty → evaluate deterministic recovery policy → if explicitly safe, retry and verify outcome → record result. Diagnosis and remediation are separate outcomes.

A repeated webhook should not start duplicate investigations. A repeated diagnostic run should reuse an appropriate completed result. A repeated recovery action must not duplicate external effects. These are three different problems. A database lock helps coordinate workers, but cannot guarantee exactly-once writes to an external service. If an operation may have completed before a crash and its state cannot be checked, stop for human review.

## How do we make PipelineDoctor dependable in production?

| Milestone | Completion evidence |
|---|---|
| M1: safe core | Strict config; retry opt-in; original exit code preserved; machine output valid; no secrets in outbound prompts; attempt evidence retained; deadline tests. |
| M2: context + harness | Trusted optional context, enforced policy, repo/diff tools, evidence references, bounded investigation and honest unknown results. |
| M3: GitHub workflow | Failed job fetched and diagnosed; duplicate events produce one result; stable report updates; least privilege; real pilot. |
| M4: reliability proof | Held-out labeled examples, adversarial tests, reproducible cost/latency measurements and three distinct pilot environments. |

Suggested release gates: >=85% correct primary root-cause identification on a held-out set of 200+ diverse labeled failures; <=5% false positive classifications on defined negative/ambiguous cases; report coverage and abstention separately; P95 <2s for rule-only diagnosis on a specified log-size class and <90s for bounded AI diagnosis; zero unsafe retries, leaked test secrets or duplicate recovery side effects in the corresponding test suites; preserve original exit code in all failure-injection cases. These are proposed targets, not measured performance or guarantees. Adjust targets transparently after a baseline, not to hide failures.

**North star:** time to correct diagnosis and engineering minutes saved, not number of LLM calls or autonomous actions. Track incorrect diagnoses, abstention, recovery success, false retries and feedback. A team must trust the product before it will let it act.

## What should I do first?

Start with the safe-core backlog in `AGENTS.md`. Reproduce each defect with a test before fixing it. Do not start with UI or new cloud integrations. Keep changes small, run the tests, and challenge each proposed implementation using adversarial review and deslop.

Source: https://github.com/praneshragavendar/pipeline-doctor (see `runner.py`, `rules_engine.py`, `agents.py`, `investigator.py`, `llm.py`, `log_reader.py`, `cli.py`, `tests/`, and `.github/workflows/ci.yml`).
