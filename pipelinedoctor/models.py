"""Data classes shared across the project."""

from dataclasses import asdict, dataclass, field
from typing import List, Optional


@dataclass
class Rule:
    """One known failure pattern loaded from rules.yaml."""

    id: str
    category: str
    severity: str
    priority: int
    patterns: List[str]
    cause: str
    fix_hints: List[str]
    retryable: bool = False  # transient failure: safe for `pipelinedoctor run` to retry automatically


@dataclass
class RuleMatch:
    """A rule that matched the log, with the evidence lines."""

    rule: Rule
    evidence: List[str]
    score: int
    evidence_lines: List[int] = field(default_factory=list)  # 1-based line numbers of the evidence
    last_line: int = 0  # last line where this rule matched
    superseded: bool = False  # a transient error that a later, different error came after


@dataclass
class Incident:
    """A past incident from the knowledge base."""

    id: str
    title: str
    symptoms: str
    root_cause: str
    fix: str
    tags: List[str] = field(default_factory=list)


@dataclass
class Diagnosis:
    """Final result returned to the user."""

    log_file: str
    status: str  # "diagnosed" or "unknown"
    category: str
    severity: str
    rule_id: Optional[str]
    cause: str
    fix_hints: List[str]
    evidence: List[str]
    certainty: str  # "high", "medium", "low" or "none": a label from the evidence, not a probability
    source: str  # "rules", "agent", "llm" or "none"
    similar_incidents: List[dict] = field(default_factory=list)
    other_matches: List[str] = field(default_factory=list)
    llm: str = ""  # e.g. "ollama:qwen2.5:3b" when an LLM produced the diagnosis
    agent_trace: List[dict] = field(default_factory=list)  # the investigator's steps
    evidence_lines: List[int] = field(default_factory=list)  # line numbers of the evidence, when known
    notes: List[str] = field(default_factory=list)  # caveats: competing matches, truncated input
    context: List[dict] = field(default_factory=list)  # team context/policy files used: path, scope, revision, sha256
    alternatives: List[str] = field(default_factory=list)  # other possible causes (AI diagnoses)
    missing_evidence: List[str] = field(default_factory=list)  # what would confirm or rule out the cause
    evidence_refs: List[dict] = field(default_factory=list)  # cited evidence: id, source, lines, sha256
    investigation: dict = field(default_factory=dict)  # outcome, counts, duration, deadline

    def to_dict(self) -> dict:
        return asdict(self)
