"""A10: read-only repository tools at one commit, evidence IDs with hashes, and safe suggestions."""

import json
import os
import shutil
import subprocess

import pytest

from pipelinedoctor import investigator
from pipelinedoctor.agents import Doctor
from pipelinedoctor.cli import main
from pipelinedoctor.repo import RepoError, RepoSnapshot

from test_agent import UNKNOWN, scripted


def git(repo, *args):
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
               GIT_COMMITTER_EMAIL="t@t")
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
                          env=env).stdout.strip()


def write(root, rel, text):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture
def repo(tmp_path):
    if shutil.which("git") is None:
        pytest.skip("git not installed")
    root = tmp_path / "repo"
    root.mkdir()
    write(root, "src/App.java", "class App {\n  int port = 8080;\n}\n")
    write(root, ".github/workflows/ci.yml", "name: CI\non: push\n")
    write(root, "Jenkinsfile", "pipeline { agent any }\n")
    git(root, "init", "-q")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "first")
    write(root, "src/App.java", "class App {\n  int port = 9090;\n  String token = \"ghp_" + "b" * 36 + "\";\n}\n")
    git(root, "commit", "-q", "-am", "change port")
    return root


# --- the repository view -----------------------------------------------------------------------

def test_reads_files_at_the_commit_not_the_working_tree(repo):
    (repo / "src" / "App.java").write_text("class App { /* uncommitted PR edit */ }\n", encoding="utf-8")
    text = RepoSnapshot(str(repo)).read_file("src/App.java")
    assert "9090" in text and "uncommitted" not in text and text.startswith("1: class App")


def test_older_commit_and_line_window(repo):
    snap = RepoSnapshot(str(repo), commit="HEAD~1")
    assert snap.read_file("src/App.java", 2, 2) == "2:   int port = 8080;"


def test_secrets_in_repo_files_and_diffs_are_masked(repo):
    snap = RepoSnapshot(str(repo))
    assert "ghp_" not in snap.read_file("src/App.java") and "[REDACTED]" in snap.read_file("src/App.java")
    assert "ghp_" not in snap.diff()


def test_diff_shows_the_commit_change(repo):
    diff = RepoSnapshot(str(repo)).diff("src/App.java")
    assert "-  int port = 8080;" in diff and "+  int port = 9090;" in diff


def test_diff_against_a_base(repo):
    git(repo, "commit", "-q", "--allow-empty", "-m", "empty")
    snap = RepoSnapshot(str(repo), base="HEAD~2")
    assert "+  int port = 9090;" in snap.diff()


def test_pipeline_files_are_listed(repo):
    assert RepoSnapshot(str(repo)).pipeline_files() == [".github/workflows/ci.yml", "Jenkinsfile"]


@pytest.mark.parametrize("path", ["../secret", "/etc/passwd", "src/../../x", ".git/config", "a//b", "", "src\\App.java"])
def test_paths_outside_the_repo_are_refused(repo, path):
    with pytest.raises(RepoError):
        RepoSnapshot(str(repo)).read_file(path)


def test_symlinks_in_git_are_refused(repo):
    try:
        os.symlink("../../outside", repo / "src" / "link.txt")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not available")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "link")
    with pytest.raises(RepoError, match="symlink"):
        RepoSnapshot(str(repo)).read_file("src/link.txt")


def test_large_and_binary_files_are_refused(repo):
    (repo / "big.txt").write_text("x" * 300_000, encoding="utf-8")
    (repo / "blob.bin").write_bytes(b"\x00\x01\x02")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "big")
    snap = RepoSnapshot(str(repo))
    with pytest.raises(RepoError, match="too large"):
        snap.read_file("big.txt")
    with pytest.raises(RepoError, match="text"):
        snap.read_file("blob.bin")


def test_repository_diff_drivers_are_never_run(repo, tmp_path):
    marker = tmp_path / "ran"
    git(repo, "config", "diff.evil.command", f"touch {marker}")
    git(repo, "config", "diff.evil.textconv", f"touch {marker}")
    write(repo, ".gitattributes", "*.java diff=evil\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "attributes")
    write(repo, "src/App.java", "class App {}\n")
    git(repo, "commit", "-q", "-am", "edit")
    RepoSnapshot(str(repo)).diff()
    assert not marker.exists()


def test_unknown_commit_is_an_error(repo):
    with pytest.raises(RepoError):
        RepoSnapshot(str(repo), commit="no-such-commit")


# --- agent integration ---------------------------------------------------------------------------

def final(evidence):
    return {"thought": "done", "action": "final", "args": {
        "category": "Config", "cause": "The port changed to 9090 in the last commit.",
        "fix_hints": ["Change the port back to 8080 or update the deploy config"], "evidence": evidence,
        "certainty": "medium", "alternatives": ["The asset store is down"],
        "missing_evidence": ["deploy-helper debug output"]}}


def test_agent_cites_a_repo_file_as_evidence(repo, monkeypatch):
    prompts = scripted(monkeypatch, [
        {"thought": "what changed", "action": "get_commit_diff", "args": {}},
        final(["L4", "E1"])])
    diagnosis = Doctor(repo=RepoSnapshot(str(repo))).diagnose(UNKNOWN)
    assert "get_commit_diff" in prompts[0] and "[E1]" in prompts[1]
    refs = {r["id"]: r for r in diagnosis.evidence_refs}
    assert set(refs) == {"L4", "E1"} and refs["E1"]["source"].startswith("get_commit_diff@")
    assert len(refs["E1"]["sha256"]) == 64 and refs["L4"]["source"].startswith("log:")
    assert diagnosis.alternatives == ["The asset store is down"]
    assert diagnosis.missing_evidence == ["deploy-helper debug output"]


def test_tool_result_alone_is_not_enough(repo, monkeypatch):
    # A repo file can support a cause, but the log must show the failure: E1 alone abstains.
    scripted(monkeypatch, [
        {"thought": "file", "action": "read_repo_file", "args": {"path": "src/App.java"}},
        final(["E1"]), final(["E1"])])
    monkeypatch.setattr("pipelinedoctor.llm.diagnose", lambda *a, **k: final(["E1"])["args"])
    diagnosis = Doctor(repo=RepoSnapshot(str(repo))).diagnose(UNKNOWN)
    assert diagnosis.status == "unknown" and diagnosis.investigation["outcome"] == "insufficient_evidence"


def test_invented_evidence_ids_are_rejected(repo, monkeypatch):
    prompts = scripted(monkeypatch, [final(["L4", "E7"]), final(["L4"])])
    diagnosis = Doctor(repo=RepoSnapshot(str(repo))).diagnose(UNKNOWN)
    assert "E7" in prompts[1] and diagnosis.evidence_refs[0]["id"] == "L4"


def test_repo_tools_are_not_offered_without_a_repo(monkeypatch):
    prompts = scripted(monkeypatch, [final(["L4"])])
    Doctor().diagnose(UNKNOWN)
    assert "read_repo_file" not in prompts[0] and "compare_runs" not in prompts[0]


def test_repo_tool_without_repo_and_compare_runs_explain_themselves():
    assert "--repo" in investigator.run_tool("read_repo_file", {"path": "a"}, "", None)
    assert "provider" in investigator.run_tool("compare_runs", {}, "", None)


def test_unsafe_suggestions_are_removed(monkeypatch):
    reply = final(["L4"])
    reply["args"]["fix_hints"] = ["Re-run terraform apply -lock=false", "Ask the owner to release the lock"]
    scripted(monkeypatch, [reply])
    diagnosis = Doctor().diagnose(UNKNOWN)
    assert diagnosis.fix_hints == ["Ask the owner to release the lock"]
    assert any("-lock=false" in note for note in diagnosis.notes)


def test_only_unsafe_suggestions_are_rejected(monkeypatch):
    bad = final(["L4"])
    bad["args"]["fix_hints"] = ["git push --force", "Run with --no-verify"]
    prompts = scripted(monkeypatch, [bad, final(["L4"])])
    diagnosis = Doctor().diagnose(UNKNOWN)
    assert len(prompts) == 2 and "safety" in prompts[1] and diagnosis.status == "diagnosed"


# --- command line ----------------------------------------------------------------------------

def test_cli_enables_repo_tools(repo, monkeypatch, capsys):
    scripted(monkeypatch, [{"thought": "ci", "action": "get_pipeline_config", "args": {}}, final(["L4", "E1"])])
    code = main(["analyze", UNKNOWN, "--format", "json", "--repo", str(repo), "--commit", "HEAD"])
    data = json.loads(capsys.readouterr().out)
    assert code == 0 and data["evidence_refs"][1]["source"].startswith("get_pipeline_config@")


def test_cli_bad_repo_warns_and_still_diagnoses(tmp_path, capsys):
    code = main(["analyze", UNKNOWN, "--no-llm", "--repo", str(tmp_path / "missing")])
    captured = capsys.readouterr()
    assert code == 0 and "repository tools are off" in captured.err
