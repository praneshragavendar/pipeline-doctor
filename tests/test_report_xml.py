import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from pipelinedoctor.cli import main

SAMPLES = Path(__file__).resolve().parent.parent / "sample_logs"


@pytest.fixture(autouse=True)
def no_api_key(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)


def test_junit_xml_is_valid_and_counts_results(capsys):
    main([
        "analyze",
        str(SAMPLES / "gha_pytest_failure.log"),
        str(SAMPLES / "unknown_custom_tool.log"),
        "--format", "junit", "--no-llm",
    ])
    root = ET.fromstring(capsys.readouterr().out.split("\n", 1)[1])
    assert root.tag == "testsuite"
    assert root.get("tests") == "2"
    assert root.get("failures") == "1"
    assert root.get("errors") == "1"
    failure = root.find("testcase/failure")
    assert failure.get("type") == "TEST_FAILURE"
    assert "How to fix" in failure.text


def test_junit_escapes_special_characters(tmp_path, capsys):
    log = tmp_path / "special.log"
    log.write_text('Permission denied: <file name="a&b">\n', encoding="utf-8")
    main(["analyze", str(log), "--format", "junit"])
    root = ET.fromstring(capsys.readouterr().out.split("\n", 1)[1])
    assert '<file name="a&b">' in root.find("testcase/failure").text


def test_junit_stays_valid_with_terminal_colour_codes(tmp_path, capsys):
    log = tmp_path / "ansi.log"
    log.write_text("\x1b[31mPermission denied\x1b[0m: /opt/app \x00\x07\n", encoding="utf-8")
    main(["analyze", str(log), "--format", "junit", "--no-llm"])
    root = ET.fromstring(capsys.readouterr().out.split("\n", 1)[1])
    assert "Permission denied" in root.find("testcase/failure").text


def test_markdown_evidence_cannot_break_out_of_its_code_block(tmp_path):
    from pipelinedoctor.agents import Doctor
    from pipelinedoctor.report import to_markdown
    log = tmp_path / "fence.log"
    log.write_text("Permission denied ``` **injected** <script>\n", encoding="utf-8")
    md = to_markdown(Doctor().diagnose(str(log), use_llm=False))
    fence = md.split("<summary>Evidence</summary>\n\n", 1)[1].split("\n", 1)[0]
    assert set(fence) == {"`"} and len(fence) > 3
