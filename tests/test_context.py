"""A07: optional team context from a trusted folder or git revision, with provenance and safe reads."""

import hashlib
import os
import shutil
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest

from pipelinedoctor.agents import Doctor
from pipelinedoctor.context import lint_context, load_context

from test_agent import UNKNOWN, scripted

CONTEXT_MD = """# Team context
Last reviewed: 2026-11-01

## Build and deployment
- Database migrations run before deployment and are never retried.

## Escalation
- Database issues go to the backend owner.
"""
TODAY = date(2026, 11, 30)


def make_ctx(root, name="ctx", context=CONTEXT_MD, policy=None, runbooks=None):
    folder = Path(root) / name
    folder.mkdir(parents=True)
    if context is not None:
        (folder / "CONTEXT.md").write_text(context, encoding="utf-8")
    if policy is not None:
        (folder / "policy.yaml").write_text(policy, encoding="utf-8")
    for runbook, text in (runbooks or {}).items():
        (folder / "runbooks").mkdir(exist_ok=True)
        (folder / "runbooks" / runbook).write_text(text, encoding="utf-8")
    return folder


def symlink_or_skip(target, link):
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not available on this system")


def load(*folders, **kwargs):
    kwargs.setdefault("today", TODAY)
    return load_context([str(f) for f in folders], **kwargs)


# --- generic mode and missing files ------------------------------------------------------------

def test_no_context_is_generic_mode():
    ctx = load_context([])
    assert ctx.files == [] and ctx.notes == [] and ctx.policy.source == "generic"


def test_folder_without_files_stays_generic(tmp_path):
    ctx = load(make_ctx(tmp_path, context=None))
    assert ctx.files == [] and ctx.policy.source == "generic"


def test_missing_explicit_folder_fails_closed(tmp_path):
    ctx = load(tmp_path / "does-not-exist")
    assert ctx.policy.source == "locked"
    assert not ctx.policy.retry_enabled and not ctx.policy.allow_external_llm
    assert any("does-not-exist" in note for note in ctx.notes)


# --- provenance and digests ----------------------------------------------------------------

def test_context_file_has_provenance(tmp_path):
    folder = make_ctx(tmp_path)
    ctx = load(folder)
    [entry] = ctx.provenance()
    raw = (folder / "CONTEXT.md").read_bytes()
    assert entry["path"].endswith("CONTEXT.md") and entry["scope"] == "layer 1"
    assert entry["sha256"] == hashlib.sha256(raw).hexdigest() and entry["revision"] is None


def test_digest_is_stable_and_tracks_content(tmp_path):
    first = load(make_ctx(tmp_path, "a")).digest
    assert load(make_ctx(tmp_path, "b")).digest == first  # same content elsewhere
    assert load(tmp_path / "a").digest == first            # reloading
    assert load(make_ctx(tmp_path, "c", context=CONTEXT_MD + "\n- new fact\n")).digest != first


def test_policy_digest_is_recorded(tmp_path):
    ctx = load(make_ctx(tmp_path, policy="version: 1\n"))
    kinds = {e["kind"] for e in ctx.provenance()}
    assert kinds == {"context", "policy"} and ctx.policy.source == "policy"


# --- bounded, text-only, no secrets ----------------------------------------------------------

def test_secret_in_context_is_masked_and_flagged(tmp_path):
    secret = "ghp_" + "a" * 36
    folder = make_ctx(tmp_path, context=CONTEXT_MD + f"\nDeploy token: {secret}\n")
    ctx = load(folder)
    assert secret not in ctx.get_context("") + ctx.get_context("Team context")
    assert any("secret" in note for note in ctx.notes)
    assert any(i.level == "error" and "secret" in i.message for i in lint_context(str(folder), today=TODAY))


def test_oversized_context_is_skipped(tmp_path):
    ctx = load(make_ctx(tmp_path, context="x" * 50_000))
    assert ctx.files == [] and any("too large" in note for note in ctx.notes)


def test_binary_context_is_skipped(tmp_path):
    folder = make_ctx(tmp_path, context=None)
    (folder / "CONTEXT.md").write_bytes(b"\x00\x01binary")
    ctx = load(folder)
    assert ctx.files == [] and any("text" in note for note in ctx.notes)


def test_stale_context_is_flagged(tmp_path):
    old = CONTEXT_MD.replace("2026-11-01", "2025-01-01")
    folder = make_ctx(tmp_path, context=old)
    assert any("last reviewed" in note.lower() for note in load(folder).notes)
    assert not any("last reviewed" in note.lower() for note in load(make_ctx(tmp_path, "fresh")).notes)
    assert any(i.level == "warning" for i in lint_context(str(folder), today=TODAY))


# --- path safety ---------------------------------------------------------------------------

def test_symlinked_context_file_is_rejected(tmp_path):
    outside = tmp_path / "outside.md"
    outside.write_text("# secret notes\n", encoding="utf-8")
    folder = make_ctx(tmp_path, context=None)
    symlink_or_skip(outside, folder / "CONTEXT.md")
    ctx = load(folder)
    assert ctx.files == [] and any("symlink" in note for note in ctx.notes)


def test_symlinked_policy_fails_closed(tmp_path):
    real = tmp_path / "real.yaml"
    real.write_text("version: 1\nretry:\n  enabled: true\n  allowed_steps: [build]\n", encoding="utf-8")
    folder = make_ctx(tmp_path)
    symlink_or_skip(real, folder / "policy.yaml")
    assert load(folder).policy.source == "locked"


@pytest.mark.parametrize("name", ["../CONTEXT", "../../etc/passwd", "/etc/passwd", "..\\x", ".hidden", ""])
def test_runbook_names_cannot_escape(tmp_path, name):
    ctx = load(make_ctx(tmp_path, runbooks={"database.md": "Check DNS first."}))
    assert ctx.get_runbook(name).startswith("error:")


def test_symlinked_runbook_is_refused(tmp_path):
    outside = tmp_path / "notes.md"
    outside.write_text("private", encoding="utf-8")
    folder = make_ctx(tmp_path, runbooks={"database.md": "Check DNS first."})
    symlink_or_skip(outside, folder / "runbooks" / "leak.md")
    assert load(folder).get_runbook("leak").startswith("error:")


def test_runbook_is_read_with_provenance(tmp_path):
    ctx = load(make_ctx(tmp_path, runbooks={"database.md": "Check DNS first."}))
    text = ctx.get_runbook("database")
    assert "Check DNS first." in text and "runbooks/database.md" in text and "sha256:" in text
    assert ctx.get_runbook("missing").startswith("error:")


# --- retrieval for the agent -----------------------------------------------------------------

def test_get_context_lists_sections_then_returns_one(tmp_path):
    ctx = load(make_ctx(tmp_path))
    listing = ctx.get_context("")
    assert "Build and deployment" in listing and "Escalation" in listing
    section = ctx.get_context("escalation")
    assert "backend owner" in section and "migrations" not in section
    assert "not proof" in section.lower() and "sha256:" in section


def test_service_and_environment_files_are_scoped(tmp_path):
    folder = make_ctx(tmp_path)
    (folder / "services").mkdir()
    (folder / "services" / "orders.md").write_text("## Orders\nUses RabbitMQ.\n", encoding="utf-8")
    (folder / "services" / "billing.md").write_text("## Billing\nUses Stripe.\n", encoding="utf-8")
    ctx = load(folder, service="orders")
    scopes = {e["scope"] for e in ctx.provenance()}
    assert scopes == {"layer 1", "service:orders"}
    assert "RabbitMQ" in ctx.get_context("Orders") and "Stripe" not in ctx.get_context("")


def test_conflicting_layers_keep_both_with_their_own_provenance(tmp_path):
    org = make_ctx(tmp_path, "org", context="## Retry\nNever retry deploys.\n")
    repo = make_ctx(tmp_path, "repo", context="## Retry\nDeploys can be retried.\n")
    ctx = load(org, repo)
    text = ctx.get_context("Retry")
    assert "Never retry deploys." in text and "Deploys can be retried." in text
    assert {e["scope"] for e in ctx.provenance()} == {"layer 1", "layer 2"}


def test_agent_reads_context_and_report_records_provenance(tmp_path, monkeypatch):
    scripted(monkeypatch, [
        {"thought": "team notes", "action": "get_context", "args": {"section": "Escalation"}},
        {"thought": "done", "action": "final", "args": {
            "category": "Deployment", "cause": "sync-assets failed.", "fix_hints": ["Ask the backend owner"],
            "evidence": ["L4"], "certainty": "low"}}])
    doctor = Doctor(context=load(make_ctx(tmp_path)))
    diagnosis = doctor.diagnose(UNKNOWN)
    assert diagnosis.agent_trace[0]["action"] == "get_context"
    assert diagnosis.context and diagnosis.context[0]["sha256"]


# --- trusted revision: the PR's working tree cannot change policy -----------------------------

def git(repo, *args):
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
               GIT_COMMITTER_EMAIL="t@t")
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
                          env=env).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    if shutil.which("git") is None:
        pytest.skip("git not installed")
    root = tmp_path / "repo"
    make_ctx(root, ".pipelinedoctor", policy="version: 1\nretry:\n  enabled: false\n")
    git(root, "init", "-q")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "trusted policy")
    return root


def test_trusted_revision_ignores_pr_changes(repo):
    folder = repo / ".pipelinedoctor"
    (folder / "policy.yaml").write_text("version: 1\nretry:\n  enabled: true\n  allowed_steps: [build]\n",
                                        encoding="utf-8")
    untrusted = load(folder)
    trusted = load(folder, revision="HEAD")
    assert untrusted.policy.retry_enabled and not trusted.policy.retry_enabled
    commit = git(repo, "rev-parse", "HEAD")
    assert {e["revision"] for e in trusted.provenance()} == {commit}


def test_unknown_revision_fails_closed(repo):
    ctx = load(repo / ".pipelinedoctor", revision="no-such-branch")
    assert ctx.policy.source == "locked" and any("no-such-branch" in note for note in ctx.notes)


def test_symlink_committed_in_git_is_rejected(repo):
    folder = repo / ".pipelinedoctor"
    (folder / "CONTEXT.md").unlink()
    symlink_or_skip("../../outside.md", folder / "CONTEXT.md")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "link")
    ctx = load(folder, revision="HEAD")
    assert ctx.files == [] and any("symlink" in note for note in ctx.notes)


def test_revision_that_looks_like_an_option_is_refused(repo):
    ctx = load(repo / ".pipelinedoctor", revision="--output=/tmp/x")
    assert ctx.policy.source == "locked"


def test_folder_name_with_wildcards_is_read_literally(tmp_path):
    if shutil.which("git") is None:
        pytest.skip("git not installed")
    root = tmp_path / "repo"
    make_ctx(root, "ctx[1]", policy="version: 1\nretry:\n  enabled: false\n")
    make_ctx(root, "ctx1", policy="version: 1\nretry:\n  enabled: true\n  allowed_steps: [build]\n")
    git(root, "init", "-q")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "two folders")
    ctx = load(root / "ctx[1]", revision="HEAD")
    assert ctx.policy.source == "policy" and not ctx.policy.retry_enabled


def test_unreadable_context_never_stops_the_build(tmp_path, monkeypatch, capsys):
    import pipelinedoctor.cli as cli
    monkeypatch.setattr(cli, "load_context", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("disk on fire")))
    code = cli.main(["run", "--no-llm", "--context", str(tmp_path), "--log-dir", str(tmp_path / "logs"), "--",
                     sys.executable, "-c", "import sys; sys.exit(9)"])
    assert code == 9 and "disk on fire" in capsys.readouterr().err


def test_text_report_shows_context_provenance(tmp_path):
    from pipelinedoctor.report import to_markdown, to_text
    doctor = Doctor(context=load(make_ctx(tmp_path, policy="version: 1\n")))
    diagnosis = doctor.diagnose(str(Path(__file__).resolve().parent.parent / "sample_logs" / "docker_disk_full.log"),
                                use_llm=False)
    assert "Team context used:" in to_text(diagnosis) and "sha256:" in to_markdown(diagnosis)
