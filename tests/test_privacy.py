"""A06: secrets are masked before prompts, reports and summaries; external AI is opt-in."""

import json

import pytest

from pipelinedoctor import llm, redact
from pipelinedoctor.agents import Doctor
from pipelinedoctor.cli import EXIT_INPUT_ERROR, main
from pipelinedoctor.log_reader import LogReadError

SECRETS = {
    "aws": "AKIAIOSFODNN7EXAMPLE",
    "github": "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8",
    "password": "hunter2-very-secret",
    "bearer": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.c2lnbmF0dXJlLXZhbHVl",
    "url": "s3cr3tPass",
    "anthropic": "sk-ant-api03-" + "x" * 40,
}

LOG = f"""\
export AWS_ACCESS_KEY_ID={SECRETS['aws']}
git clone https://{SECRETS['github']}@github.com/org/repo.git
db.password={SECRETS['password']}
curl -H "Authorization: Bearer {SECRETS['bearer']}" https://api.example.com
Pushing to https://deploy:{SECRETS['url']}@registry.example.com/app
ANTHROPIC_API_KEY={SECRETS['anthropic']}
-----BEGIN RSA PRIVATE KEY-----
MIIEowIBAAKCAQEAsecretkeymaterial
-----END RSA PRIVATE KEY-----
error: Permission denied (publickey)
"""


def write(tmp_path, text=LOG):
    path = tmp_path / "secret.log"
    path.write_text(text, encoding="utf-8")
    return str(path)


def assert_clean(output):
    for name, value in SECRETS.items():
        assert value not in output, f"{name} secret leaked"
    assert "secretkeymaterial" not in output


@pytest.mark.parametrize("fmt", ["text", "json", "markdown", "junit"])
def test_reports_never_contain_secrets(tmp_path, capsys, fmt):
    main(["analyze", write(tmp_path), "--format", fmt, "--no-llm"])
    out = capsys.readouterr().out
    assert_clean(out)
    assert "[REDACTED" in out or fmt == "junit" or "Permission denied" in out


def test_redaction_keeps_the_useful_part_of_the_line():
    masked = redact.redact(LOG)
    assert_clean(masked)
    assert "https://deploy:[REDACTED]@registry.example.com/app" in masked
    assert "error: Permission denied (publickey)" in masked


def test_prompt_sent_to_the_llm_has_no_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("PIPELINEDOCTOR_LLM", "ollama")
    prompts = []

    def fake_chat(prompt, timeout=None, system=None):
        prompts.append(f"{system}\n{prompt}")
        return json.dumps({"thought": "done", "action": "final", "args": {
            "category": "Auth", "cause": "Key rejected.", "fix_hints": ["check the deploy key"], "evidence": ["L1"],
            "certainty": "low"}})
    monkeypatch.setattr(llm, "chat", fake_chat)
    text = LOG.replace("error: Permission denied (publickey)", "QX-417 unexpected failure")
    d = Doctor().diagnose(write(tmp_path, text))
    assert prompts and d.source == "agent"
    assert_clean("\n".join(prompts))
    assert_clean(json.dumps(d.to_dict()))


def test_values_of_listed_env_vars_are_redacted(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("MY_DB_PASS", "plain-looking-value-123")
    monkeypatch.setenv("PIPELINEDOCTOR_REDACT_ENV", "MY_DB_PASS")
    main(["analyze", write(tmp_path, "connecting with plain-looking-value-123\nerror: Permission denied\n"),
          "--format", "json", "--no-llm"])
    assert "plain-looking-value-123" not in capsys.readouterr().out


def test_external_ai_needs_explicit_opt_in(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    assert llm.provider() is None  # a key alone no longer sends logs to an external service
    monkeypatch.setenv("PIPELINEDOCTOR_LLM", "anthropic")
    assert llm.provider() == "anthropic"


def test_redaction_failure_stops_the_diagnosis(tmp_path, monkeypatch, capsys):
    called = []
    monkeypatch.setenv("PIPELINEDOCTOR_LLM", "ollama")
    monkeypatch.setattr(llm, "chat", lambda *a, **k: called.append(1) or "{}")

    def broken(text):
        raise RuntimeError("bad pattern")
    doctor = Doctor()
    monkeypatch.setattr(redact, "redact", broken)
    with pytest.raises(LogReadError, match="redact"):
        doctor.diagnose(write(tmp_path))
    assert main(["analyze", write(tmp_path), "--no-llm"]) == EXIT_INPUT_ERROR
    assert not called


def test_run_report_masks_secrets_in_the_command_line(tmp_path, capsys):
    import sys
    code = main(["run", "--no-llm", "--format", "json", "--log-dir", str(tmp_path / "l"), "--",
                 sys.executable, "-c", "pass", f"--password={SECRETS['password']}"])
    out = capsys.readouterr().out
    assert code == 0 and SECRETS["password"] not in out and "[REDACTED]" in out
