"""Team policy (schema v1): what PipelineDoctor is allowed to do, decided by people, never by a model.

A policy file is `.pipelinedoctor/policy.yaml` inside a trusted context folder (see context.py).

    version: 1
    investigation: {max_duration_seconds, max_tool_calls, max_llm_calls, allowed_tools, allow_external_llm}
    execution:     {mode: diagnose_only}
    retry:         {enabled, require_repeatable, allowed_steps, denied_steps, max_attempts, max_elapsed_seconds}
    retention:     {attempt_log_days, retain_raw_logs}
    redaction:     {env_vars}
    scopes:        {services: {<name>: <sections>}, environments: {<name>: <sections>}}

Layering (org folder -> repo folder -> service scope -> environment scope -> command-line flags):
the first policy file grants permissions explicitly; everything after it can only tighten them.
Deny wins, allow lists intersect, budgets take the minimum, and every ignored grant is explained.

The same checks run in `pipelinedoctor lint` and at runtime, and policy text is never put into a
model prompt: the model only ever sees which tools it may call.
"""

import re
from dataclasses import dataclass, replace
from typing import Any, Callable, Dict, FrozenSet, List, Optional, Tuple

from pipelinedoctor.linter import LintIssue

POLICY_VERSION = 1
KNOWN_TOOLS = ("search_log", "read_lines", "search_incidents", "get_context", "get_runbook",
               "read_repo_file", "get_commit_diff", "get_pipeline_config", "compare_runs")
NAME_FORMAT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")  # step, service and environment names
ENV_VAR_FORMAT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
SCOPE_KINDS = {"services": "--service", "environments": "--environment"}


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _names(pattern: re.Pattern) -> Callable[[Any], Optional[str]]:
    def check(v: Any) -> Optional[str]:
        if not isinstance(v, list) or not all(isinstance(x, str) and pattern.match(x) for x in v):
            return "must be a list of names (letters, digits, '-', '_', '.')"
        return None
    return check


def _tools(v: Any) -> Optional[str]:
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
        return "must be a list of tool names"
    unknown = sorted(set(v) - set(KNOWN_TOOLS))
    return f"has unknown tool(s): {', '.join(unknown)}" if unknown else None


CHECKS: Dict[str, Callable[[Any], Optional[str]]] = {
    "bool": lambda v: None if isinstance(v, bool) else "must be true or false (without quotes)",
    "count": lambda v: None if _is_int(v) and v >= 0 else "must be a whole number, 0 or more",
    "positive": lambda v: None if _is_int(v) and v >= 1 else "must be a whole number, 1 or more",
    "seconds": lambda v: None if (_is_int(v) or isinstance(v, float)) and v > 0 else "must be a number of seconds above 0",
    "tools": _tools,
    "names": _names(NAME_FORMAT),
    "env_names": _names(ENV_VAR_FORMAT),
    "mode": lambda v: None if v == "diagnose_only" else "must be 'diagnose_only' (the only mode in policy v1)",
}

# (section, key) -> (TeamPolicy field, how a later layer combines with an earlier one, value check)
FIELDS: Dict[Tuple[str, str], Tuple[Optional[str], str, str]] = {
    ("investigation", "max_duration_seconds"): ("max_duration_seconds", "min", "seconds"),
    ("investigation", "max_tool_calls"): ("max_tool_calls", "min", "count"),
    ("investigation", "max_llm_calls"): ("max_llm_calls", "min", "count"),
    ("investigation", "allowed_tools"): ("allowed_tools", "intersect", "tools"),
    ("investigation", "allow_external_llm"): ("allow_external_llm", "and", "bool"),
    ("execution", "mode"): (None, "fixed", "mode"),
    ("retry", "enabled"): ("retry_enabled", "and", "bool"),
    ("retry", "require_repeatable"): ("require_repeatable", "or", "bool"),
    ("retry", "allowed_steps"): ("allowed_steps", "intersect", "names"),
    ("retry", "denied_steps"): ("denied_steps", "union", "names"),
    ("retry", "max_attempts"): ("max_attempts", "min", "positive"),
    ("retry", "max_elapsed_seconds"): ("max_retry_seconds", "min", "seconds"),
    ("retention", "attempt_log_days"): ("attempt_log_days", "min", "positive"),
    ("retention", "retain_raw_logs"): ("retain_raw_logs", "and", "bool"),
    ("redaction", "env_vars"): ("redact_env", "union", "env_names"),
}
SECTIONS = sorted({section for section, _ in FIELDS})


class PolicyError(Exception):
    """A policy file is invalid. Callers fail closed: no retries and no external AI."""


@dataclass(frozen=True)
class TeamPolicy:
    """The effective policy after all layers and scopes are combined."""

    source: str = "generic"  # "generic" (no policy file), "policy", or "locked" (policy broken: fail closed)
    max_duration_seconds: Optional[float] = None  # None = no extra limit beyond the built-in ones
    max_tool_calls: Optional[int] = None
    max_llm_calls: Optional[int] = None
    allowed_tools: FrozenSet[str] = frozenset(KNOWN_TOOLS)
    allow_external_llm: bool = True  # generic mode: PIPELINEDOCTOR_LLM opt-in decides
    retry_enabled: bool = True  # generic mode: --allow-retry decides
    require_repeatable: bool = True
    allowed_steps: Optional[FrozenSet[str]] = None  # None = any step (generic mode only)
    denied_steps: FrozenSet[str] = frozenset()
    max_attempts: Optional[int] = None
    max_retry_seconds: Optional[float] = None
    attempt_log_days: Optional[int] = None  # validated and recorded; cleanup arrives with the run lifecycle work
    retain_raw_logs: bool = True
    redact_env: FrozenSet[str] = frozenset()
    notes: Tuple[str, ...] = ()

    @classmethod
    def locked(cls, reason: str) -> "TeamPolicy":
        return replace(NOTHING_GRANTED, source="locked",
                       notes=(f"{reason}. Retries and external AI are off until the policy is fixed "
                              "(check it with `pipelinedoctor lint --context <folder>`).",))

    def retry_refusal(self, step: Optional[str], declared_repeatable: bool) -> Optional[str]:
        """None if a retry is allowed, otherwise the reason it is not."""
        if self.source == "generic":
            if declared_repeatable:
                return None
            return "retries are off for this command; pass --allow-retry only if it is safe to run more than once"
        if self.source == "locked":
            return "the team policy could not be loaded, so retries are off (fail closed)"
        if not self.retry_enabled:
            return "the team policy does not allow retries here (retry.enabled is false or not set, or a scope turned it off)"
        if not step:
            return "the team policy only allows retries for named steps; pass --step <name>"
        if step in self.denied_steps:
            return f"step '{step}' is in the policy's retry.denied_steps"
        if self.allowed_steps is not None and step not in self.allowed_steps:
            return f"step '{step}' is not in the policy's retry.allowed_steps"
        if self.require_repeatable and not declared_repeatable:
            return "the policy allows retrying this step, but the command must also be declared repeatable with --allow-retry"
        return None

    def tool_refusal(self, tool: str) -> Optional[str]:
        if tool in self.allowed_tools:
            return None
        return f"tool '{tool}' is not allowed by the team policy (investigation.allowed_tools)"

    def egress_refusal(self, provider: Optional[str]) -> Optional[str]:
        """None if logs may be sent to this LLM provider. Only 'anthropic' leaves the machine."""
        if provider != "anthropic" or self.allow_external_llm:
            return None
        return ("the team policy blocks sending logs to an external AI (investigation.allow_external_llm); "
                "use a local model with PIPELINEDOCTOR_LLM=ollama")


GENERIC = TeamPolicy()
# Where the first policy file starts: nothing that changes things or sends data out is granted.
NOTHING_GRANTED = replace(GENERIC, source="policy", allow_external_llm=False, retry_enabled=False,
                          allowed_steps=frozenset())


def check_policy_data(data: Any, path: str) -> List[LintIssue]:
    """Validate parsed policy data. Shared by `lint` and the runtime loader."""
    issues: List[LintIssue] = []

    def error(where: str, message: str, hint: str) -> None:
        issues.append(LintIssue(path, where, "error", message, hint))

    if not isinstance(data, dict):
        error("-", "top level must be a mapping", "start the file with 'version: 1'")
        return issues
    version = data.get("version")
    if version is None:
        error("version", "missing 'version'", "add 'version: 1' at the top")
    elif not _is_int(version) or version != POLICY_VERSION:
        error("version", f"version {version!r} is not supported", f"use 'version: {POLICY_VERSION}'")
    for key in data:
        if key not in ("version", "scopes") and key not in SECTIONS:
            error(str(key), f"unknown section '{key}'", f"use only: version, {', '.join(SECTIONS)}, scopes")
    _check_sections(data, "", error)

    scopes = data.get("scopes")
    if scopes is None:
        return issues
    if not isinstance(scopes, dict):
        error("scopes", "'scopes' must be a mapping", "write 'scopes:' then 'services:' or 'environments:'")
        return issues
    for kind, entries in scopes.items():
        if kind not in SCOPE_KINDS:
            error(f"scopes.{kind}", f"unknown scope kind '{kind}'", "use 'services' or 'environments'")
            continue
        if not isinstance(entries, dict):
            error(f"scopes.{kind}", f"'scopes.{kind}' must map names to settings", "e.g. 'orders: {retry: {...}}'")
            continue
        for name, overlay in entries.items():
            where = f"scopes.{kind}.{name}"
            if not isinstance(name, str) or not NAME_FORMAT.match(name):
                error(where, f"scope name {name!r} is not a plain name", "use letters, digits, '-', '_' or '.'")
            if not isinstance(overlay, dict):
                error(where, f"'{where}' must be a mapping of sections", "e.g. '{retry: {enabled: false}}'")
                continue
            for key in overlay:
                if key not in SECTIONS:
                    error(f"{where}.{key}", f"'{key}' is not allowed in a scope", f"use only: {', '.join(SECTIONS)}")
            _check_sections(overlay, f"{where}.", error)
    return issues


def _check_sections(block: dict, prefix: str, error: Callable[[str, str, str], None]) -> None:
    for section in SECTIONS:
        if section not in block:
            continue
        values = block[section]
        if not isinstance(values, dict):
            error(prefix + section, f"'{prefix}{section}' must be a mapping", "indent its keys under it")
            continue
        for key, value in values.items():
            where = f"{prefix}{section}.{key}"
            spec = FIELDS.get((section, key))
            if spec is None:
                known = ", ".join(k for s, k in FIELDS if s == section)
                error(where, f"unknown key '{key}' in '{section}'", f"use one of: {known}")
                continue
            problem = CHECKS[spec[2]](value)
            if problem:
                error(where, f"{where} {problem}", "see the policy schema at the top of policy.py")
        if section == "retry":
            lists = [values.get(k) for k in ("allowed_steps", "denied_steps")]
            both = set()
            if all(isinstance(v, list) and all(isinstance(s, str) for s in v) for v in lists):
                both = set(lists[0]) & set(lists[1])
            if both:
                error(f"{prefix}retry", f"step(s) {', '.join(sorted(both))} are both allowed and denied",
                      "remove them from one of the two lists")


def _validate(data: Any, label: str) -> None:
    found = [i for i in check_policy_data(data, label) if i.level == "error"]
    if found:
        details = "; ".join(f"{i.location}: {i.message}" for i in found[:3])
        raise PolicyError(f"{label} is invalid ({details})")


def _combine(policy: TeamPolicy, block: dict, label: str, grant: bool, notes: List[str]) -> TeamPolicy:
    """Apply one layer or scope. With grant=False it can only tighten what is already there."""
    changes: Dict[str, Any] = {}
    for (section, key), (name, how, _) in FIELDS.items():
        values = block.get(section) or {}
        if name is None or key not in values:
            continue
        value = frozenset(values[key]) if isinstance(values[key], list) else values[key]
        current = getattr(policy, name)
        if grant:
            new = value
        elif how == "min":
            new = value if current is None else min(current, value)
        elif how == "intersect":
            new = value if current is None else current & value
            ignored = sorted(value - current) if current is not None else []
            if ignored:
                notes.append(f"{label}: {section}.{key} lists {', '.join(ignored)}, which an earlier "
                             "layer does not allow; ignored")
        elif how == "union":
            new = current | value
        elif how == "and":
            new = current and value
            if value and not current:
                notes.append(f"{label}: {section}.{key}: true is ignored because an earlier layer "
                             "sets it to false (deny wins)")
        else:  # "or"
            new = current or value
        changes[name] = new
    return replace(policy, **changes)


def resolve_policy(layers: List[Tuple[str, Any]], service: Optional[str] = None,
                   environment: Optional[str] = None) -> TeamPolicy:
    """Combine policy files (outermost first) and the selected scopes. Raises PolicyError if any is invalid."""
    if not layers:
        return GENERIC
    notes: List[str] = []
    policy: Optional[TeamPolicy] = None
    for label, data in layers:
        _validate(data, label)
        policy = _combine(NOTHING_GRANTED if policy is None else policy, data, label, policy is None, notes)
    assert policy is not None
    for kind, chosen in (("services", service), ("environments", environment)):
        defined = [(label, data["scopes"][kind]) for label, data in layers
                   if isinstance(data.get("scopes"), dict) and kind in data["scopes"]]
        if not defined:
            continue
        overlays = [(label, entries[chosen]) for label, entries in defined if chosen in entries]
        if not overlays:
            why = f"no {kind[:-1]} was selected" if not chosen else f"{kind[:-1]} '{chosen}' is not defined"
            notes.append(f"the policy defines {kind} scopes but {why}, so retries and external AI are off; "
                         f"pass {SCOPE_KINDS[kind]} with one of the defined names")
            policy = replace(policy, retry_enabled=False, allow_external_llm=False)
            continue
        for label, overlay in overlays:
            policy = _combine(policy, overlay, f"{label} {kind[:-1]} '{chosen}'", False, notes)
    return replace(policy, notes=tuple(notes))
