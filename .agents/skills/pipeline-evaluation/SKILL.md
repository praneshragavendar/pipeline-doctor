---
name: pipeline-evaluation
description: Evaluate diagnosis accuracy, evidence quality, abstention, retry safety, context benefit, latency and regression coverage using reproducible datasets.
---

# Pipeline Evaluation

## Load first
Read AGENTS.md and relevant tests. Identify intended behavior and baseline commit. Distinguish unit tests, integration tests, live smoke, and empirical model evaluation.

## Workflow
1. Add a failing regression test before a fix. Use real sanitized/authorized logs where available and explicitly labeled synthetic cases. Include negative and ambiguous samples, multiple errors, noisy logs and non-English/encoding cases as relevant.
2. Label primary cause, acceptable alternatives, evidence ranges, confirmed fix (if known), action safety, and uncertainty. Record provenance/consent; do not invent ground truth. Split by repo and failure family; keep held-out examples independent of rule tuning.
3. Compare rule-only, LLM baseline and context-aware mode on the same cases; report both paired accuracy and incremental latency/cost. Avoid tuning to held-out set. Evaluate evidence correctness and fix usefulness separately from category match.
4. Metrics: primary cause accuracy (include abstentions in eligible denominator), coverage, abstention, false positive rate on negatives, unsafe action rate, secret leakage on seeded fixtures, exit-code preservation, P50/P95 latency with hardware and log-size class, timeout rate, token and cost when available. Include denominators and version metadata; no fake data.
5. Use fake providers and clocks for deterministic CI. Run real providers only with authorization; record model versions and repeated-run variability. Test packaging and OS matrix. Preserve failure artifacts only after redaction.

## Release targets (proposed, not measured)
200+ diverse held-out labeled cases, >=85% primary cause accuracy, <=5% false positives on defined negatives; P95 <2s rule-only on specified size class and <90s AI; zero unsafe retries, seeded secret leakage, duplicate effects in defined suites; all applicable exit-code preservation tests pass. Report coverage and misses. Do not lower targets silently.

## Output / gate
Baseline vs candidate table, denominator, data provenance, commands, exact results, failing examples and blockers. A green CI suite is not proof of accuracy or safety in the wild.
