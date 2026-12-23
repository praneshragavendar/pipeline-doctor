"""A15: engineer feedback, two-person verification and approved promotion into the incident knowledge base."""

import json
from pathlib import Path

import pytest
import yaml

from pipelinedoctor import feedback as fb
from pipelinedoctor.cli import main
from pipelinedoctor.feedback import FeedbackError
from pipelinedoctor.knowledge import DEFAULT_KB, load_incidents
from pipelinedoctor.store import Store

DIAGNOSIS = {
    "schema_version": 2, "log_file": "build.log", "status": "diagnosed", "category": "Deployment",
    "rule_id": None, "source": "agent", "certainty": "low",
    "cause": "sync-assets returned QX-417 and deploy-helper rolled back.",
    "evidence": ["error: sync-assets returned status QX-417", "rollback triggered by deploy-helper policy"],
    "evidence_lines": [3, 4],
}


@pytest.fixture
def store(tmp_path):
    return Store(str(tmp_path / "state.db"))


def add(store, verdict="incorrect", cause="The asset store token expired.", fix="Rotate the asset store token.",
        reporter="asha", diagnosis=None, context_digest="ctx-1"):
    return fb.add(store, diagnosis or DIAGNOSIS, verdict, cause, fix, "https://jira.example/OPS-12", reporter,
                  context_digest)


# --- capture ---------------------------------------------------------------------------------

def test_feedback_is_stored_unverified(store):
    record = fb.get(store, add(store))
    assert record.status == "unverified" and record.verdict == "incorrect"
    assert record.cause == "The asset store token expired." and record.reporter == "asha"
    assert record.diagnosis["cause"] == DIAGNOSIS["cause"] and record.created_at > 0


def test_correct_verdict_takes_cause_and_fix_from_the_diagnosis(store):
    record = fb.get(store, add(store, verdict="correct", cause=None, fix="Ask deploy-helper owners about QX-417."))
    assert record.cause == DIAGNOSIS["cause"]


@pytest.mark.parametrize("kwargs, message", [
    ({"verdict": "maybe"}, "verdict"),
    ({"verdict": "incorrect", "cause": None}, "cause"),
    ({"verdict": "incorrect", "fix": ""}, "fix"),
    ({"reporter": " "}, "reporter"),
])
def test_invalid_feedback_is_refused(store, kwargs, message):
    with pytest.raises(FeedbackError, match=message):
        add(store, **kwargs)


def test_source_is_required(store):
    with pytest.raises(FeedbackError, match="source"):
        fb.add(store, DIAGNOSIS, "incorrect", "c", "f", "", "asha", None)


def test_secrets_in_feedback_are_masked(store):
    secret = "ghp_" + "d" * 36
    record = fb.get(store, add(store, cause=f"Token {secret} expired"))
    assert secret not in record.cause and "[REDACTED]" in record.cause


# --- verification: two people ----------------------------------------------------------------

def test_reporter_cannot_verify_their_own_feedback(store):
    fid = add(store)
    with pytest.raises(FeedbackError, match="different person"):
        fb.verify(store, fid, "asha")
    fb.verify(store, fid, "ravi")
    assert fb.get(store, fid).status == "verified" and fb.get(store, fid).verified_by == "ravi"


def test_rejected_feedback_cannot_be_verified(store):
    fid = add(store)
    fb.reject(store, fid, "ravi")
    with pytest.raises(FeedbackError, match="rejected"):
        fb.verify(store, fid, "meena")


def test_unverified_and_verified_are_listed_separately(store):
    first, second = add(store), add(store, cause="Other cause entirely.", reporter="kiran")
    fb.verify(store, first, "ravi")
    assert [r.id for r in fb.list_feedback(store, status="verified")] == [first]
    assert [r.id for r in fb.list_feedback(store, status="unverified")] == [second]


# --- conflicts and staleness -----------------------------------------------------------------

def test_conflicting_feedback_blocks_promotion(store, tmp_path):
    first = add(store)
    second = add(store, verdict="correct", cause=None, fix="Ask the deploy-helper owners.", reporter="kiran")
    fb.verify(store, first, "ravi")
    assert fb.conflicts(store, fb.get(store, first)) == [second]
    with pytest.raises(FeedbackError, match="conflict"):
        fb.promote(store, first, "meena", str(tmp_path / "kb.yaml"))
    fb.reject(store, second, "ravi")  # resolving the conflict unblocks it
    assert fb.promote(store, first, "meena", str(tmp_path / "kb.yaml")).startswith("added")


def test_agreeing_feedback_is_not_a_conflict(store):
    first = add(store)
    add(store, cause="the asset store TOKEN expired", reporter="kiran")
    assert fb.conflicts(store, fb.get(store, first)) == []


def test_stale_context_blocks_promotion_unless_accepted(store, tmp_path):
    fid = add(store, context_digest="ctx-old")
    fb.verify(store, fid, "ravi")
    kb = str(tmp_path / "kb.yaml")
    with pytest.raises(FeedbackError, match="stale"):
        fb.promote(store, fid, "meena", kb, current_context_digest="ctx-new")
    assert fb.promote(store, fid, "meena", kb, current_context_digest="ctx-new", accept_stale=True).startswith("added")


# --- promotion ---------------------------------------------------------------------------------

def test_only_verified_feedback_is_promoted(store, tmp_path):
    fid = add(store)
    with pytest.raises(FeedbackError, match="verified"):
        fb.promote(store, fid, "meena", str(tmp_path / "kb.yaml"))


def test_unknown_verdict_cannot_be_promoted(store, tmp_path):
    fid = add(store, verdict="unknown", cause=None, fix=None)
    fb.verify(store, fid, "ravi")
    with pytest.raises(FeedbackError, match="unknown"):
        fb.promote(store, fid, "meena", str(tmp_path / "kb.yaml"))


def test_reporter_cannot_approve_their_own_feedback(store, tmp_path):
    fid = add(store)
    fb.verify(store, fid, "ravi")
    with pytest.raises(FeedbackError, match="different person"):
        fb.promote(store, fid, "asha", str(tmp_path / "kb.yaml"))


def test_promotion_adds_a_valid_incident_with_provenance(store, tmp_path):
    kb = tmp_path / "kb.yaml"
    kb.write_text("# Our team's incidents\nincidents:\n  - id: INC-007\n    title: Old\n    symptoms: x\n"
                  "    root_cause: y\n    fix: z\n    tags: [old]\n", encoding="utf-8")
    fid = add(store)
    fb.verify(store, fid, "ravi")
    result = fb.promote(store, fid, "meena", str(kb))
    assert result == "added INC-008"
    assert kb.read_text(encoding="utf-8").startswith("# Our team's incidents")  # comments kept
    incident = load_incidents(str(kb))[-1]
    assert incident.id == "INC-008" and incident.root_cause == "The asset store token expired."
    assert "QX-417" in incident.symptoms
    raw = yaml.safe_load(kb.read_text(encoding="utf-8"))["incidents"][-1]["provenance"]
    assert raw["reported_by"] == "asha" and raw["verified_by"] == "ravi" and raw["approved_by"] == "meena"
    assert raw["source"] == "https://jira.example/OPS-12" and raw["feedback_id"] == fid
    assert fb.get(store, fid).status == "promoted" and fb.get(store, fid).incident_id == "INC-008"


def test_promoting_the_same_fix_twice_is_deduplicated(store, tmp_path):
    kb = str(tmp_path / "kb.yaml")
    first, second = add(store), add(store, reporter="kiran")
    for fid in (first, second):
        fb.verify(store, fid, "ravi")
    assert fb.promote(store, first, "meena", kb) == "added INC-001"
    assert fb.promote(store, second, "meena", kb) == "already in the knowledge base as INC-001"
    assert len(load_incidents(kb)) == 1


def test_the_bundled_knowledge_base_is_never_written(store):
    fid = add(store)
    fb.verify(store, fid, "ravi")
    before = Path(DEFAULT_KB).read_bytes()
    with pytest.raises(FeedbackError, match="bundled"):
        fb.promote(store, fid, "meena", str(DEFAULT_KB))
    assert Path(DEFAULT_KB).read_bytes() == before


def test_an_invalid_knowledge_base_is_not_overwritten(store, tmp_path):
    kb = tmp_path / "kb.yaml"
    kb.write_text("incidents: [this is: not valid\n", encoding="utf-8")
    fid = add(store)
    fb.verify(store, fid, "ravi")
    with pytest.raises(FeedbackError):
        fb.promote(store, fid, "meena", str(kb))
    assert kb.read_text(encoding="utf-8") == "incidents: [this is: not valid\n"


def test_rules_are_never_changed_by_feedback(store, tmp_path):
    rules = Path(DEFAULT_KB).parent / "rules.yaml"
    before = rules.read_bytes()
    fid = add(store)
    fb.verify(store, fid, "ravi")
    fb.promote(store, fid, "meena", str(tmp_path / "kb.yaml"))
    assert rules.read_bytes() == before


# --- command line ----------------------------------------------------------------------------

def run(capsys, *args):
    code = main(list(args))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_cli_full_flow(tmp_path, capsys):
    report = tmp_path / "diagnosis.json"
    report.write_text(json.dumps(DIAGNOSIS), encoding="utf-8")
    db, kb = str(tmp_path / "state.db"), str(tmp_path / "kb.yaml")
    code, out, _ = run(capsys, "feedback", "add", "--state-db", db, "--diagnosis", str(report), "--verdict", "incorrect",
                       "--cause", "The asset store token expired.", "--fix", "Rotate the token.",
                       "--source", "OPS-12", "--reporter", "asha")
    assert code == 0 and "feedback 1" in out
    code, out, _ = run(capsys, "feedback", "list", "--state-db", db)
    assert code == 0 and "unverified" in out and "asha" in out
    assert run(capsys, "feedback", "verify", "1", "--reviewer", "ravi", "--state-db", db)[0] == 0
    code, out, _ = run(capsys, "feedback", "promote", "1", "--approver", "meena", "--kb", kb, "--state-db", db)
    assert code == 0 and "INC-001" in out
    assert main(["lint", "--strict", "--kb", kb]) == 0  # the new file passes the incident checks
    capsys.readouterr()


def test_cli_takes_one_job_from_analyze_run_output(tmp_path, capsys):
    report = tmp_path / "run.json"
    report.write_text(json.dumps({"jobs": [{"job": "lint", "diagnosis": dict(DIAGNOSIS, cause="lint")},
                                           {"job": "deploy", "diagnosis": DIAGNOSIS}]}), encoding="utf-8")
    db = str(tmp_path / "state.db")
    code, _, err = run(capsys, "feedback", "add", "--state-db", db, "--diagnosis", str(report), "--verdict", "correct",
                       "--fix", "f", "--source", "s", "--reporter", "asha")
    assert code == 3 and "--job" in err
    code, _, _ = run(capsys, "feedback", "add", "--state-db", db, "--diagnosis", str(report), "--job", "deploy",
                     "--verdict", "correct", "--fix", "f", "--source", "s", "--reporter", "asha")
    assert code == 0 and fb.get(Store(db), 1).cause == DIAGNOSIS["cause"]


def test_cli_errors_exit_3(tmp_path, capsys):
    db = str(tmp_path / "state.db")
    code, _, err = run(capsys, "feedback", "verify", "99", "--reviewer", "ravi", "--state-db", db)
    assert code == 3 and "99" in err


def test_a_knowledge_base_that_is_not_an_incident_list_is_refused(store, tmp_path):
    kb = tmp_path / "kb.yaml"
    kb.write_text("- just\n- a list\n", encoding="utf-8")
    fid = add(store)
    fb.verify(store, fid, "ravi")
    with pytest.raises(FeedbackError, match="incidents"):
        fb.promote(store, fid, "meena", str(kb))
    assert kb.read_text(encoding="utf-8") == "- just\n- a list\n"
