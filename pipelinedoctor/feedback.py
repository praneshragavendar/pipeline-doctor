"""Engineer feedback on diagnoses, and human-approved promotion into the incident knowledge base.

    pipelinedoctor feedback add --diagnosis report.json --verdict incorrect --cause "..." --fix "..." \\
        --source OPS-12 --reporter asha
    pipelinedoctor feedback verify 1 --reviewer ravi           # a second person checks it
    pipelinedoctor feedback promote 1 --approver meena --kb team-incidents.yaml

Rules:
- Feedback starts `unverified`. Only a different person than the reporter can verify it, and only
  verified feedback can be promoted, approved by someone other than the reporter.
- Feedback about the same diagnosis that disagrees (a different confirmed cause, or correct vs
  incorrect) is a conflict: promotion waits until the others are rejected.
- Feedback given under different team context or an older harness is stale: promotion needs
  --accept-stale.
- Promotion only appends to YOUR knowledge base file (never the bundled one), keeps its comments,
  validates the result before writing, skips fixes that are already there, and records who
  reported, verified and approved it, with the source.
- Nothing here changes rules, policy or the knowledge base on its own: every step is a named person's
  decision. Text is redacted before it is stored.
"""

import json
import os
import re
import tempfile
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import List, Optional

import yaml

from pipelinedoctor import redact
from pipelinedoctor.agents import HARNESS_VERSION
from pipelinedoctor.knowledge import DATA_DIR
from pipelinedoctor.linter import check_incidents_data
from pipelinedoctor.store import Store, StoreError, _digest

VERDICTS = ("correct", "incorrect", "unknown")
STATUSES = ("unverified", "verified", "rejected", "promoted")
MAX_TEXT = 1000
HARNESS = HARNESS_VERSION  # recorded with each feedback; a newer harness makes old feedback stale


class FeedbackError(Exception):
    """A feedback action was refused; the message says why."""


@dataclass
class FeedbackRecord:
    id: int
    subject: str
    diagnosis: dict
    verdict: str
    cause: Optional[str]
    fix: Optional[str]
    source: str
    reporter: str
    context_digest: Optional[str]
    harness: int
    status: str
    verified_by: Optional[str]
    approved_by: Optional[str]
    incident_id: Optional[str]
    created_at: float
    updated_at: float


def _text(value: Optional[str], name: str, required: bool) -> Optional[str]:
    value = (value or "").strip()
    if not value:
        if required:
            raise FeedbackError(f"'{name}' is required")
        return None
    return redact.redact(" ".join(value.split()))[:MAX_TEXT]


def _person(value: Optional[str], role: str) -> str:
    value = (value or "").strip()
    if not value or len(value) > 100:
        raise FeedbackError(f"a {role} name is required (at most 100 characters)")
    return value


def _normal(text: Optional[str]) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def _shorten(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0].rstrip(" ,.;:") + "..."


def subject_of(diagnosis: dict) -> str:
    """Which diagnosis the feedback is about: same evidence and same stated cause."""
    return _digest({"evidence": diagnosis.get("evidence", []), "cause": diagnosis.get("cause", ""),
                    "rule": diagnosis.get("rule_id")})


def _summary(diagnosis: dict) -> dict:
    keep = ("log_file", "status", "category", "rule_id", "source", "certainty", "cause", "evidence_lines")
    summary = {k: diagnosis.get(k) for k in keep}
    summary["evidence"] = [redact.redact(str(line))[:300] for line in (diagnosis.get("evidence") or [])[:10]]
    summary["cause"] = redact.redact(str(summary["cause"] or ""))
    return summary


def add(store: Store, diagnosis: dict, verdict: str, cause: Optional[str], fix: Optional[str], source: str,
        reporter: str, context_digest: Optional[str]) -> int:
    if verdict not in VERDICTS:
        raise FeedbackError(f"verdict must be one of {', '.join(VERDICTS)}")
    if not isinstance(diagnosis, dict) or not diagnosis.get("cause"):
        raise FeedbackError("the diagnosis file does not look like a PipelineDoctor diagnosis (no 'cause')")
    reporter = _person(reporter, "reporter")
    source = _text(source, "source (a ticket, PR or run link)", True)
    if verdict == "correct":
        cause = cause or diagnosis["cause"]
    cause = _text(cause, "cause (the confirmed cause)", verdict == "incorrect")
    fix = _text(fix, "fix (what actually fixed it)", verdict == "incorrect")
    summary = _summary(diagnosis)
    now = store.clock()
    with store._tx():
        cursor = store.conn.execute(
            "INSERT INTO feedback (subject, diagnosis, verdict, cause, fix, source, reporter, context_digest, harness, "
            "status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'unverified', ?, ?)",
            (subject_of(diagnosis), json.dumps(summary), verdict, cause, fix, source, reporter, context_digest,
             HARNESS, now, now))
        return cursor.lastrowid


def get(store: Store, feedback_id: int) -> FeedbackRecord:
    row = store.conn.execute("SELECT * FROM feedback WHERE id = ?", (int(feedback_id),)).fetchone()
    if row is None:
        raise FeedbackError(f"no feedback with id {feedback_id}")
    return _record(row)


def _record(row) -> FeedbackRecord:
    values = list(row)
    values[2] = json.loads(values[2])
    return FeedbackRecord(*values)


def list_feedback(store: Store, status: Optional[str] = None) -> List[FeedbackRecord]:
    if status:
        rows = store.conn.execute("SELECT * FROM feedback WHERE status = ? ORDER BY id", (status,))
    else:
        rows = store.conn.execute("SELECT * FROM feedback ORDER BY id")
    return [_record(r) for r in rows]


def _conclusion(record: FeedbackRecord) -> Optional[str]:
    """What this feedback says the cause is; None = no position (unknown)."""
    return None if record.verdict == "unknown" else _normal(record.cause)


def conflicts(store: Store, record: FeedbackRecord) -> List[int]:
    """Other live feedback on the same diagnosis that reaches a different conclusion."""
    mine = _conclusion(record)
    if mine is None:
        return []
    others = store.conn.execute(
        "SELECT * FROM feedback WHERE subject = ? AND id != ? AND status IN ('unverified', 'verified', 'promoted') "
        "ORDER BY id", (record.subject, record.id))
    return [o.id for o in map(_record, others) if _conclusion(o) is not None and _conclusion(o) != mine]


def _set(store: Store, feedback_id: int, **fields) -> None:
    columns = ", ".join(f"{k} = ?" for k in fields)
    with store._tx():
        store.conn.execute(f"UPDATE feedback SET {columns}, updated_at = ? WHERE id = ?",
                           (*fields.values(), store.clock(), int(feedback_id)))


def verify(store: Store, feedback_id: int, reviewer: str) -> None:
    record, reviewer = get(store, feedback_id), _person(reviewer, "reviewer")
    if record.status != "unverified":
        raise FeedbackError(f"feedback {record.id} is {record.status}; only unverified feedback can be verified")
    if reviewer.lower() == record.reporter.lower():
        raise FeedbackError("feedback must be verified by a different person than the one who reported it")
    _set(store, record.id, status="verified", verified_by=reviewer)


def reject(store: Store, feedback_id: int, reviewer: str) -> None:
    record, reviewer = get(store, feedback_id), _person(reviewer, "reviewer")
    if record.status == "promoted":
        raise FeedbackError(f"feedback {record.id} is already in the knowledge base as {record.incident_id}; "
                            "edit that file to remove it")
    _set(store, record.id, status="rejected", verified_by=reviewer)


def stale_reason(record: FeedbackRecord, current_context_digest: Optional[str]) -> Optional[str]:
    if record.harness != HARNESS:
        return f"it was given with harness version {record.harness}, and this is version {HARNESS}"
    if current_context_digest is not None and record.context_digest != current_context_digest:
        return "the team context has changed since it was given"
    return None


def promote(store: Store, feedback_id: int, approver: str, kb_path: str,
            current_context_digest: Optional[str] = None, accept_stale: bool = False) -> str:
    """Append the confirmed incident to kb_path. Returns what happened."""
    record, approver = get(store, feedback_id), _person(approver, "approver")
    if record.status != "verified":
        raise FeedbackError(f"feedback {record.id} is {record.status}; only verified feedback can be promoted")
    if record.verdict == "unknown":
        raise FeedbackError("feedback with verdict 'unknown' has no confirmed cause to promote")
    if not record.fix:
        raise FeedbackError("this feedback has no confirmed fix; add one before promoting it")
    if approver.lower() == record.reporter.lower():
        raise FeedbackError("feedback must be approved by a different person than the one who reported it")
    clashing = conflicts(store, record)
    if clashing:
        raise FeedbackError(f"feedback {', '.join(map(str, clashing))} on the same diagnosis disagrees (a conflict); "
                            "reject one side first")
    stale = stale_reason(record, current_context_digest)
    if stale and not accept_stale:
        raise FeedbackError(f"this feedback is stale: {stale}. Check it still holds, then pass --accept-stale")
    evidence = record.diagnosis.get("evidence") or []
    if not evidence:
        raise FeedbackError("the diagnosis has no evidence lines to describe the symptoms")

    path = Path(kb_path)
    if path.resolve().is_relative_to(DATA_DIR.resolve()):
        raise FeedbackError("the bundled knowledge base is part of PipelineDoctor; promote into your own --kb file")
    text = path.read_text(encoding="utf-8") if path.is_file() else "incidents:\n"
    try:
        data = yaml.safe_load(text) or {}
    except yaml.YAMLError as exc:
        raise FeedbackError(f"{kb_path} is not valid YAML, so it was not changed: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("incidents") or [], list):
        raise FeedbackError(f"{kb_path} does not start with an 'incidents:' list, so it was not changed")
    incidents = data.get("incidents") or []
    for incident in incidents:
        if isinstance(incident, dict) and (
                incident.get("provenance", {}).get("feedback_id") == record.id
                or (_normal(incident.get("root_cause")) == _normal(record.cause)
                    and _normal(incident.get("fix")) == _normal(record.fix))):
            _set(store, record.id, status="promoted", approved_by=approver, incident_id=incident.get("id"))
            return f"already in the knowledge base as {incident.get('id')}"

    numbers = [int(m.group(1)) for i in incidents if isinstance(i, dict)
               for m in [re.match(r"INC-(\d+)$", str(i.get("id", "")))] if m]
    new_id = f"INC-{(max(numbers) if numbers else 0) + 1:03d}"
    category = str(record.diagnosis.get("category") or "Unknown")
    incident = {
        "id": new_id,
        "title": f"{category}: {_shorten(record.cause, 80)}",
        "symptoms": " ".join(evidence)[:600],
        "root_cause": record.cause,
        "fix": record.fix,
        "tags": sorted({re.sub(r"[^a-z0-9]+", "-", category.lower()).strip("-") or "unknown", "engineer-confirmed"}),
        "provenance": {"feedback_id": record.id, "source": record.source, "reported_by": record.reporter,
                       "verified_by": record.verified_by, "approved_by": approver,
                       "approved_on": date.today().isoformat()},
    }
    block = yaml.safe_dump([incident], sort_keys=False, allow_unicode=True, width=120)
    new_text = text.rstrip("\n") + "\n" + "".join("  " + line + "\n" for line in block.splitlines())
    try:
        parsed = yaml.safe_load(new_text)
    except yaml.YAMLError as exc:
        raise FeedbackError(f"adding the incident would make {kb_path} invalid, so it was not changed: {exc}") from exc
    errors = [i for i in check_incidents_data(parsed, kb_path) if i.level == "error"]
    if errors:
        raise FeedbackError(f"adding the incident would make {kb_path} invalid ({errors[0].message}); not changed")
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False, suffix=".tmp") as tmp:
        tmp.write(new_text)
    os.replace(tmp.name, path)  # all or nothing: a crash never leaves half a file
    _set(store, record.id, status="promoted", approved_by=approver, incident_id=new_id)
    return f"added {new_id}"


__all__ = ["FeedbackError", "FeedbackRecord", "StoreError", "add", "conflicts", "get", "list_feedback",
           "promote", "reject", "stale_reason", "subject_of", "verify"]
