"""Tests for the investigator agent loop, using a scripted fake LLM (no real model)."""

import json
from pathlib import Path

import pytest

from pipelinedoctor import investigator, llm
from pipelinedoctor.agents import Doctor
from pipelinedoctor.knowledge import KnowledgeBase, load_incidents
from pipelinedoctor.report import to_markdown, to_text

SAMPLES = Path(__file__).resolve().parent.parent / "sample_logs"
UNKNOWN = str(SAMPLES / "unknown_custom_tool.log")


def scripted(monkeypatch, replies):
    """Make llm.chat return the given replies in order and record the prompts it was sent."""
    monkeypatch.setenv("PIPELINEDOCTOR_LLM", "ollama")
    prompts = []
    queue = list(replies)

    def fake_chat(prompt, timeout=None, system=None):
        # Recorded as one string: instructions first, then the data the model was given.
        prompts.append(f"{system}\n\n{prompt}" if system else prompt)
        reply = queue.pop(0) if queue else queue_last[0]
        return reply if isinstance(reply, str) else json.dumps(reply)

    queue_last = [replies[-1] if isinstance(replies[-1], str) else json.dumps(replies[-1])]
    monkeypatch.setattr(llm, "chat", fake_chat)
    return prompts


def test_agent_investigates_with_tools_then_diagnoses(monkeypatch):
    prompts = scripted(monkeypatch, [
        {"thought": "find the status code", "action": "search_log", "args": {"pattern": "QX-417"}},
        {"thought": "read around it", "action": "read_lines", "args": {"start": 3, "end": 6}},
        {"thought": "done", "action": "final", "args": {
            "category": "Deployment / Asset sync", "cause": "sync-assets returned QX-417 and triggered a rollback.",
            "fix_hints": ["Look up QX-417 in deploy-helper docs", "Re-run sync-assets with verbose logs"],
            "evidence": ["L4", "L5"], "certainty": "high"}},
    ])
    diagnosis = Doctor().diagnose(UNKNOWN)

    assert diagnosis.status == "diagnosed"
    assert diagnosis.source == "agent"
    assert diagnosis.llm.startswith("ollama:")
    assert diagnosis.certainty == "medium"  # a model's "high" is capped
    assert diagnosis.evidence_lines == [4, 5] and diagnosis.investigation["outcome"] == "diagnosed"
    assert [s["action"] for s in diagnosis.agent_trace] == ["search_log", "read_lines", "final"]
    assert "QX-417" in diagnosis.agent_trace[0]["result"]
    # The agent sees the result of each tool call in its next prompt.
    assert "QX-417" in prompts[1] and "rollback triggered" in prompts[2]


def test_agent_must_answer_when_tool_budget_is_used(monkeypatch):
    calls = [{"thought": "look", "action": "search_log", "args": {"pattern": "error"}}] * investigator.MAX_TOOL_CALLS
    final = {"thought": "ok", "action": "final", "args": {"category": "X", "cause": "y", "fix_hints": ["a"], "evidence": ["L4"], "certainty": "medium"}}
    prompts = scripted(monkeypatch, calls + [final])
    diagnosis = Doctor().diagnose(UNKNOWN)
    assert diagnosis.source == "agent"
    assert len(diagnosis.agent_trace) == investigator.MAX_TOOL_CALLS + 1
    assert 'reply with action "final" now' in prompts[-1]


def test_agent_that_never_answers_falls_back_to_one_shot(monkeypatch):
    # Always asks for another tool, even after the budget is gone.
    scripted(monkeypatch, [{"thought": "more", "action": "search_log", "args": {"pattern": "x"}}])
    monkeypatch.setattr(llm, "diagnose", lambda e, i, **k: {"category": "C", "cause": "c", "fix_hints": ["h"],
                                                            "evidence": ["L6"], "certainty": "low",
                                                            "alternatives": [], "missing_evidence": []})
    diagnosis = Doctor().diagnose(UNKNOWN)
    assert diagnosis.source == "llm"
    assert len(diagnosis.agent_trace) == investigator.MAX_TOOL_CALLS


def test_agent_recovers_from_one_bad_reply(monkeypatch):
    scripted(monkeypatch, [
        "sorry, I am not sure",
        {"thought": "ok", "action": "final", "args": {"category": "C", "cause": "c", "fix_hints": ["h"], "evidence": ["L4"], "certainty": "medium"}},
    ])
    assert Doctor().diagnose(UNKNOWN).source == "agent"


def test_known_failures_never_call_the_llm(monkeypatch):
    monkeypatch.setenv("PIPELINEDOCTOR_LLM", "ollama")

    def fail(*a, **k):
        raise AssertionError("LLM must not be called for a rule match")

    monkeypatch.setattr(llm, "chat", fail)
    diagnosis = Doctor().diagnose(str(SAMPLES / "docker_disk_full.log"))
    assert diagnosis.source == "rules" and diagnosis.agent_trace == []


def test_reports_show_the_investigation(monkeypatch):
    scripted(monkeypatch, [
        {"thought": "check | pipes", "action": "search_log", "args": {"pattern": "rollback"}},
        {"thought": "done", "action": "final", "args": {"category": "C", "cause": "c", "fix_hints": ["h"], "evidence": ["L4"], "certainty": "medium"}},
    ])
    diagnosis = Doctor().diagnose(UNKNOWN)
    assert "How the agent investigated" in to_text(diagnosis)
    markdown = to_markdown(diagnosis)
    assert "| 1 | `search_log`" in markdown and "check \\| pipes" in markdown


def test_parse_action_accepts_top_level_final_and_rejects_unknown_tools():
    action, args, _ = investigator.parse_action(
        '{"action": "final", "cause": "c", "category": "k", "fix_hints": ["h"], "evidence": ["L1"], "certainty": "low"}')
    assert action == "final" and args["cause"] == "c"
    with pytest.raises(investigator.AgentError):
        investigator.parse_action('{"action": "rm_rf", "args": {}}')
    with pytest.raises(investigator.AgentError):
        investigator.parse_action("no json here")


def test_tools_are_safe_with_bad_input():
    text = "line one\nERROR (boom) here\nline three"
    assert "L2: ERROR (boom) here" in investigator.tool_search_log(text, "(boom")  # invalid regex is escaped
    assert "no lines match" in investigator.tool_search_log(text, "missing")
    assert investigator.tool_read_lines(text, 2, 999).splitlines() == ["L2: ERROR (boom) here", "L3: line three"]
    assert "must be line numbers" in investigator.tool_read_lines(text, "a", "b")
    assert "only has 3 lines" in investigator.tool_read_lines(text, 10, 20)
    kb = KnowledgeBase(load_incidents())
    assert "required" in investigator.tool_search_incidents(kb, "")
    assert "INC-" in investigator.tool_search_incidents(kb, "msvc toolset v143 build tools")


def test_numbered_error_lines():
    text = "ok\nERROR one\nok\nERROR two"
    assert investigator.numbered_error_lines(text, ["ERROR one", "ERROR two"]) == ["L2: ERROR one", "L4: ERROR two"]


def test_repeated_tool_calls_are_not_rerun(monkeypatch):
    same = {"thought": "again", "action": "search_log", "args": {"pattern": "rollback"}}
    final = {"thought": "ok", "action": "final", "args": {"category": "C", "cause": "c", "fix_hints": ["h"], "evidence": ["L4"], "certainty": "medium"}}
    scripted(monkeypatch, [same, same, final])
    diagnosis = Doctor().diagnose(UNKNOWN)
    assert diagnosis.agent_trace[1]["result"].startswith("You already ran this exact call in step 1")


def test_prompt_forbids_unsafe_fixes():
    state = {"text": "Error: Error acquiring the state lock", "errors": [], "similar": [], "agent_trace": []}
    prompt = investigator.build_agent_prompt(state)
    assert "-lock=false" in prompt and "Never repeat a tool call" in prompt


def test_final_answer_without_fix_hints_is_rejected_once(monkeypatch):
    empty = {"thought": "done", "action": "final", "args": {"category": "C", "cause": "c", "fix_hints": [], "evidence": ["L4"], "certainty": "medium"}}
    good = {"thought": "done", "action": "final", "args": {"category": "C", "cause": "c", "fix_hints": ["check X"], "evidence": ["L4"], "certainty": "medium"}}
    prompts = scripted(monkeypatch, [empty, good])
    diagnosis = Doctor().diagnose(UNKNOWN)
    assert diagnosis.source == "agent" and diagnosis.fix_hints == ["check X"]
    assert len(prompts) == 2


def test_prompt_includes_context_around_first_error():
    text = "\n".join(f"line {n}" for n in range(1, 30)).replace("line 15", "Error: state lock")
    state = {"text": text, "errors": ["Error: state lock"], "similar": [], "agent_trace": []}
    prompt = investigator.build_agent_prompt(state)
    assert "L7: line 7" in prompt and "L23: line 23" in prompt and "Write everything" in prompt
