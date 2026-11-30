"""A08: policy schema v1, layering that can only tighten, and enforcement at each boundary."""

import json
from pathlib import Path

import pytest
import yaml

from pipelinedoctor import agents, llm
from pipelinedoctor.agents import Doctor
from pipelinedoctor.cli import main
from pipelinedoctor.context import load_context
from pipelinedoctor.policy import GENERIC, check_policy_data, resolve_policy

from test_agent import UNKNOWN, scripted
from test_runner import FLAKY, script

EXAMPLE = Path(__file__).resolve().parent.parent / "engineering-skills" / "examples" / ".pipelinedoctor"

GRANT = {
    "version": 1,
    "investigation": {"max_tool_calls": 5, "max_llm_calls": 6, "allow_external_llm": False},
    "retry": {"enabled": True, "allowed_steps": ["build", "test"], "denied_steps": ["deploy"],
              "max_attempts": 3, "max_elapsed_seconds": 300},
}


def errors(data):
    return [i.message for i in check_policy_data(data, "policy.yaml") if i.level == "error"]


def ctx_dir(tmp_path, name, policy):
    folder = tmp_path / name
    folder.mkdir()
    (folder / "policy.yaml").write_text(policy if isinstance(policy, str) else yaml.safe_dump(policy), encoding="utf-8")
    return str(folder)


# --- schema --------------------------------------------------------------------------------

def test_example_policy_is_valid():
    data = yaml.safe_load((EXAMPLE / "policy.yaml").read_text(encoding="utf-8"))
    assert check_policy_data(data, "policy.yaml") == []


@pytest.mark.parametrize("data, expected", [
    ({"investigation": {}}, "version"),
    ({"version": 2}, "version"),
    ({"version": 1, "retry": {"enabled": "true"}}, "true or false"),
    ({"version": 1, "investigation": {"max_tool_calls": -1}}, "max_tool_calls"),
    ({"version": 1, "investigation": {"max_llm_calls": True}}, "max_llm_calls"),
    ({"version": 1, "investigation": {"allowed_tools": ["run_shell"]}}, "run_shell"),
    ({"version": 1, "execution": {"mode": "auto_fix"}}, "diagnose_only"),
    ({"version": 1, "retry": {"enabld": True}}, "enabld"),
    ({"version": 1, "surprise": {}}, "surprise"),
    ({"version": 1, "retry": {"allowed_steps": ["build"], "denied_steps": ["build"]}}, "both allowed and denied"),
    ({"version": 1, "scopes": {"services": {"api": {"version": 1}}}}, "version"),
    ({"version": 1, "scopes": {"teams": {}}}, "teams"),
    ({"version": 1, "redaction": {"env_vars": ["not a name"]}}, "env_vars"),
])
def test_malformed_policies_are_rejected(data, expected):
    found = errors(data)
    assert found and any(expected in message for message in found), found


# --- layering: deny wins, allow lists intersect, budgets take the minimum ---------------------

def test_child_layer_can_only_tighten():
    child = {"version": 1,
             "investigation": {"max_tool_calls": 9, "max_llm_calls": 2, "allow_external_llm": True},
             "retry": {"allowed_steps": ["build", "package"], "denied_steps": ["test"], "max_attempts": 5}}
    policy = resolve_policy([("org", GRANT), ("repo", child)])
    assert policy.max_tool_calls == 5 and policy.max_llm_calls == 2  # minimum budgets
    assert policy.allow_external_llm is False                        # deny wins
    assert policy.allowed_steps == frozenset({"build"})             # intersection
    assert policy.denied_steps == frozenset({"deploy", "test"})     # union
    assert policy.max_attempts == 3
    notes = " ".join(policy.notes)
    assert "allow_external_llm" in notes and "package" in notes      # every refusal is explained


def test_missing_section_in_child_inherits_parent():
    policy = resolve_policy([("org", GRANT), ("repo", {"version": 1})])
    assert policy.retry_enabled and policy.allowed_steps == frozenset({"build", "test"})


def test_first_policy_grants_only_what_it_says():
    policy = resolve_policy([("repo", {"version": 1})])
    assert not policy.retry_enabled and not policy.allow_external_llm and policy.allowed_steps == frozenset()


def test_service_and_environment_scopes_tighten():
    data = dict(GRANT, scopes={
        "services": {"orders": {"retry": {"allowed_steps": ["build"]}}},
        "environments": {"production": {"retry": {"enabled": False}}, "staging": {"retry": {"enabled": True}}},
    })
    staging = resolve_policy([("repo", data)], service="orders", environment="staging")
    assert staging.retry_enabled and staging.allowed_steps == frozenset({"build"})
    production = resolve_policy([("repo", data)], service="orders", environment="production")
    assert not production.retry_enabled


def test_scope_cannot_grant_what_the_base_denies():
    data = {"version": 1, "retry": {"enabled": False},
            "scopes": {"services": {"orders": {"retry": {"enabled": True, "allowed_steps": ["build"]}}}}}
    policy = resolve_policy([("repo", data)], service="orders")
    assert not policy.retry_enabled and policy.allowed_steps == frozenset()


@pytest.mark.parametrize("service", [None, "unknown-service"])
def test_scopes_need_an_explicit_known_selection(service):
    data = dict(GRANT, scopes={"services": {"orders": {}}})
    policy = resolve_policy([("repo", data)], service=service)
    assert not policy.retry_enabled and not policy.allow_external_llm  # not guessed: fail closed
    assert any("--service" in note for note in policy.notes)


# --- retry boundary --------------------------------------------------------------------------

def test_generic_mode_keeps_the_allow_retry_rule():
    assert GENERIC.retry_refusal(step=None, declared_repeatable=False)
    assert GENERIC.retry_refusal(step=None, declared_repeatable=True) is None


ORG_WITH_DEPLOY = dict(GRANT, retry=dict(GRANT["retry"], allowed_steps=["build", "deploy"], denied_steps=[]))
REPO_DENIES_DEPLOY = {"version": 1, "retry": {"denied_steps": ["deploy"]}}


@pytest.mark.parametrize("layers, step, declared, expected", [
    ([{"version": 1}], "build", True, "retry.enabled"),
    ([GRANT], None, True, "--step"),
    ([GRANT], "lint", True, "allowed_steps"),
    ([ORG_WITH_DEPLOY, REPO_DENIES_DEPLOY], "deploy", True, "denied_steps"),
    ([GRANT], "build", False, "--allow-retry"),
])
def test_retry_refusals_explain_why(layers, step, declared, expected):
    policy = resolve_policy([(f"layer {n}", data) for n, data in enumerate(layers, start=1)])
    reason = policy.retry_refusal(step=step, declared_repeatable=declared)
    assert reason and expected in reason


def test_retry_allowed_when_policy_step_and_declaration_agree():
    assert resolve_policy([("repo", GRANT)]).retry_refusal(step="build", declared_repeatable=True) is None


def run_cli(tmp_path, capsys, *args):
    code = main(["run", "--format", "json", "--no-llm", "--backoff", "0", "--log-dir", str(tmp_path / "logs"), *args])
    captured = capsys.readouterr()
    return code, json.loads(captured.out), captured.err


def test_policy_allows_retry_for_the_named_step(tmp_path, capsys):
    folder = ctx_dir(tmp_path, "ctx", GRANT)
    code, out, _ = run_cli(tmp_path, capsys, "--context", folder, "--step", "build", "--allow-retry", "--",
                           *script(tmp_path, FLAKY))
    assert code == 0 and out["healed"] and len(out["attempts"]) == 2


def test_policy_without_retry_overrides_allow_retry(tmp_path, capsys):
    folder = ctx_dir(tmp_path, "ctx", {"version": 1})
    code, out, _ = run_cli(tmp_path, capsys, "--context", folder, "--step", "build", "--allow-retry", "--",
                           *script(tmp_path, FLAKY))
    assert code == 1 and len(out["attempts"]) == 1
    assert "retry.enabled" in out["attempts"][0]["detail"]


def test_policy_max_attempts_caps_cli_retries(tmp_path, capsys):
    body = "import sys\nprint('ETIMEDOUT while fetching')\nsys.exit(7)\n"
    folder = ctx_dir(tmp_path, "ctx", dict(GRANT, retry=dict(GRANT["retry"], max_attempts=2)))
    code, out, _ = run_cli(tmp_path, capsys, "--context", folder, "--step", "build", "--allow-retry",
                           "--max-retries", "5", "--", *script(tmp_path, body))
    assert code == 7 and len(out["attempts"]) == 2


def test_malformed_policy_fails_closed_but_keeps_the_exit_code(tmp_path, capsys):
    folder = ctx_dir(tmp_path, "ctx", "version: 1\nretry:\n  enabled: 'yes'\n")
    code, out, err = run_cli(tmp_path, capsys, "--context", folder, "--allow-retry", "--", *script(tmp_path, FLAKY))
    assert code == 1 and len(out["attempts"]) == 1
    assert "policy" in err.lower() and "retr" in out["attempts"][0]["detail"]


# --- investigation boundary: tools, model calls, deadline, egress ----------------------------

def doctor_with(tmp_path, data):
    return Doctor(context=load_context([ctx_dir(tmp_path, "ctx", data)]))


FINAL = {"thought": "done", "action": "final", "args": {
    "category": "Deployment", "cause": "sync-assets failed with QX-417.", "fix_hints": ["Check QX-417"],
    "evidence": ["L4"], "certainty": "low"}}


def test_disallowed_tool_is_refused_at_dispatch(tmp_path, monkeypatch):
    prompts = scripted(monkeypatch, [
        {"thought": "read", "action": "read_lines", "args": {"start": 1, "end": 5}}, FINAL])
    doctor = doctor_with(tmp_path, {"version": 1, "investigation": {"allowed_tools": ["search_log"]}})
    diagnosis = doctor.diagnose(UNKNOWN)
    step = diagnosis.agent_trace[0]
    assert step["action"] == "read_lines" and "not allowed" in step["result"]
    assert "deploy-helper" not in step["result"]  # no log lines came back
    assert "read_lines" not in prompts[0].split("Facts about the log")[0]  # not offered either


def test_tool_call_budget_comes_from_policy(tmp_path, monkeypatch):
    scripted(monkeypatch, [
        {"thought": "a", "action": "search_log", "args": {"pattern": "QX-417"}},
        {"thought": "b", "action": "search_log", "args": {"pattern": "rollback"}},
        FINAL, FINAL])
    doctor = doctor_with(tmp_path, {"version": 1, "investigation": {"max_tool_calls": 1}})
    diagnosis = doctor.diagnose(UNKNOWN)
    assert [s["action"] for s in diagnosis.agent_trace] == ["search_log", "final"]


def test_model_call_budget_stops_the_agent(tmp_path, monkeypatch):
    prompts = scripted(monkeypatch, [{"thought": "a", "action": "search_log", "args": {"pattern": f"x{i}"}}
                                     for i in range(10)])
    doctor = doctor_with(tmp_path, {"version": 1, "investigation": {"max_llm_calls": 2}})
    diagnosis = doctor.diagnose(UNKNOWN)
    assert len(prompts) == 2 and diagnosis.status == "unknown"
    assert any("max_llm_calls" in hint for hint in diagnosis.fix_hints)


def test_investigation_deadline_stops_model_calls(tmp_path, monkeypatch):
    ticks = iter([0.0] + [100.0] * 50)
    monkeypatch.setattr(agents, "_now", lambda: next(ticks))
    prompts = scripted(monkeypatch, [FINAL])
    doctor = doctor_with(tmp_path, {"version": 1, "investigation": {"max_duration_seconds": 30}})
    diagnosis = doctor.diagnose(UNKNOWN)
    assert prompts == [] and any("max_duration_seconds" in hint for hint in diagnosis.fix_hints)


def test_external_ai_is_blocked_by_policy_even_when_opted_in(tmp_path, monkeypatch):
    prompts = scripted(monkeypatch, [FINAL])
    monkeypatch.setenv("PIPELINEDOCTOR_LLM", "anthropic")
    doctor = doctor_with(tmp_path, {"version": 1, "investigation": {"allow_external_llm": False}})
    diagnosis = doctor.diagnose(UNKNOWN)
    assert prompts == [] and diagnosis.status == "unknown"
    assert any("allow_external_llm" in hint for hint in diagnosis.fix_hints)


def test_local_model_still_works_when_external_ai_is_blocked(tmp_path, monkeypatch):
    prompts = scripted(monkeypatch, [FINAL])  # ollama
    doctor = doctor_with(tmp_path, {"version": 1, "investigation": {"allow_external_llm": False}})
    assert doctor.diagnose(UNKNOWN).source == "agent" and len(prompts) == 1


def test_policy_text_never_reaches_the_prompt(tmp_path, monkeypatch):
    prompts = scripted(monkeypatch, [FINAL])
    secret_rule = {"version": 1, "retry": {"denied_steps": ["zz_hidden_step"]}}
    doctor_with(tmp_path, secret_rule).diagnose(UNKNOWN)
    assert "zz_hidden_step" not in prompts[0] and "denied_steps" not in prompts[0]


def test_lint_validates_a_context_folder(tmp_path, capsys):
    good = ctx_dir(tmp_path, "good", GRANT)
    assert main(["lint", "--strict", "--context", good]) == 0
    bad = ctx_dir(tmp_path, "bad", {"version": 1, "retry": {"enabled": "false"}})
    assert main(["lint", "--context", bad]) == 4
    assert "retry.enabled" in capsys.readouterr().out
