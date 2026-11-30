r"""Agent workflow built with LangGraph.

Each node has one job. They share a state dictionary and LangGraph decides which node runs next.
There is one orchestrator (this graph) and one model-driven loop (the investigator):

    analyzer -> rule_matcher -> retriever --(rule matched)--> rule_advisor ------------------> reporter
                                          \--(no match, LLM on)--> investigator <--> tools        ^
                                          |                         \--(bad replies)--> llm_advisor
                                          \--(no match, no LLM)-----------------------------------/

Enforced here, outside the model:
- One deadline for the whole investigation (PIPELINEDOCTOR_AGENT_TIMEOUT, or the team policy's
  shorter max_duration_seconds). Every model call gets only the time that is left, and the
  one-shot fallback is skipped when there isn't enough left.
- The team policy (policy.py): external AI allowed? model-call budget left? tool allowed?
- Every final answer is checked against the evidence the agent was really shown.

Every result records how the investigation ended (`investigation.outcome`):
rule_match, diagnosed, not_run, blocked_by_policy, provider_unavailable, timeout,
malformed_response, budget_exhausted or insufficient_evidence.
"""

import hashlib
import os
import time
from dataclasses import replace
from typing import Any, Dict, List, Optional, Tuple, TypedDict

from langgraph.graph import END, START, StateGraph

from pipelinedoctor import investigator, llm, redact
from pipelinedoctor.context import TeamContext
from pipelinedoctor.knowledge import KnowledgeBase, load_incidents
from pipelinedoctor.log_reader import error_lines, load_log, tail
from pipelinedoctor.models import Diagnosis, Rule, RuleMatch
from pipelinedoctor.repo import RepoSnapshot
from pipelinedoctor.rules_engine import RulesError, load_rules, match_rules

MAX_BAD_REPLIES = 2
DEFAULT_AGENT_TIMEOUT = 900.0  # seconds for one whole AI investigation
MIN_CALL_SECONDS = 5.0  # don't start a model call with less time than this left
HARNESS_VERSION = 2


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
    failure: Optional[str]  # outcome name when the AI part did not produce a diagnosis
    agent_trace: List[Dict[str, Any]]
    evidence: Dict[str, Dict[str, Any]]  # E1, E2... tool results the agent may cite
    pending: Optional[Dict[str, Any]]
    agent_result: Optional[Dict[str, Any]]
    agent_status: str  # "running", "done", "bad_replies", "unavailable"
    bad_replies: int
    last_rejection: Optional[str]
    llm_calls: int
    started: float
    diagnosis: Diagnosis


def build_graph(rules: List[Rule], kb: KnowledgeBase, context: Optional[TeamContext] = None,
                repo: Optional[RepoSnapshot] = None, history=None):
    """Wire the agents together and return a compiled LangGraph app."""
    context = context or TeamContext()
    policy = context.policy
    tools = investigator.offered_tools(context, repo, history)
    max_tool_calls = investigator.tool_budget(policy)

    def deadline() -> Tuple[float, str]:
        try:
            seconds = float(os.environ.get("PIPELINEDOCTOR_AGENT_TIMEOUT") or DEFAULT_AGENT_TIMEOUT)
        except ValueError:
            seconds = DEFAULT_AGENT_TIMEOUT
        if not 0 < seconds < float("inf"):
            seconds = DEFAULT_AGENT_TIMEOUT
        if policy.max_duration_seconds is not None and policy.max_duration_seconds < seconds:
            return float(policy.max_duration_seconds), "the team policy's investigation.max_duration_seconds"
        return seconds, "PIPELINEDOCTOR_AGENT_TIMEOUT"

    def remaining(state: DoctorState) -> float:
        return deadline()[0] - (_now() - state["started"])

    def llm_refusal(state: DoctorState) -> Optional[Tuple[str, str]]:
        """(outcome, reason) if no model call may start now. Checked before EVERY model call."""
        reason = policy.egress_refusal(llm.provider())
        if reason:
            return "blocked_by_policy", reason
        if policy.max_llm_calls is not None and state.get("llm_calls", 0) >= policy.max_llm_calls:
            return "budget_exhausted", (f"the team policy's model-call budget was used up "
                                        f"(investigation.max_llm_calls: {policy.max_llm_calls})")
        seconds, source = deadline()
        if remaining(state) < MIN_CALL_SECONDS:
            return "timeout", f"the {seconds:g}s time budget for the investigation ran out ({source})"
        return None

    def call_timeout(state: DoctorState) -> float:
        return min(remaining(state), llm.default_timeout())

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
            certainty="high" if len(best.evidence) > 1 else "medium",
            source="rules",
            similar_incidents=_incident_summaries(state["similar"]),
            other_matches=[m.rule.id for m in state["matches"][1:4]],
            investigation=_record(state, "rule_match", ""),
        )
        return {"diagnosis": diagnosis}

    def check_final(state: DoctorState, args: Dict[str, Any], seen: set) -> Dict[str, Any]:
        """Deterministic verification of a final answer. Raises AgentError with a reason the model can fix."""
        lines, ids = investigator.resolve_evidence(args["evidence"], seen, set(state.get("evidence", {})))
        hints, dropped = investigator.safe_steps(args["fix_hints"])
        if not hints:
            raise investigator.AgentError("every fix hint would disable a safety check; suggest a real fix")
        return {**args, "fix_hints": hints, "dropped_hints": dropped, "lines": lines, "ids": ids,
                "certainty": investigator.capped_certainty(args["certainty"], len(lines))}

    def investigator_node(state: DoctorState) -> DoctorState:
        # Agent 4b: the LLM looks at what it knows so far and picks its next action.
        trace = state.get("agent_trace", [])
        bad = state.get("bad_replies", 0)
        refusal = llm_refusal(state)
        if refusal:
            return {"agent_status": "unavailable", "failure": refusal[0], "llm_error": refusal[1], "pending": None}
        calls = state.get("llm_calls", 0) + 1
        system, user = investigator.build_agent_messages(state, tools, max_tool_calls)
        try:
            reply = llm.chat(user, timeout=call_timeout(state), system=system)
            action, args, thought = investigator.parse_action(reply)
            if action != "final" and len(trace) >= max_tool_calls:
                raise investigator.AgentError("no tool calls left; a final answer is required")
            if action == "final":
                numbered = investigator.numbered_error_lines(state["text"], state.get("errors", []))
                args = check_final(state, args, investigator.seen_log_lines(state["text"], numbered, trace))
        except (llm.LLMMalformed, investigator.AgentError) as exc:
            bad += 1
            reason = str(exc)
            failure = "insufficient_evidence" if isinstance(exc, investigator.EvidenceError) else "malformed_response"
            return {"bad_replies": bad, "agent_status": "bad_replies" if bad >= MAX_BAD_REPLIES else "running",
                    "llm_error": f"agent reply rejected: {reason}", "last_rejection": reason, "failure": failure,
                    "pending": None, "llm_calls": calls}
        except llm.LLMUnavailable as exc:
            failure = "timeout" if isinstance(exc, llm.LLMTimeout) else "provider_unavailable"
            return {"agent_status": "unavailable", "failure": failure, "llm_error": str(exc), "pending": None,
                    "llm_calls": calls}
        if action == "final":
            return {"agent_result": args, "agent_status": "done", "pending": None, "llm_calls": calls,
                    "failure": None, "last_rejection": None,
                    "agent_trace": trace + [{"thought": thought, "action": "final", "args": {},
                                             "observation": "diagnosis given", "status": "ok"}]}
        return {"pending": {"action": action, "args": args, "thought": thought}, "agent_status": "running",
                "llm_calls": calls, "last_rejection": None}

    def tools_node(state: DoctorState) -> DoctorState:
        # Runs the tool the investigator asked for (read-only) and records what it saw.
        call = state["pending"]
        trace = state.get("agent_trace", [])
        evidence = dict(state.get("evidence", {}))
        action, args = call["action"], call["args"]
        repeat = investigator.find_repeat(trace, action, args)
        if repeat:
            # Small models sometimes loop; don't re-run the tool, push the agent forward instead.
            observation, status = (f"You already ran this exact call in step {repeat}; its result is above. "
                                   "Use a different tool or give your final answer."), "repeat"
        elif policy.tool_refusal(action):
            observation, status = f"error: {policy.tool_refusal(action)}", "refused"
        else:
            try:
                observation = investigator.run_tool(action, args, state["text"], kb, context, repo, history)
                status = "error" if observation.startswith("error:") else "ok"
            except Exception as exc:  # a broken tool must not end the investigation
                observation, status = f"error: tool {action} failed ({type(exc).__name__})", "error"
        if status == "ok" and action not in investigator.LOG_TOOLS:
            ref = f"E{len(evidence) + 1}"
            evidence[ref] = _evidence_entry(ref, action, args, observation, repo)
            observation = f"[{ref}] {observation}"
        step = {"thought": call["thought"], "action": action, "args": args, "observation": observation,
                "status": status}
        return {"agent_trace": trace + [step], "evidence": evidence, "pending": None}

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
        refusal = llm_refusal(state)
        if refusal:
            return {"llm_result": None, "failure": refusal[0], "llm_error": refusal[1]}
        calls = state.get("llm_calls", 0) + 1
        incidents = [incident for incident, _ in state["similar"]]
        numbered = investigator.numbered_error_lines(state["text"], state["errors"])
        try:
            result = llm.diagnose(numbered, incidents, timeout=call_timeout(state))
            # The one-shot answer only saw the error lines, so only those can be cited.
            checked = check_final(state, result, {int(e[1:].split(":", 1)[0]) for e in numbered})
            return {"llm_result": checked, "llm_error": None, "failure": None, "llm_calls": calls}
        except investigator.AgentError as exc:
            failure = "insufficient_evidence" if isinstance(exc, investigator.EvidenceError) else "malformed_response"
            return {"llm_result": None, "failure": failure, "llm_calls": calls,
                    "llm_error": f"one-shot answer rejected: {exc}"}
        except llm.LLMUnavailable as exc:
            failure = ("timeout" if isinstance(exc, llm.LLMTimeout) else
                       "malformed_response" if isinstance(exc, llm.LLMMalformed) else "provider_unavailable")
            return {"llm_result": None, "llm_error": str(exc), "failure": failure, "llm_calls": calls}

    def reporter(state: DoctorState) -> DoctorState:
        # Agent 5: turn whatever we have into the final Diagnosis.
        if "diagnosis" in state and state["diagnosis"] is not None:
            return {}
        similar = _incident_summaries(state["similar"])
        trace = _trace_for_report(state.get("agent_trace", []))
        result = state.get("agent_result") or state.get("llm_result")
        notes = list(state.get("notes", []))
        if result:
            source = "agent" if state.get("agent_result") else "llm"
            all_lines = state["text"].splitlines()
            notes += [f"Removed a suggested step that would disable a safety check: {h}" for h in result["dropped_hints"]]
            diagnosis = Diagnosis(
                log_file=state["log_file"],
                status="diagnosed",
                category=result["category"],
                severity="unknown",
                rule_id=None,
                cause=result["cause"],
                fix_hints=result["fix_hints"],
                evidence=[all_lines[n - 1].strip() for n in result["lines"]][:10],
                evidence_lines=result["lines"][:10],
                certainty=result["certainty"],
                source=source,
                similar_incidents=similar,
                llm=llm.describe(),
                agent_trace=trace,
                notes=notes,
                context=context.provenance(),
                alternatives=result.get("alternatives", []),
                missing_evidence=result.get("missing_evidence", []),
                evidence_refs=_log_ref(state, result["lines"]) + [
                    {k: v for k, v in state["evidence"][i].items() if k != "text"} for i in result["ids"]],
                investigation=_record(state, "diagnosed", ""),
            )
        else:
            hints = [f"Similar past fix ({s['id']}): {s['fix']}" for s in similar]
            hints.append("Read the first error line in the log; later errors are often side effects.")
            if not state.get("use_llm", True):
                outcome, detail = "not_run", "LLM disabled (--no-llm)"
                hints.append("For an AI investigation, enable the LLM (LLM disabled (--no-llm)).")
            elif not llm.is_configured():
                outcome, detail = "not_run", "no LLM configured"
                hints.append("For an AI investigation, enable the LLM (set PIPELINEDOCTOR_LLM=ollama for a free "
                             "local model, or PIPELINEDOCTOR_LLM=anthropic with ANTHROPIC_API_KEY).")
            else:
                outcome = state.get("failure") or "malformed_response"
                detail = state.get("llm_error") or "the LLM gave no usable answer"
                hints.append(f"The AI investigation did not finish: {detail}.")
            diagnosis = Diagnosis(
                log_file=state["log_file"],
                status="unknown",
                category="Unknown",
                severity="unknown",
                rule_id=None,
                cause="No known failure pattern matched this log, and there was not enough evidence to name a cause.",
                fix_hints=hints,
                evidence=state["errors"][:3],
                certainty="none",
                source="none",
                similar_incidents=similar,
                agent_trace=trace,
                notes=notes,
                context=context.provenance(),
                investigation=_record(state, outcome, detail),
            )
        return {"diagnosis": diagnosis}

    def _record(state: DoctorState, outcome: str, detail: str) -> Dict[str, Any]:
        steps = state.get("agent_trace", [])
        return {
            "outcome": outcome,
            "detail": detail,
            "llm_calls": state.get("llm_calls", 0),
            "tool_calls": sum(1 for s in steps if s["action"] != "final"),
            "tool_errors": sum(1 for s in steps if s.get("status") == "error"),
            "duration_seconds": round(max(0.0, _now() - state["started"]), 3),
            "deadline_seconds": deadline()[0],
            "harness_version": HARNESS_VERSION,
        }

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


def _evidence_entry(ref: str, action: str, args: Dict[str, Any], observation: str,
                    repo: Optional[RepoSnapshot]) -> Dict[str, Any]:
    """Provenance for one tool result: where it came from and a hash of exactly what was shown."""
    source = action
    if action in investigator.REPO_TOOLS and repo is not None:
        target = args.get("path") or args.get("name") or ""
        source = f"{action}:{target}@{repo.commit[:12]}" if target else f"{action}@{repo.commit[:12]}"
    elif args:
        source = f"{action}:{next(iter(args.values()))}"
    numbers = [int(line.split(":", 1)[0]) for line in observation.splitlines()
               if line.split(":", 1)[0].isdigit()]
    return {"id": ref, "source": str(source)[:200], "lines": [min(numbers), max(numbers)] if numbers else None,
            "sha256": hashlib.sha256(observation.encode()).hexdigest(), "text": observation}


def _log_ref(state: DoctorState, lines: List[int]) -> List[dict]:
    if not lines:
        return []
    span = f"L{lines[0]}" if len(lines) == 1 else f"L{lines[0]}-L{lines[-1]}"
    return [{"id": span, "source": f"log:{state['log_file']}", "lines": [lines[0], lines[-1]],
             "sha256": investigator.line_digest(state["text"], lines)}]


def _trace_for_report(trace: List[Dict[str, Any]]) -> List[dict]:
    return [
        {"step": n, "action": t["action"], "args": t["args"], "thought": t["thought"],
         "result": investigator.summarize_observation(t["observation"]), "status": t.get("status", "ok")}
        for n, t in enumerate(trace, start=1)
    ]


def _incident_summaries(similar) -> List[dict]:
    return [
        {"id": i.id, "title": i.title, "fix": i.fix, "similarity": round(score, 2)}
        for i, score in similar
    ]


# Investigation endings worth reusing. Timeouts and provider failures may go differently next time.
CACHEABLE = ("rule_match", "diagnosed", "not_run", "insufficient_evidence")


class Doctor:
    """Convenience wrapper: load rules + knowledge base once, diagnose many logs.

    With a cache (a store.Store), a finished diagnosis is reused when nothing that could change it
    changed: log content, rules, knowledge base, team context and policy, repository commit,
    harness version and model. Only diagnoses are cached, never retry decisions.
    """

    def __init__(self, rules_file: Optional[str] = None, kb_file: Optional[str] = None,
                 context: Optional[TeamContext] = None, repo: Optional[RepoSnapshot] = None, cache=None,
                 history=None):
        self.context = context or TeamContext()
        self.repo = repo
        self.cache = cache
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
        self.history = history  # compare_runs provider (analyze-run)
        self.app = build_graph(self.rules, self.kb, self.context, repo, history)

    def cache_key(self, log_file: str, use_llm: bool) -> str:
        from pipelinedoctor import __version__
        ai = llm.describe() if use_llm and llm.is_configured() else "none"
        parts = {
            "log": hashlib.sha256(load_log(log_file).text.encode()).hexdigest(),
            "rules": hashlib.sha256(repr(self.rules).encode()).hexdigest(),
            "kb": hashlib.sha256(repr(self.kb.incidents).encode()).hexdigest(),
            "context": self.context.digest, "policy": repr(self.context.policy),
            "repo": self.repo.commit if self.repo else None,
            "history": getattr(self.history, "cache_id", None),
            "harness": HARNESS_VERSION, "model": ai, "version": __version__,
        }
        return hashlib.sha256(repr(sorted(parts.items())).encode()).hexdigest()

    def diagnose(self, log_file: str, use_llm: bool = True) -> Diagnosis:
        key = None
        if self.cache is not None:
            try:
                key = self.cache_key(log_file, use_llm)
                cached = self.cache.cache_get(key)
                if cached:
                    diagnosis = Diagnosis(**cached)
                    diagnosis.log_file = log_file
                    diagnosis.notes = diagnosis.notes + [f"Reused a cached diagnosis (inputs unchanged, key {key[:12]})."]
                    return diagnosis
            except Exception:  # a broken cache never blocks a diagnosis
                key = None
        # recursion_limit bounds the graph even if something goes wrong (each step = 1 node).
        final_state = self.app.invoke({"log_file": log_file, "use_llm": use_llm}, {"recursion_limit": 80})
        diagnosis = final_state["diagnosis"]
        if key and diagnosis.investigation.get("outcome") in CACHEABLE:
            try:
                self.cache.cache_put(key, diagnosis.to_dict())
            except Exception:
                pass
        return diagnosis
