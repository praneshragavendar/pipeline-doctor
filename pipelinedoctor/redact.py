"""Secret redaction: the one place secrets are masked before anything leaves the tool.

The log is redacted right after it is read, so every later step (rule evidence, incident search,
LLM prompts, agent tools, reports, job summaries) only ever sees the masked text.

This masks common credential formats; it cannot promise to catch every secret. Values of
environment variables listed in PIPELINEDOCTOR_REDACT_ENV (comma-separated names) are masked too,
e.g. PIPELINEDOCTOR_REDACT_ENV=DB_PASSWORD,DEPLOY_TOKEN, and so are those listed in the team
policy's redaction.env_vars.
"""

import os
import re
from typing import Iterable, List, Pattern, Tuple

MASK = "[REDACTED]"

# (pattern, replacement). Replacements keep the harmless part of the line readable.
_PATTERNS: List[Tuple[Pattern, str]] = [
    # Private key blocks (multi-line)
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.DOTALL),
     "[REDACTED PRIVATE KEY]"),
    # Credentials inside URLs: scheme://user:password@host or scheme://token@host
    (re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://[^/\s:@]+:)[^/\s@]+@"), r"\1" + MASK + "@"),
    (re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)(gh[pousr]_|github_pat_|glpat-)[^/\s@]+@"), r"\1" + MASK + "@"),
    # Authorization headers
    (re.compile(r"(?i)\b(authorization\s*[:=]\s*[\"']?(?:bearer|basic|token)\s+)[^\s\"']+"), r"\1" + MASK),
    # Well-known token formats
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), MASK),  # AWS access key id
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})\b"), MASK),  # GitHub
    (re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}\b"), MASK),  # GitLab
    (re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}\b"), MASK),  # Slack
    (re.compile(r"\bsk-(?:ant-)?[A-Za-z0-9_-]{20,}\b"), MASK),  # Anthropic / OpenAI style keys
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"), MASK),  # JWT
    # key=value / key: value where the key name says it's a secret
    (re.compile(r"(?i)\b([\w.-]*(?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key)"
                r"[\w.-]*\s*[=:]\s*)([\"']?)[^\s\"']{3,}\2"), r"\1" + MASK),
]

_MIN_ENV_VALUE_LENGTH = 6  # don't mask short values like "1" or "true" everywhere

# Extra env var names from the team policy (redaction.env_vars); set once the policy is loaded.
_policy_env_names: Tuple[str, ...] = ()


def set_policy_env_names(names: Iterable[str]) -> None:
    global _policy_env_names
    _policy_env_names = tuple(sorted(names))


def _env_values() -> List[str]:
    names = [n.strip() for n in os.environ.get("PIPELINEDOCTOR_REDACT_ENV", "").split(",") if n.strip()]
    names += list(_policy_env_names)
    values = [os.environ.get(name, "") for name in names]
    return sorted((v for v in values if len(v) >= _MIN_ENV_VALUE_LENGTH), key=len, reverse=True)


def redact(text: str) -> str:
    """Return `text` with known secret formats and listed env-var values replaced by [REDACTED]."""
    for value in _env_values():
        text = text.replace(value, MASK)
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text
