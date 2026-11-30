import pytest

from pipelinedoctor import llm


def test_parse_reply_extracts_json_from_text():
    reply = ('Here you go: {"category": "Network", "cause": "DNS failed", "fix_hints": ["check DNS"], '
             '"evidence": ["L3"], "certainty": "medium"}')
    result = llm.parse_reply(reply)
    assert result["category"] == "Network" and result["fix_hints"] == ["check DNS"] and result["evidence"] == ["L3"]


def test_parse_reply_rejects_a_numeric_confidence():
    reply = '{"category": "x", "cause": "y", "fix_hints": ["h"], "evidence": ["L1"], "confidence": 0.99}'
    with pytest.raises(llm.LLMMalformed, match="certainty"):
        llm.parse_reply(reply)


def test_parse_reply_rejects_wrong_types():
    reply = '{"category": "x", "cause": "y", "fix_hints": "one hint", "evidence": ["L1"], "certainty": "low"}'
    with pytest.raises(llm.LLMMalformed, match="fix_hints"):
        llm.parse_reply(reply)


def test_parse_reply_rejects_non_json():
    with pytest.raises(llm.LLMUnavailable):
        llm.parse_reply("I think it is a network problem")


def test_diagnose_without_key_raises(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with pytest.raises(llm.LLMUnavailable):
        llm.diagnose(["error"], [])


def test_prompt_contains_errors_and_incidents():
    from pipelinedoctor.models import Incident

    incident = Incident(id="INC-X", title="Old fix", symptoms="s", root_cause="rc", fix="do this")
    prompt = llm.build_prompt(["fatal: boom"], [incident])
    assert "fatal: boom" in prompt and "do this" in prompt
