r"""Agent workflow built with LangGraph.

Each node is a small "agent" with one job. They share a state dictionary and
LangGraph decides which node runs next:

    analyzer -> rule_matcher -> retriever --(rule matched)--> rule_advisor ------------------> reporter
                                          \--(no match, LLM on)--> investigator <--> tools        ^
                                          |                         \--(bad replies)--> llm_advisor
                                          \--(no match, no LLM)-----------------------------------/

The investigator is the agentic part: an LLM that chooses its own next step (search the log,
read lines, search past incidents, read the team's notes) in a loop until it can give a diagnosis.

The team policy (policy.py) is enforced here, outside the model: before every model call
(external AI allowed? model-call and time budgets left?) and before every tool call (tool allowed?
tool budget left?). A refused step is reported with the reason.
"""

import time
from dataclasses import replace
from typing import Any, Dict, List, Optional, TypedDict

from langgraph.graph import END, START, StateGraph

from pipelinedoctor import investigator, llm, redact
from pipelinedoctor.context import TeamContext
from pipelinedoctor.knowledge import KnowledgeBase, load_incidents
from pipelinedoctor.log_reader import error_lines, load_log, tail
from pipelinedoctor.models import Diagnosis, Rule, RuleMatch
from pipelinedoctor.rules_engine import RulesError, load_rules, match_rules

MAX_BAD_REPLIES = 2


def _now() -> float:
    return time.monotonic()


class DoctorState(TypedDict, total=False):
    """Shared state passed between the agents."""

    log_file: str
    use_llm: bool
    text: str
    notes: List[str]
    errors: List[str]
    matches: List[RuleMatch]
    similar: List[Any]
    llm_result: Optional[Dict[str, Any]]
    llm_error: Optional[str]
    agent_trace: List[Dict[str, Any]]
    pending: Optional[Dict[str, Any]]
    agent_result: Optional[Dict[str, Any]]
    agent_status: str  # "running", "done", "bad_replies", "unavailable"
    bad_replies: int
    llm_calls: int
    started: float
    diagnosis: Diagnosis


def build_graph(rules: List[Rule], kb: KnowledgeBase, context: Optional[TeamContext] = None):
    """Wire the agents together and return a compiled LangGraph app."""
    context = context or TeamContext()
    policy = context.policy
    tools = investigator.offered_tools(context)
    max_tool_calls = investigator.tool_budget(policy)

    def llm_refusal(state: DoctorState) -> Optional[str]:
        # Checked before EVERY model call, so a budget or egress rule can't be skipped.
        reason = policy.egress_refusal(llm.provider())
        if reason:
            return reason
        if policy.max_llm_calls is not None and state.get("llm_calls", 0) >= policy.max_llm_calls:
            return f"the team policy's model-call budget was used up (investigation.max_llm_calls: {policy.max_llm_calls})"
        if policy.max_duration_seconds is not None and _now() - state["started"] >= policy.max_duration_seconds:
            return ("the team policy's time budget ran out "
                    f"(investigation.max_duration_seconds: {policy.max_duration_seconds:g})")
        return None

    def llm_timeout(state: DoctorState) -> Optional[int]:
        if policy.max_duration_seconds is None:
            return None
        return max(1, int(policy.max_duration_seconds - (_now() - state["started"])))

    def analyzer(state: DoctorState) -> DoctorState:
        # Agent 1: read the log (bounded and with secrets masked) and pick out error-like lines.
        started = _now()
        log = load_log(state["log_file"])
        errors = error_lines(log.text) or tail(log.text, 15)
        return {"text": log.text, "notes": list(context.notes) + log.notes, "errors": errors, "started": started}

    def rule_matcher(state: DoctorState) -> DoctorState:
        # Agent 2: check the log against known failure patterns.
        return {"matches": match_rules(state["text"], rules)}

    def retriever(state: DoctorState) -> DoctorState:
        # Agent 3: find similar past incidents (retrieval step of RAG).
        query_parts = list(state["errors"])
        if state["matches"]:
            top = state["matches"][0].rule
            query_parts.append(f"{top.category} {top.id.replace('_', ' ')}")
        return {"similar": kb.search(" ".join(query_parts))}

    def route(state: DoctorState) -> str:
        # Known pattern -> rule advisor. Unknown -> investigator agent if an LLM is available.
        if state["matches"]:
            return "rule_advisor"
        if state.get("use_llm", True) and llm.is_configured():
            return "investigator"
        return "reporter"

    def rule_advisor(state: DoctorState) -> DoctorState:
        # Agent 4a: build the diagnosis from the best matching rule.
        best = state["matches"][0]
        confidence = 0.9 if len(best.evidence) > 1 else 0.8
        notes = list(state.get("notes", []))
        for m in state["matches"][1:]:
            if m.superseded:
                notes.append(f"{m.rule.id} also matched earlier (line {m.last_line}), but a later error "
                             f"(line {best.last_line}) shows the build got past it; not treated as the cause.")
        diagnosis = Diagnosis(
            log_file=state["log_file"],
            status="diagnosed",
            category=best.rule.category,
            severity=best.rule.severity,
            rule_id=best.rule.id,
            cause=best.rule.cause,
            fix_hints=list(best.rule.fix_hints),
            evidence=best.evidence,
            evidence_lines=list(best.evidence_lines),
            notes=notes,
            context=context.provenance(),
            confidence=confidence,
            source="rules",
            similar_incidents=_incident_summaries(state["similar"]),
            other_matches=[m.rule.id for m in state["matches"][1:4]],
        )
        return {"diagnosis": diagnosis}

    def investigator_node(state: DoctorState) -> DoctorState:
        # Agent 4b: the LLM looks at what it knows so far and picks its next action.
        trace = state.get("agent_trace", [])
        bad = state.get("bad_replies", 0)
        refusal = llm_refusal(state)
        if refusal:
            return {"agent_status": "unavailable", "llm_error": refusal, "pending": None}
        calls = state.get("llm_calls", 0) + 1
        try:
            reply = llm.chat(investigator.build_agent_prompt(state, tools, max_tool_calls), timeout=llm_timeout(state))
        except llm.LLMUnavailable as exc:
            return {"agent_status": "unavailable", "llm_error": str(exc), "pending": None, "llm_calls": calls}
        try:
            action, args, thought = investigator.parse_action(reply)
            if action != "final" and len(trace) >= max_tool_calls:
                raise investigator.AgentError("no tool calls left; a final answer was required")
            if action == "final":
                hints = args.get("fix_hints")
                if not str(args.get("cause", "")).strip() or not hints or not any(str(h).strip() for h in (hints if isinstance(hints, list) else [hints])):
                    raise investigator.AgentError("a final answer needs a cause and at least one fix hint")
        except investigator.AgentError as exc:
            bad += 1
            status = "bad_replies" if bad >= MAX_BAD_REPLIES else "running"
            return {"bad_replies": bad, "agent_status": status, "llm_error": f"agent reply rejected: {exc}",
                    "pending": None, "llm_calls": calls}
        if action == "final":
            result = llm.normalize_diagnosis(args)
            return {"agent_result": result, "agent_status": "done", "pending": None, "llm_calls": calls,
                    "agent_trace": trace + [{"thought": thought, "action": "final", "args": {}, "observation": "diagnosis given"}]}
        return {"pending": {"action": action, "args": args, "thought": thought}, "agent_status": "running",
                "llm_calls": calls}

    def tools_node(state: DoctorState) -> DoctorState:
        # Runs the tool the investigator asked for (read-only) and records what it saw.
        call = state["pending"]
        trace = state.get("agent_trace", [])
        repeat = investigator.find_repeat(trace, call["action"], call["args"])
        if repeat:
            # Small models sometimes loop; don't re-run the tool, push the agent forward instead.
            observation = (f"You already ran this exact call in step {repeat}; its result is above. "
                           "Use a different tool or give your final answer.")
        else:
            observation = investigator.run_tool(call["action"], call["args"], state["text"], kb, context)
        step = {"thought": call["thought"], "action": call["action"], "args": call["args"], "observation": observation}
        return {"agent_trace": state.get("agent_trace", []) + [step], "pending": None}

    def after_investigator(state: DoctorState) -> str:
        status = state.get("agent_status")
        if state.get("pending"):
            return "tools"
        if status == "running":
            return "investigator"   # the model gave a bad reply; let it try once more
        if status == "bad_replies":
            return "llm_advisor"    # agent loop failed; fall back to a single direct question
        return "reporter"

    def llm_advisor(state: DoctorState) -> DoctorState:
        # Fallback: ask the LLM once, grounded with similar incidents (generation step of RAG).
        incidents = [incident for incident, _ in state["similar"]]
        refusal = llm_refusal(state)
        if refusal:
            return {"llm_result": None, "llm_error": refusal}
        calls = state.get("llm_calls", 0) + 1
        try:
            deadline = llm_timeout(state)
            result = llm.diagnose(state["errors"], incidents, **({"timeout": deadline} if deadline else {}))
            return {"llm_result": result, "llm_error": None, "llm_calls": calls}
        except llm.LLMUnavailable as exc:
            return {"llm_result": None, "llm_error": str(exc), "llm_calls": calls}

    def reporter(state: DoctorState) -> DoctorState:
        # Agent 5: turn whatever we have into the final Diagnosis.
        if "diagnosis" in state and state["diagnosis"] is not None:
            return {}
        similar = _incident_summaries(state["similar"])
        trace = _trace_for_report(state.get("agent_trace", []))
        result = state.get("agent_result") or state.get("llm_result")
        if result:
            source = "agent" if state.get("agent_result") else "llm"
            diagnosis = Diagnosis(
                log_file=state["log_file"],
                status="diagnosed",
                category=result["category"],
                severity="unknown",
                rule_id=None,
                cause=result["cause"],
                fix_hints=result["fix_hints"],
                evidence=state["errors"][:3],
                confidence=result["confidence"],
                source=source,
                similar_incidents=similar,
                llm=llm.describe(),
                agent_trace=trace,
                notes=list(state.get("notes", [])),
                context=context.provenance(),
            )
        else:
            hints = [f"Similar past fix ({s['id']}): {s['fix']}" for s in similar]
            hints.append("Read the first error line in the log; later errors are often side effects.")
            if not state.get("use_llm", True):
                hints.append("For an AI investigation, enable the LLM (LLM disabled (--no-llm)).")
            elif not llm.is_configured():
                hints.append("For an AI investigation, enable the LLM (set PIPELINEDOCTOR_LLM=ollama for a free "
                             "local model, or PIPELINEDOCTOR_LLM=anthropic with ANTHROPIC_API_KEY).")
            else:
                reason = state.get("llm_error") or "the LLM gave no usable answer"
                hints.append(f"The AI investigation did not finish: {reason}.")
            diagnosis = Diagnosis(
                log_file=state["log_file"],
                status="unknown",
                category="Unknown",
                severity="unknown",
                rule_id=None,
                cause="No known failure pattern matched this log.",
                fix_hints=hints,
                evidence=state["errors"][:3],
                confidence=0.0,
                source="none",
                similar_incidents=similar,
                agent_trace=trace,
                notes=list(state.get("notes", [])),
                context=context.provenance(),
            )
        return {"diagnosis": diagnosis}

    graph = StateGraph(DoctorState)
    graph.add_node("analyzer", analyzer)
    graph.add_node("rule_matcher", rule_matcher)
    graph.add_node("retriever", retriever)
    graph.add_node("rule_advisor", rule_advisor)
    graph.add_node("investigator", investigator_node)
    graph.add_node("tools", tools_node)
    graph.add_node("llm_advisor", llm_advisor)
    graph.add_node("reporter", reporter)

    graph.add_edge(START, "analyzer")
    graph.add_edge("analyzer", "rule_matcher")
    graph.add_edge("rule_matcher", "retriever")
    graph.add_conditional_edges(
        "retriever", route,
        {"rule_advisor": "rule_advisor", "investigator": "investigator", "reporter": "reporter"},
    )
    graph.add_conditional_edges(
        "investigator", after_investigator,
        {"tools": "tools", "investigator": "investigator", "llm_advisor": "llm_advisor", "reporter": "reporter"},
    )
    # The agent loop: after every tool call, control goes back to the investigator.
    graph.add_edge("tools", "investigator")
    graph.add_edge("rule_advisor", "reporter")
    graph.add_edge("llm_advisor", "reporter")
    graph.add_edge("reporter", END)
    return graph.compile()


def _trace_for_report(trace: List[Dict[str, Any]]) -> List[dict]:
    return [
        {"step": n, "action": t["action"], "args": t["args"], "thought": t["thought"],
         "result": investigator.summarize_observation(t["observation"])}
        for n, t in enumerate(trace, start=1)
    ]


def _incident_summaries(similar) -> List[dict]:
    return [
        {"id": i.id, "title": i.title, "fix": i.fix, "similarity": round(score, 2)}
        for i, score in similar
    ]


class Doctor:
    """Convenience wrapper: load rules + knowledge base once, diagnose many logs."""

    def __init__(self, rules_file: Optional[str] = None, kb_file: Optional[str] = None,
                 context: Optional[TeamContext] = None):
        self.context = context or TeamContext()
        self.rules = load_rules(rules_file)
        # Incident text can also end up in prompts and reports, so it is masked too.
        try:
            incidents = [replace(i, symptoms=redact.redact(i.symptoms), root_cause=redact.redact(i.root_cause),
                                 fix=redact.redact(i.fix)) for i in load_incidents(kb_file)]
        except RulesError:
            raise
        except Exception as exc:  # fail closed: never use unredacted incident text
            raise RulesError(f"Could not redact secrets in the knowledge base ({exc}).") from exc
        self.kb = KnowledgeBase(incidents)
        self.app = build_graph(self.rules, self.kb, self.context)

    def diagnose(self, log_file: str, use_llm: bool = True) -> Diagnosis:
        # recursion_limit bounds the agent loop even if something goes wrong (each step = 1 node).
        final_state = self.app.invoke({"log_file": log_file, "use_llm": use_llm}, {"recursion_limit": 60})
        return final_state["diagnosis"]
