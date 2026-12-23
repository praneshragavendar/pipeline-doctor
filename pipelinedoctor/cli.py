"""Command-line interface.

Examples:
    pipelinedoctor analyze build.log
    pipelinedoctor analyze logs/*.log --format json
    pipelinedoctor analyze build.log --no-llm --fail-on-unknown
    pipelinedoctor analyze build.log --format junit > diagnosis.xml
    PIPELINEDOCTOR_LLM=ollama pipelinedoctor analyze build.log   # free local AI investigator
    pipelinedoctor run -- mvn -B package                          # diagnose a failed build (no retries)
    pipelinedoctor run --allow-retry -- mvn -B package            # also retry transient failures
    pipelinedoctor run --context .pipelinedoctor --context-revision origin/main --step build --allow-retry -- make
    pipelinedoctor analyze-run --repo owner/name --run-id 123456 --github-summary   # a GitHub Actions run
    pipelinedoctor feedback add --diagnosis report.json --verdict incorrect --cause "..." --fix "..." \
        --source OPS-12 --reporter asha                         # was a diagnosis right?
    pipelinedoctor lint
    pipelinedoctor lint --context .pipelinedoctor                 # validate team context and policy
    pipelinedoctor rules
"""

import argparse
import json
import os
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

from pipelinedoctor import __version__
from pipelinedoctor.agents import Doctor
from pipelinedoctor.context import TeamContext, lint_context, load_context
from pipelinedoctor.policy import TeamPolicy
from pipelinedoctor.repo import RepoError, RepoSnapshot
from pipelinedoctor.log_reader import LogReadError
from pipelinedoctor.linter import lint_incidents, lint_rules
from pipelinedoctor.report import SCHEMA_VERSION as JSON_SCHEMA_VERSION
from pipelinedoctor.report import to_json, to_junit_xml, to_markdown, to_text
from pipelinedoctor.rules_engine import DEFAULT_RULES, RulesError, load_rules
from pipelinedoctor.knowledge import DEFAULT_KB
from pipelinedoctor.github import API_URL, GitHubClient, GitHubError
from pipelinedoctor.ghrun import analyze_run, publish_comment, report_markdown
from pipelinedoctor.lifecycle import RunLedger
from pipelinedoctor.runner import EXIT_BLOCKED, RetryPolicy, run_summary_markdown, run_with_healing
from pipelinedoctor.store import Store, StoreError, run_identity

# Exit codes so CI pipelines can react to the result.
EXIT_OK = 0
EXIT_UNKNOWN = 2
EXIT_INPUT_ERROR = 3
EXIT_LINT_FAILED = 4


def add_context_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--context", action="append", metavar="DIR",
                        help="Trusted team context folder (policy.yaml, CONTEXT.md, runbooks/). Repeat for layers, "
                             "outermost first (e.g. org then repo). Default: $PIPELINEDOCTOR_CONTEXT; none = generic mode.")
    parser.add_argument("--context-revision", metavar="REV",
                        help="Read the context from this git revision (e.g. origin/main) instead of the working "
                             "tree, so a pull request cannot change its own policy.")
    parser.add_argument("--service", help="Service scope to apply from the policy (explicit, never guessed).")
    parser.add_argument("--environment", help="Environment scope to apply from the policy.")


def add_repo_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--repo", metavar="DIR",
                        help="Git repository the AI agent may read (files, commit diff, CI config) at --commit. "
                             "Default: $PIPELINEDOCTOR_REPO; none = no repository tools.")
    parser.add_argument("--commit", metavar="REV", help="Commit to investigate (default HEAD, or $PIPELINEDOCTOR_COMMIT).")
    parser.add_argument("--base", metavar="REV", help="Compare the commit with this one instead of its parent.")


def repo_from_args(args: argparse.Namespace) -> Optional[RepoSnapshot]:
    folder = args.repo or os.environ.get("PIPELINEDOCTOR_REPO")
    if not folder:
        return None
    try:
        return RepoSnapshot(folder, commit=args.commit or os.environ.get("PIPELINEDOCTOR_COMMIT") or "HEAD",
                            base=args.base or os.environ.get("PIPELINEDOCTOR_BASE") or None)
    except RepoError as exc:
        print(f"warning: repository tools are off: {exc}", file=sys.stderr)
        return None


def context_from_args(args: argparse.Namespace) -> TeamContext:
    """Flags win over environment variables. No context configured = generic mode."""
    env_folders = [f for f in os.environ.get("PIPELINEDOCTOR_CONTEXT", "").split(os.pathsep) if f]
    try:
        ctx = load_context(
            args.context or env_folders,
            revision=args.context_revision or os.environ.get("PIPELINEDOCTOR_CONTEXT_REVISION") or None,
            service=args.service or os.environ.get("PIPELINEDOCTOR_SERVICE") or None,
            environment=args.environment or os.environ.get("PIPELINEDOCTOR_ENVIRONMENT") or None,
        )
    except Exception as exc:  # never let context stop the build or its diagnosis: fail closed instead
        ctx = TeamContext(policy=TeamPolicy.locked(f"team context could not be loaded ({type(exc).__name__}: {exc})"))
        ctx.notes.extend(ctx.policy.notes)
    for note in ctx.notes:
        print(f"warning: {note}", file=sys.stderr)
    return ctx


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pipelinedoctor",
        description="Diagnose failed CI/CD build logs and suggest fixes.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    analyze = sub.add_parser("analyze", help="Diagnose one or more build log files.")
    analyze.add_argument("logs", nargs="+", help="Path(s) to build log files.")
    analyze.add_argument("--format", choices=["text", "json", "markdown", "junit"], default="text")
    analyze.add_argument("--rules", help="Custom rules YAML (default: bundled rules).")
    analyze.add_argument("--kb", help="Custom knowledge base YAML (default: bundled incidents).")
    analyze.add_argument("--no-llm", action="store_true", help="Never call the LLM fallback.")
    analyze.add_argument(
        "--fail-on-unknown",
        action="store_true",
        help=f"Exit with code {EXIT_UNKNOWN} if any log could not be diagnosed.",
    )
    analyze.add_argument("--github-summary", action="store_true",
                         help="Also append the Markdown report to the GitHub Actions job summary.")
    analyze.add_argument("--state-db", metavar="FILE",
                         help="Reuse finished diagnoses from this state store when nothing that affects them "
                              "changed. Default: $PIPELINEDOCTOR_STATE_DB; none = no cache.")
    add_context_options(analyze)
    add_repo_options(analyze)

    run = sub.add_parser(
        "run",
        help="Run a build command; on failure diagnose it (and retry transient failures if allowed).",
        description="Example: pipelinedoctor run --allow-retry -- mvn -B package",
    )
    run.add_argument("--allow-retry", action="store_true",
                     help="Declare the command safe to run more than once. Required for any automatic retry.")
    run.add_argument("--max-retries", type=int, default=2, help="Retries for transient failures (default 2; needs --allow-retry).")
    run.add_argument("--backoff", type=float, default=5.0, help="Seconds before the first retry; doubles each time.")
    run.add_argument("--max-retry-time", type=float, default=600.0,
                     help="Stop retrying once the run has taken this many seconds (default 600).")
    run.add_argument("--timeout", type=float, default=3600.0,
                     help="Stop an attempt after this many seconds (default 3600; 0 = no limit).")
    run.add_argument("--log-dir", help="Folder for this run's attempt logs (default: a new .pipelinedoctor/runs/<id>).")
    run.add_argument("--shell", action="store_true",
                     help="Run through the shell. Pass the whole command line as ONE quoted argument.")
    run.add_argument("--format", choices=["text", "json", "markdown"], default="text")
    run.add_argument("--rules", help="Custom rules YAML.")
    run.add_argument("--kb", help="Custom knowledge base YAML.")
    run.add_argument("--no-llm", action="store_true", help="Never call the LLM.")
    run.add_argument("--github-summary", action="store_true", help="Append the run report to the GitHub job summary.")
    run.add_argument("--step", help="Name of this pipeline step (e.g. build). A team policy only allows retries "
                                    "for steps it lists. Default: $PIPELINEDOCTOR_STEP.")
    run.add_argument("--operation-id", help="Stable ID for this operation. A repeat with the same ID is never "
                                            "run twice (in GitHub Actions, run/job/--step and the command are "
                                            "used automatically when --step is given).")
    run.add_argument("--state-db", metavar="FILE", help="State store file (default: .pipelinedoctor/state.db, "
                                                         "or $PIPELINEDOCTOR_STATE_DB).")
    run.add_argument("--no-state", action="store_true", help="Don't record this run in the state store.")
    add_context_options(run)
    add_repo_options(run)
    run.add_argument("cmd", nargs=argparse.REMAINDER, help="The command to run, after '--'.")

    ar = sub.add_parser(
        "analyze-run", help="Diagnose the failed jobs of a GitHub Actions run (reads logs through the API).",
        description="Needs a token in GITHUB_TOKEN (or GH_TOKEN) with actions: read; "
                    "--comment also needs pull-requests: write.")
    ar.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY"), help="owner/name (default: $GITHUB_REPOSITORY).")
    ar.add_argument("--run-id", type=int, required=True, help="The workflow run to diagnose.")
    ar.add_argument("--job", help="Only this job (default: every failed job).")
    ar.add_argument("--no-compare", action="store_true", help="Don't compare with the last successful run.")
    ar.add_argument("--comment", action="store_true",
                    help="Also create or update one comment on the run's pull request (opt-in).")
    ar.add_argument("--comment-author", default="github-actions[bot]",
                    help="Login that posts the comment, used to find it again (default: github-actions[bot]).")
    ar.add_argument("--github-summary", action="store_true", help="Append the report to the GitHub job summary.")
    ar.add_argument("--format", choices=["text", "json", "markdown"], default="text")
    ar.add_argument("--api-url", default=os.environ.get("GITHUB_API_URL") or API_URL, help="GitHub API address.")
    ar.add_argument("--rules", help="Custom rules YAML.")
    ar.add_argument("--kb", help="Custom knowledge base YAML.")
    ar.add_argument("--no-llm", action="store_true", help="Never call the LLM.")
    ar.add_argument("--state-db", metavar="FILE", help="Reuse finished diagnoses from this state store.")
    add_context_options(ar)

    fb = sub.add_parser("feedback", help="Record whether a diagnosis was right; promote confirmed fixes into your "
                                         "knowledge base after a second person verifies them.")
    fbs = fb.add_subparsers(dest="feedback_command", required=True)
    fb_add = fbs.add_parser("add", help="Record feedback on a diagnosis (saved as unverified).")
    fb_add.add_argument("--diagnosis", required=True, metavar="FILE",
                        help="JSON from `analyze --format json` or `analyze-run --format json`.")
    fb_add.add_argument("--job", help="With analyze-run JSON: which job's diagnosis.")
    fb_add.add_argument("--verdict", required=True, choices=["correct", "incorrect", "unknown"])
    fb_add.add_argument("--cause", help="The confirmed cause (required when incorrect).")
    fb_add.add_argument("--fix", help="What actually fixed it (required when incorrect).")
    fb_add.add_argument("--source", required=True, help="Ticket, PR or run link that backs this up.")
    fb_add.add_argument("--reporter", required=True, help="Your name.")
    add_context_options(fb_add)
    fb_list = fbs.add_parser("list", help="Show feedback, with conflicts and stale entries marked.")
    fb_list.add_argument("--status", choices=["unverified", "verified", "rejected", "promoted"])
    add_context_options(fb_list)
    fb_verify = fbs.add_parser("verify", help="Confirm someone else's feedback.")
    fb_verify.add_argument("id", type=int)
    fb_verify.add_argument("--reviewer", required=True, help="Your name (not the reporter).")
    fb_reject = fbs.add_parser("reject", help="Reject feedback (e.g. to resolve a conflict).")
    fb_reject.add_argument("id", type=int)
    fb_reject.add_argument("--reviewer", required=True, help="Your name.")
    fb_promote = fbs.add_parser("promote", help="Add verified feedback to your knowledge base file as an incident.")
    fb_promote.add_argument("id", type=int)
    fb_promote.add_argument("--approver", required=True, help="Your name (not the reporter).")
    fb_promote.add_argument("--kb", required=True, metavar="FILE", help="Your knowledge base YAML (created if missing).")
    fb_promote.add_argument("--accept-stale", action="store_true",
                            help="Promote even though the context or harness changed since the feedback.")
    add_context_options(fb_promote)
    for fb_parser in (fb_add, fb_list, fb_verify, fb_reject, fb_promote):
        fb_parser.add_argument("--state-db", metavar="FILE",
                            help="State store (default: .pipelinedoctor/state.db or $PIPELINEDOCTOR_STATE_DB).")

    lint = sub.add_parser("lint", help="Validate rules and knowledge-base YAML files (use as a CI gate).")
    lint.add_argument("--rules", help=f"Rules file to lint (default: bundled {DEFAULT_RULES.name}).")
    lint.add_argument("--kb", help=f"Knowledge base file to lint (default: bundled {DEFAULT_KB.name}).")
    lint.add_argument("--strict", action="store_true", help="Treat warnings as errors.")
    lint.add_argument("--context", action="append", metavar="DIR", help="Also validate this team context folder.")
    lint.add_argument("--context-revision", metavar="REV", help="Validate the context as it is in this git revision.")

    rules = sub.add_parser("rules", help="List the failure patterns PipelineDoctor knows.")
    rules.add_argument("--rules", help="Custom rules YAML.")
    return parser


def open_cache(path: Optional[str]) -> Optional[Store]:
    if not path:
        return None
    try:
        return Store(path)
    except StoreError as exc:
        print(f"warning: diagnosis cache is off: {exc}", file=sys.stderr)
        return None


def run_analyze(args: argparse.Namespace) -> int:
    doctor = Doctor(rules_file=args.rules, kb_file=args.kb, context=context_from_args(args), repo=repo_from_args(args),
                    cache=open_cache(args.state_db or os.environ.get("PIPELINEDOCTOR_STATE_DB")))
    diagnoses = []
    for log in args.logs:
        try:
            diagnoses.append(doctor.diagnose(log, use_llm=not args.no_llm))
        except LogReadError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return EXIT_INPUT_ERROR

    if args.format == "json":
        print(to_json(diagnoses))
    elif args.format == "junit":
        print(to_junit_xml(diagnoses))
    elif args.format == "markdown":
        print("\n".join(to_markdown(d) for d in diagnoses))
    else:
        print("\n\n".join(to_text(d) for d in diagnoses))

    if args.github_summary:
        write_github_summary("\n".join(to_markdown(d) for d in diagnoses))

    if args.fail_on_unknown and any(d.status == "unknown" for d in diagnoses):
        return EXIT_UNKNOWN
    return EXIT_OK


def run_analyze_run(args: argparse.Namespace) -> int:
    """Diagnoses another workflow's failure: exit 0 when done, 3 when the run can't be read. Never the build's status."""
    import tempfile

    context = context_from_args(args)
    cache = open_cache(args.state_db or os.environ.get("PIPELINEDOCTOR_STATE_DB"))
    try:
        client = GitHubClient(os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN"), api_url=args.api_url)
        with tempfile.TemporaryDirectory(prefix="pipelinedoctor-") as workdir:
            run, results = analyze_run(
                client, args.repo or "", args.run_id,
                lambda history: Doctor(rules_file=args.rules, kb_file=args.kb, context=context, cache=cache,
                                       history=history),
                Path(workdir), job=args.job, compare=not args.no_compare, use_llm=not args.no_llm)
    except GitHubError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_INPUT_ERROR
    report = report_markdown(args.repo, run, results)
    comment = None
    if args.comment:
        pr = GitHubClient.pull_request(run)
        if pr is None:
            print("warning: this run has no pull request in this repository (pushes and fork PRs have none); "
                  "comment skipped", file=sys.stderr)
        else:
            try:
                comment = publish_comment(client, args.repo, pr, run, report, author=args.comment_author)
            except GitHubError as exc:
                print(f"warning: the PR comment was not posted: {exc}", file=sys.stderr)
    if args.format == "json":
        print(json.dumps({
            "schema_version": JSON_SCHEMA_VERSION, "repo": args.repo, "run_id": args.run_id, "comment": comment,
            "jobs": [{"job": j.get("name"), "job_id": j.get("id"), "diagnosis": d.to_dict()} for j, d in results],
        }, indent=2))
    elif args.format == "markdown":
        print(report)
    else:
        if not results:
            print(f"Run {args.run_id}: no failed jobs to diagnose.")
        print("\n\n".join(to_text(d) for _, d in results))
        if comment:
            print(f"\n[pipelinedoctor] {comment}")
    if args.github_summary:
        write_github_summary(report)
    return EXIT_OK


def _load_diagnosis(path: str, job: Optional[str]) -> dict:
    from pipelinedoctor.feedback import FeedbackError
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise FeedbackError(f"could not read {path}: {exc}") from exc
    if isinstance(data, dict) and isinstance(data.get("jobs"), list):
        jobs = [j for j in data["jobs"] if isinstance(j, dict) and (job is None or j.get("job") == job)]
        if len(jobs) != 1:
            names = ", ".join(str(j.get("job")) for j in data["jobs"] if isinstance(j, dict))
            raise FeedbackError(f"pick one job with --job (jobs: {names})")
        return jobs[0].get("diagnosis") or {}
    if isinstance(data, list):
        if len(data) != 1:
            raise FeedbackError("the file has several diagnoses; save one with `analyze <one log> --format json`")
        data = data[0]
    return data if isinstance(data, dict) else {}


def run_feedback(args: argparse.Namespace) -> int:
    from pipelinedoctor import feedback as fb

    db = args.state_db or os.environ.get("PIPELINEDOCTOR_STATE_DB") or str(Path(".pipelinedoctor") / "state.db")
    try:
        store = Store(db)
        digest = context_from_args(args).digest if getattr(args, "context", None) is not None or \
            os.environ.get("PIPELINEDOCTOR_CONTEXT") else None
        command = args.feedback_command
        if command == "add":
            fid = fb.add(store, _load_diagnosis(args.diagnosis, args.job), args.verdict, args.cause, args.fix,
                         args.source, args.reporter, digest)
            print(f"Saved feedback {fid} (unverified). Another person can confirm it with: "
                  f"pipelinedoctor feedback verify {fid} --reviewer <name>")
        elif command == "list":
            records = fb.list_feedback(store, args.status)
            if not records:
                print("No feedback yet.")
            for r in records:
                flags = []
                if fb.conflicts(store, r) and r.status in ("unverified", "verified"):
                    flags.append("CONFLICT")
                if fb.stale_reason(r, digest):
                    flags.append("STALE")
                extra = f" -> {r.incident_id}" if r.incident_id else ""
                print(f"{r.id:>4}  {r.status:<10} {r.verdict:<9} by {r.reporter:<12} "
                      f"{(r.cause or '-')[:60]}{extra} {' '.join(flags)}".rstrip())
        elif command == "verify":
            fb.verify(store, args.id, args.reviewer)
            print(f"Feedback {args.id} verified.")
        elif command == "reject":
            fb.reject(store, args.id, args.reviewer)
            print(f"Feedback {args.id} rejected.")
        elif command == "promote":
            print(f"Feedback {args.id}: {fb.promote(store, args.id, args.approver, args.kb, digest, args.accept_stale)} "
                  f"in {args.kb}")
    except (fb.FeedbackError, StoreError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_INPUT_ERROR
    return EXIT_OK


def write_github_summary(markdown: str) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        print("warning: GITHUB_STEP_SUMMARY is not set (not running in GitHub Actions); summary skipped",
              file=sys.stderr)
        return
    with open(path, "a", encoding="utf-8") as summary:
        summary.write(markdown + "\n")


def new_run_dir() -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return Path(".pipelinedoctor") / "runs" / f"{stamp}-{uuid.uuid4().hex[:8]}"


def run_run(args: argparse.Namespace) -> int:
    command = args.cmd[1:] if args.cmd and args.cmd[0] == "--" else args.cmd
    if not command:
        print("error: give a command after '--', e.g. pipelinedoctor run -- mvn -B package", file=sys.stderr)
        return EXIT_INPUT_ERROR
    if args.shell and len(command) != 1:
        print("error: with --shell, pass the whole command line as one quoted argument, "
              "e.g. pipelinedoctor run --shell -- \"make build && make test\"", file=sys.stderr)
        return EXIT_INPUT_ERROR
    context = context_from_args(args)
    doctor = Doctor(rules_file=args.rules, kb_file=args.kb, context=context, repo=repo_from_args(args))
    policy = RetryPolicy(enabled=args.allow_retry, max_retries=max(0, args.max_retries),
                         backoff=max(0.0, args.backoff), max_elapsed=max(0.0, args.max_retry_time))
    step = args.step or os.environ.get("PIPELINEDOCTOR_STEP") or None
    run_dir = Path(args.log_dir) if args.log_dir else new_run_dir()
    timeout = args.timeout if args.timeout > 0 else None
    ledger = None
    if not args.no_state:
        ident = run_identity(args.operation_id, step, command=" ".join(command))
        db = args.state_db or os.environ.get("PIPELINEDOCTOR_STATE_DB") or str(Path(".pipelinedoctor") / "state.db")
        try:
            store = Store(db)
        except StoreError as exc:
            if ident.stable:  # duplicates can't be detected without the store, so don't risk running twice
                print(f"error: the state store is needed for --operation-id and could not be used: {exc}",
                      file=sys.stderr)
                return EXIT_BLOCKED
            print(f"warning: state store unavailable, this run is not recorded: {exc}", file=sys.stderr)
        else:
            if context.policy.attempt_log_days:
                try:
                    store.cleanup(context.policy.attempt_log_days, str(run_dir.parent))
                except (StoreError, OSError) as exc:
                    print(f"warning: retention cleanup failed: {exc}", file=sys.stderr)
            ledger = RunLedger(store, ident, owner=f"{os.getpid()}-{uuid.uuid4().hex[:8]}", step=step,
                               lease_seconds=(timeout or 3600) * (1 + max(0, args.max_retries)),
                               warn=lambda m: print(f"warning: {m}", file=sys.stderr))
    # Machine formats keep stdout for the report only; progress and command output go to stderr.
    progress = sys.stdout if args.format == "text" else sys.stderr
    result = run_with_healing(
        command, doctor, run_dir, policy=policy,
        use_llm=not args.no_llm, shell=args.shell, timeout=timeout, out=progress,
        team_policy=context.policy, step=step, ledger=ledger,
    )
    diagnosis_md = to_markdown(result.diagnosis) if result.diagnosis else ""
    report = run_summary_markdown(result, diagnosis_md)
    if args.format == "json":
        print(json.dumps({
            "schema_version": JSON_SCHEMA_VERSION,
            "command": result.command, "exit_code": result.exit_code, "healed": result.healed,
            "run_dir": result.run_dir, "run_key": result.run_key, "state": result.state,
            "logs_deleted": result.logs_deleted,
            "attempts": [a.__dict__ for a in result.attempts],
            "diagnosis": result.diagnosis.to_dict() if result.diagnosis else None,
        }, indent=2))
    elif args.format == "markdown":
        print(report)
    else:
        print()
        status = "RECOVERED" if result.healed else ("OK" if result.succeeded else "FAILED")
        state = f"; state {result.state}" if result.state else ""
        print(f"[pipelinedoctor] {status} after {len(result.attempts)} attempt(s); logs in {result.run_dir}{state}")
        for a in result.attempts:
            print(f"  attempt {a.number}: exit {a.exit_code}, {a.outcome}{' - ' + a.detail if a.detail else ''}")
        if result.diagnosis and not result.succeeded:
            print()
            print(to_text(result.diagnosis))
    if args.github_summary:
        write_github_summary(report)
    # Always pass the command's own exit code through, whatever happened in the diagnosis.
    return result.exit_code


def run_lint(args: argparse.Namespace) -> int:
    rules_file = args.rules or str(DEFAULT_RULES)
    kb_file = args.kb or str(DEFAULT_KB)
    issues = lint_rules(rules_file) + lint_incidents(kb_file)
    for folder in args.context or []:
        issues += lint_context(folder, revision=args.context_revision)
    for issue in issues:
        print(issue)
    errors = [i for i in issues if i.level == "error"]
    warnings = [i for i in issues if i.level == "warning"]
    checked = ", ".join([rules_file, kb_file] + (args.context or []))
    print(f"\nLint finished: {len(errors)} error(s), {len(warnings)} warning(s) in {checked}")
    if errors or (args.strict and warnings):
        return EXIT_LINT_FAILED
    return EXIT_OK


def run_rules(args: argparse.Namespace) -> int:
    for rule in load_rules(args.rules):
        print(f"{rule.id:<30} {rule.severity:<7} {rule.category}")
    return EXIT_OK


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "analyze":
            return run_analyze(args)
        if args.command == "lint":
            return run_lint(args)
        if args.command == "run":
            return run_run(args)
        if args.command == "analyze-run":
            return run_analyze_run(args)
        if args.command == "feedback":
            return run_feedback(args)
        return run_rules(args)
    except RulesError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_INPUT_ERROR


if __name__ == "__main__":
    sys.exit(main())
