---
name: pipeline-product-readiness
description: Plan and review product evolution, GitHub-native integration, adoption, feedback, operational maturity and release evidence without premature complexity.
---

# Pipeline Product Readiness

## Load first
Read PRODUCT_BRIEF.md, AGENTS.md and repository README. Identify user job, current baseline and the smallest release slice. Use bundled architecture-review for cross-module changes and adversarial-review before push.

## Workflow
1. Start from user workflow: failed job -> actionable report in existing CI -> engineer validates or corrects -> verified resolution becomes knowledge. Optimize time to correct diagnosis, not autonomous activity or model call count.
2. Prefer local CLI/reusable GitHub workflow and read-only provider adapter before hosted service. Scope tokens, fetch exact run/job, handle pagination/rate limits/log extraction safely, compare only comparable runs, and degrade if evidence is unavailable.
3. Separate event deduplication, investigation reuse, and report publication idempotency. Use stable identities and markers; update rather than duplicate; reconcile ambiguous writes. Never grant PR contents permissions or execute untrusted code in privileged reporter.
4. Capture verified feedback with source, reviewer, time, context version; keep unverified guesses separate. No self-modifying rules or policy. Track adoption, correction rate, abstention, repeated failure clusters, actual recovery and saved engineering minutes.
5. Evaluate onboarding, support, documentation, uninstall, data retention, redaction, operational metrics and packaging. Pilot across three distinct environments before claiming production readiness. Document known gaps and target misses.
6. Reject dashboard, vector DB, multi-agent runtime, Kubernetes, SaaS, autonomous infra fixes unless measured user need justifies them. Reuse existing seams and keep scope incremental.

## Output / gate
One product slice with user value, explicit non-goals, integration contract, rollout/rollback, validation and acceptance criteria. No production-grade claim until AGENTS.md release gates are evidenced.
