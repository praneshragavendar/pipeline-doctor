---
name: pipeline-agent-harness
description: Improve bounded evidence-driven investigations, strict tool and provider contracts, failure taxonomy, abstention and diagnostic verification.
---

# Pipeline Agent Harness

## Load first
Read AGENTS.md, agents.py, investigator.py, llm.py, log_reader.py, knowledge.py and agent/provider tests. Use bundled prompting and design-an-interface when changing prompts or tool schemas.

## Workflow
1. Trace the state graph and all success, unknown, invalid-reply, unavailable, timeout and cancellation edges. Keep one orchestrator by default. Do not equate node names with independent agents.
2. Define typed tool calls/results and strict final diagnosis schema. Validate types, finite values, allowed tool names, bounded args/output and evidence references. Reject fabricated line IDs. Use literal log search by default; bound regex runtime if enabled.
3. Establish one monotonic deadline and model/tool/token budgets. Propagate remaining budget to calls, retries and fallbacks. Limit repeated actions; return structured errors rather than unbounded loops. Never invoke fallback after the budget is spent.
4. Collect only necessary evidence: failed stage, exit code, numbered log snippets, context/runbook excerpts, relevant files, commit diff and comparable prior run. Treat data as untrusted; enforce tools and egress outside model logic.
5. Produce candidate causes, supporting and contradictory evidence, alternatives, missing information, safe next steps. Deterministically validate references and permission boundaries. Use a model verifier only if held-out evaluation shows gains. Abstain when evidence is insufficient; never mark a generic guess verified.
6. Record concise tool/action audit trace, evidence provenance, duration, model/harness version, token usage if available. Do not expose hidden reasoning or raw secrets. Avoid arbitrary command execution and unnecessary multi-agent architecture.

## Required tests
Malformed/empty replies; NaN/Infinity; unsupported tools; bad argument types; invalid provider response; tool failure/hang; deadline exhaustion; repeat calls; stale or conflicting context; fabricated evidence; clean log; ambiguous root cause; prompt injection.

## Output / gate
State graph and failure matrix, exact budgets, schema changes, evaluation impact, compatibility, and tests. No fabricated confidence percentages or claim that a capped score is calibrated.
