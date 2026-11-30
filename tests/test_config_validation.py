"""A01: the runtime loader and `lint` share one strict schema; nothing is silently coerced."""

import pytest

from pipelinedoctor.cli import EXIT_INPUT_ERROR, main
from pipelinedoctor.knowledge import KnowledgeBaseError, load_incidents
from pipelinedoctor.linter import lint_rules
from pipelinedoctor.rules_engine import RulesError, load_rules

GOOD_RULE = """  - id: GOOD_RULE
    category: c
    severity: low
    patterns: ['a long enough pattern']
    cause: x
    fix_hints: [a, b]
"""


def write(tmp_path, text, name="rules.yaml"):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return str(path)


@pytest.mark.parametrize("text, message", [
    ("- just a list\n", "top level must be a mapping"),
    ("rules: []\n", "no 'rules:' list"),
    ("rules:\n" + GOOD_RULE + GOOD_RULE, "duplicate id"),
    ("rules:\n" + GOOD_RULE.replace("['a long enough pattern']", "['(unclosed']"), "invalid regex"),
    ("rules:\n" + GOOD_RULE.replace("['a long enough pattern']", "['']"), "non-empty text"),
    ("rules:\n" + GOOD_RULE.replace("['a long enough pattern']", "'not a list'"), "must be a list"),
    ("rules:\n" + GOOD_RULE + "    retryable: 'false'\n", "retryable"),
    ("rules:\n" + GOOD_RULE + "    priority: true\n", "priority"),
    ("rules:\n" + GOOD_RULE.replace("category: c", "category: 5"), "'category' must be text"),
    ("rules:\n" + GOOD_RULE.replace("fix_hints: [a, b]", "fix_hints: [a, 3]"), "fix_hints"),
])
def test_bad_rules_rejected_by_both_lint_and_runtime(tmp_path, text, message):
    path = write(tmp_path, text)
    assert any(message in i.message and i.level == "error" for i in lint_rules(path))
    with pytest.raises(RulesError, match="invalid|not valid"):
        load_rules(path)


def test_quoted_false_is_not_treated_as_true(tmp_path):
    # Before A01, bool("false") == True made this rule retryable.
    path = write(tmp_path, "rules:\n" + GOOD_RULE + "    retryable: 'false'\n")
    with pytest.raises(RulesError):
        load_rules(path)


def test_valid_rules_keep_real_booleans(tmp_path):
    rule = load_rules(write(tmp_path, "rules:\n" + GOOD_RULE + "    retryable: true\n"))[0]
    assert rule.retryable is True and rule.priority == 50


def test_flag_beats_env_for_rules(tmp_path, monkeypatch):
    monkeypatch.setenv("PIPELINEDOCTOR_RULES", str(tmp_path / "missing.yaml"))
    assert load_rules(write(tmp_path, "rules:\n" + GOOD_RULE))[0].id == "GOOD_RULE"
    with pytest.raises(RulesError, match="not found"):
        load_rules()


def test_env_kb_must_exist(tmp_path, monkeypatch):
    monkeypatch.setenv("PIPELINEDOCTOR_KB", str(tmp_path / "missing.yaml"))
    with pytest.raises(KnowledgeBaseError):
        load_incidents()


def test_invalid_kb_shape_rejected(tmp_path):
    path = write(tmp_path, "incidents:\n  - id: INC-001\n    title: t\n    symptoms: [not, text]\n"
                           "    root_cause: r\n    fix: f\n", "kb.yaml")
    with pytest.raises(KnowledgeBaseError, match="symptoms"):
        load_incidents(path)


def test_cli_reports_bad_config_as_input_error(tmp_path, capsys):
    log = write(tmp_path, "some log\n", "build.log")
    code = main(["analyze", log, "--no-llm", "--rules", write(tmp_path, "- not a mapping\n")])
    assert code == EXIT_INPUT_ERROR
    assert "invalid" in capsys.readouterr().err
