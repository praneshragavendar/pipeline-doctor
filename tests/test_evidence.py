"""A05: pick the error that actually failed the build, keep line numbers, bound the input."""

import time

from pipelinedoctor import investigator, log_reader
from pipelinedoctor.agents import Doctor
from pipelinedoctor.cli import main
from pipelinedoctor.runner import RetryPolicy, run_with_healing

RECOVERED_THEN_COMPILE = """\
[INFO] Downloading org/example/lib/1.4.2/lib-1.4.2.jar
[WARN] 503 Service Unavailable from repo.example.com, retrying
[INFO] Downloaded org/example/lib/1.4.2/lib-1.4.2.jar
[INFO] Compiling 42 source files
[ERROR] /src/App.java:[12,5] error: cannot find symbol
[INFO] BUILD FAILURE
"""


def write(tmp_path, text, name="build.log", encoding="utf-8"):
    path = tmp_path / name
    path.write_bytes(text.encode(encoding))
    return str(path)


def test_recovered_network_error_does_not_beat_a_later_compile_error(tmp_path):
    d = Doctor().diagnose(write(tmp_path, RECOVERED_THEN_COMPILE), use_llm=False)
    assert d.rule_id == "JAVA_COMPILE_ERROR"
    assert any("TRANSIENT_NETWORK_ERROR" in n and "earlier" in n for n in d.notes)


def test_run_does_not_retry_when_the_network_error_had_recovered(tmp_path):
    import sys
    script = tmp_path / "b.py"
    script.write_text("import sys\nprint(" + repr(RECOVERED_THEN_COMPILE) + ")\nsys.exit(1)\n", encoding="utf-8")
    result = run_with_healing([sys.executable, str(script)], Doctor(), tmp_path / "run",
                              policy=RetryPolicy(enabled=True, jitter=False), use_llm=False, sleep=lambda s: None)
    assert len(result.attempts) == 1 and result.diagnosis.rule_id == "JAVA_COMPILE_ERROR"


def test_transient_error_at_the_end_is_still_transient(tmp_path):
    text = "[INFO] Compiling\n[INFO] Uploading artifact\nerror: Connection reset by peer\n"
    assert Doctor().diagnose(write(tmp_path, text), use_llm=False).rule_id == "TRANSIENT_NETWORK_ERROR"


def test_evidence_keeps_line_numbers(tmp_path):
    d = Doctor().diagnose(write(tmp_path, RECOVERED_THEN_COMPILE), use_llm=False)
    assert d.evidence_lines == [5]


def test_clean_log_is_unknown_not_guessed(tmp_path):
    d = Doctor().diagnose(write(tmp_path, "[INFO] Compiling\n[INFO] BUILD SUCCESS\n"), use_llm=False)
    assert d.status == "unknown" and d.rule_id is None


def test_utf16_log_is_read(tmp_path):
    d = Doctor().diagnose(write(tmp_path, "error: Connection reset by peer\n", encoding="utf-16"), use_llm=False)
    assert d.rule_id == "TRANSIENT_NETWORK_ERROR"


def test_very_long_lines_are_cut_and_noted(tmp_path):
    d = Doctor().diagnose(write(tmp_path, "x" * 50_000 + "\nerror: Connection reset by peer\n"), use_llm=False)
    assert d.rule_id == "TRANSIENT_NETWORK_ERROR"
    assert any("shortened" in n for n in d.notes)


def test_huge_log_keeps_the_end_and_is_noted(tmp_path, monkeypatch):
    monkeypatch.setattr(log_reader, "MAX_LOG_BYTES", 1000)
    text = "[INFO] noise line\n" * 500 + "Foo.java:3: error: cannot find symbol\n"
    d = Doctor().diagnose(write(tmp_path, text), use_llm=False)
    assert d.rule_id == "JAVA_COMPILE_ERROR"
    assert any("truncated" in n for n in d.notes)


def test_search_log_tool_treats_patterns_as_plain_text():
    text = "a" * 5000 + "!\nERROR (boom) here\n"
    started = time.monotonic()
    out = investigator.tool_search_log(text, "(a+)+$")  # catastrophic as a regex
    assert time.monotonic() - started < 1 and "no lines match" in out
    assert "2: ERROR (boom) here" in investigator.tool_search_log(text, "(boom")


def test_json_report_includes_notes_and_line_numbers(tmp_path, capsys):
    import json
    main(["analyze", write(tmp_path, RECOVERED_THEN_COMPILE), "--format", "json", "--no-llm"])
    data = json.loads(capsys.readouterr().out)
    assert data["evidence_lines"] == [5] and data["notes"]
