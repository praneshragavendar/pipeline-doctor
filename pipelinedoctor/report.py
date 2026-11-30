"""Formatting a Diagnosis for humans (text) or machines (JSON)."""

import json
import re
import xml.etree.ElementTree as ET
from typing import List

from pipelinedoctor.models import Diagnosis


SCHEMA_VERSION = 2  # 2: 'confidence' (a number) replaced by 'certainty' (a label); evidence and investigation fields


def to_json(diagnoses: List[Diagnosis]) -> str:
    """One log gives a single JSON object; several logs give a list of objects.

    Every object carries "schema_version" so consumers can detect format changes.
    """
    payload = [{"schema_version": SCHEMA_VERSION, **d.to_dict()} for d in diagnoses]
    return json.dumps(payload[0] if len(payload) == 1 else payload, indent=2)


# Characters XML 1.0 cannot contain (e.g. NUL, bell, the ESC in terminal colour codes).
_XML_INVALID = re.compile("[^\u0009\u000a\u000d\u0020-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


def _xml_safe(text: str) -> str:
    return _XML_INVALID.sub("", str(text))


def _fence(text: str) -> str:
    """A code fence longer than any run of backticks in the text, so log lines can't close it."""
    longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
    return "`" * max(3, longest + 1)


def _cell(text: str, limit: int = 100) -> str:
    """Make text safe for a Markdown table cell."""
    return str(text)[:limit].replace("|", "\\|").replace("\n", " ")


def _step_line(step: dict) -> str:
    args = ", ".join(f"{k}={v!r}" for k, v in step["args"].items())
    line = f"{step['step']}. {step['action']}({args})"
    return line if step["action"] == "final" else f"{line} -> {step['result']}"


def to_text(diagnosis: Diagnosis) -> str:
    """Readable report for a terminal or a CI job summary."""
    icon = "[DIAGNOSED]" if diagnosis.status == "diagnosed" else "[UNKNOWN]"
    lines = [
        "=" * 70,
        f"{icon} {diagnosis.log_file}",
        "=" * 70,
        f"Category   : {diagnosis.category}",
        f"Severity   : {diagnosis.severity}",
        f"Certainty  : {diagnosis.certainty}  (source: {diagnosis.source}; a label from the evidence, not a probability)",
    ]
    if diagnosis.llm:
        lines.append(f"LLM        : {diagnosis.llm}")
    if diagnosis.rule_id:
        lines.append(f"Rule       : {diagnosis.rule_id}")
    lines += ["", "Likely cause:", f"  {diagnosis.cause}", "", "How to fix:"]
    lines += [f"  {n}. {hint}" for n, hint in enumerate(diagnosis.fix_hints, start=1)]
    if diagnosis.evidence:
        lines += ["", "Evidence from the log:"]
        numbers = diagnosis.evidence_lines if len(diagnosis.evidence_lines) == len(diagnosis.evidence) else []
        lines += [f"  > {f'L{n}: ' if numbers else ''}{line[:150]}"
                  for n, line in zip(numbers or [0] * len(diagnosis.evidence), diagnosis.evidence)]
    if diagnosis.alternatives:
        lines += ["", "Other possible causes:"] + [f"  - {a}" for a in diagnosis.alternatives]
    if diagnosis.missing_evidence:
        lines += ["", "What would confirm it:"] + [f"  - {m}" for m in diagnosis.missing_evidence]
    if diagnosis.evidence_refs:
        lines += ["", "Evidence used:"] + [f"  - {_ref(r)}" for r in diagnosis.evidence_refs]
    if diagnosis.similar_incidents:
        lines += ["", "Similar past incidents:"]
        lines += [
            f"  - {s['id']} ({int(s['similarity'] * 100)}% similar): {s['title']}"
            for s in diagnosis.similar_incidents
        ]
    if diagnosis.agent_trace:
        lines += ["", "How the agent investigated:"]
        lines += [f"  {_step_line(step)}" for step in diagnosis.agent_trace]
    if diagnosis.other_matches:
        lines += ["", f"Also matched: {', '.join(diagnosis.other_matches)}"]
    if diagnosis.context:
        lines += ["", "Team context used:"] + [f"  - {_provenance(c)}" for c in diagnosis.context]
    if diagnosis.notes:
        lines += ["", "Notes:"] + [f"  - {note}" for note in diagnosis.notes]
    outcome = diagnosis.investigation.get("outcome")
    if outcome and outcome not in ("rule_match", "diagnosed", "not_run"):
        lines += ["", f"Investigation ended: {outcome}"]
    return "\n".join(lines)


def _ref(entry: dict) -> str:
    span = f" lines {entry['lines'][0]}-{entry['lines'][1]}" if entry.get("lines") else ""
    return f"{entry['id']}: {entry['source']}{span} (sha256:{entry['sha256'][:12]})"


def _provenance(entry: dict) -> str:
    rev = f" @ {entry['revision'][:12]}" if entry.get("revision") else ""
    return f"{entry['kind']}: {entry['path']}{rev} ({entry['scope']}, sha256:{entry['sha256'][:12]})"


def to_markdown(diagnosis: Diagnosis) -> str:
    """Markdown version, used for GitHub Actions job summaries."""
    hints = "\n".join(f"{n}. {h}" for n, h in enumerate(diagnosis.fix_hints, start=1))
    evidence = "\n".join(diagnosis.evidence[:3])
    fence = _fence(evidence)
    trace = ""
    if diagnosis.agent_trace:
        rows = "\n".join(
            f"| {t['step']} | `{t['action']}` | `{_cell(json.dumps(t['args']), 80)}` | {_cell(t['thought'])} | {_cell(t['result'])} |"
            for t in diagnosis.agent_trace
        )
        trace = (f"\n**How the agent investigated** ({diagnosis.llm}):\n\n"
                 f"| Step | Tool | Arguments | Why | Result |\n| --- | --- | --- | --- | --- |\n{rows}\n")
    return (
        f"## PipelineDoctor: {diagnosis.category}\n\n"
        f"**Status:** {diagnosis.status} | **Certainty:** {diagnosis.certainty} "
        f"| **Source:** {diagnosis.source}\n\n"
        f"**Likely cause:** {diagnosis.cause}\n\n"
        f"**How to fix:**\n{hints}\n{trace}\n"
        + ("**Other possible causes:** " + "; ".join(_cell(a, 200) for a in diagnosis.alternatives) + "\n\n"
           if diagnosis.alternatives else "")
        + ("**Evidence used:** " + "; ".join(_cell(_ref(r), 200) for r in diagnosis.evidence_refs) + "\n\n"
           if diagnosis.evidence_refs else "")
        + ("".join(f"> {_cell(n, 300)}\n" for n in diagnosis.notes) + "\n" if diagnosis.notes else "")
        + ("**Team context used:** " + "; ".join(_cell(_provenance(c), 200) for c in diagnosis.context) + "\n\n"
           if diagnosis.context else "")
        + f"<details><summary>Evidence</summary>\n\n{fence}\n{evidence}\n{fence}\n</details>\n"
    )


def to_junit_xml(diagnoses: List[Diagnosis]) -> str:
    """JUnit XML report so Jenkins (junit step) and other CI tools can display diagnoses.

    Each log becomes a test case: diagnosed failures are reported as <failure> with the
    cause and fix hints; logs that could not be diagnosed are reported as <error>.
    """
    suite = ET.Element(
        "testsuite",
        name="pipelinedoctor",
        tests=str(len(diagnoses)),
        failures=str(sum(d.status == "diagnosed" for d in diagnoses)),
        errors=str(sum(d.status == "unknown" for d in diagnoses)),
    )
    for d in diagnoses:
        case = ET.SubElement(suite, "testcase", classname="pipelinedoctor.diagnosis", name=_xml_safe(d.log_file))
        tag = "failure" if d.status == "diagnosed" else "error"
        details = ET.SubElement(case, tag, message=_xml_safe(f"{d.category}: {d.cause}"), type=d.rule_id or "UNKNOWN")
        details.text = _xml_safe("\n".join(
            [f"Certainty: {d.certainty} (source: {d.source})", "How to fix:"]
            + [f"  {n}. {h}" for n, h in enumerate(d.fix_hints, start=1)]
            + ["Evidence:"] + [f"  > {line}" for line in d.evidence]
            + (["Agent investigation:"] + [f"  {_step_line(t)}" for t in d.agent_trace] if d.agent_trace else [])
            + (["Notes:"] + [f"  - {n}" for n in d.notes] if d.notes else [])
        ))
    ET.indent(suite)
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(suite, encoding="unicode")
