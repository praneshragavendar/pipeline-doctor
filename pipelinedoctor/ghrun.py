"""`pipelinedoctor analyze-run`: diagnose the failed jobs of a GitHub Actions run, and publish the report.

    pipelinedoctor analyze-run --repo owner/name --run-id 123456 --github-summary [--comment]

- Reads the run, its failed jobs and their logs through the API (github.py). Nothing from the
  pull request is checked out or run, so it is safe in a privileged `workflow_run` job.
- compare_runs (an agent tool) compares the failed job's error lines with the same job in the last
  comparable successful run: same workflow, branch and event, before this run. When there is none,
  it says so instead of guessing.
- The job summary is the default report. A PR comment is opt-in (--comment) and idempotent: one
  comment per pull request and workflow, found again by a hidden marker and updated, never duplicated.
  A create whose answer was lost is checked for before anything is written again.
- This command's exit code is about the diagnosis job itself (0 = done, 3 = could not read the run);
  it never copies the failed build's status.
"""

import hashlib
import re
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from pipelinedoctor import investigator, redact
from pipelinedoctor.github import FAILED, GitHubClient, GitHubError
from pipelinedoctor.log_reader import error_lines
from pipelinedoctor.models import Diagnosis
from pipelinedoctor.report import to_markdown

MARKER = "<!-- pipelinedoctor:report key={key} -->"
MAX_COMMENT_CHARS = 60_000  # GitHub's limit is 65,536
TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T[\d:.]+Z\s?")
FENCE = re.compile(r"^\s*`{3,}")
ALLOWED_TAG = re.compile(r"<(?!/?(details|summary)>)")


def _normalize(line: str) -> str:
    """GitHub log lines start with a timestamp; compare the rest."""
    return TIMESTAMP.sub("", line).strip()


class RunHistory:
    """compare_runs for one failed job, backed by the last comparable successful run."""

    def __init__(self, client: GitHubClient, repo: str, run: dict, job_name: str):
        self.client, self.repo, self.run, self.job_name = client, repo, run, job_name
        self._success_log: Optional[str] = None
        self._summary = ""
        self.cache_id = f"{repo.lower()}:{run.get('id')}:{job_name}"

    def _load(self) -> Optional[str]:
        if self._success_log is not None:
            return self._success_log
        success = self.client.comparable_success(self.repo, self.run)
        if not success:
            self._summary = (f"no comparable successful run found (workflow {self.run.get('name', '?')}, branch "
                             f"{self.run.get('head_branch', '?')}, event {self.run.get('event', '?')}, before this run); "
                             "there is no history to compare with")
            self._success_log = ""
            return ""
        jobs = [j for j in self.client.jobs(self.repo, success["id"]) if j.get("name") == self.job_name]
        if not jobs:
            self._summary = f"the comparable run #{success['id']} has no job named '{self.job_name}'"
            self._success_log = ""
            return ""
        self._summary = (f"Comparable successful run: #{success['id']} at {str(success.get('head_sha', ''))[:7]} "
                         f"({success.get('created_at', '?')}), job '{self.job_name}'.")
        self._success_log = redact.redact(self.client.job_log(self.repo, jobs[0]["id"]))
        return self._success_log

    def compare(self, text: str) -> str:
        try:
            success_log = self._load()
        except GitHubError as exc:
            return f"error: could not compare runs: {exc}"
        if not success_log:
            return self._summary
        seen = {_normalize(line) for line in success_log.splitlines()}
        numbered = investigator.numbered_error_lines(text, error_lines(text))
        new = [entry for entry in numbered if _normalize(entry.split(": ", 1)[1]) not in seen]
        if not numbered:
            return f"{self._summary}\nThis log has no error-like lines to compare."
        if not new:
            return (f"{self._summary}\nEvery error-like line here also appears in that successful run's log, "
                    "so these lines alone probably did not fail the build.")
        return (f"{self._summary}\nError-like lines here that the successful run did not have "
                f"({len(new)} of {len(numbered)}):\n" + "\n".join(new[:10]))


def analyze_run(client: GitHubClient, repo: str, run_id: int, make_doctor: Callable[[Optional[RunHistory]], object],
                workdir: Path, job: Optional[str] = None, compare: bool = True,
                use_llm: bool = True) -> Tuple[dict, List[Tuple[dict, Diagnosis]]]:
    run = client.run(repo, run_id)
    jobs = client.jobs(repo, run_id)
    targets = [j for j in jobs if j.get("name") == job] if job else [j for j in jobs if j.get("conclusion") in FAILED]
    if job and not targets:
        raise GitHubError("not_found", f"run {run_id} has no job named '{job}'")
    results = []
    for target in targets:
        path = workdir / f"job-{int(target['id'])}.log"
        path.write_text(client.job_log(repo, target["id"]), encoding="utf-8")
        history = RunHistory(client, repo, run, str(target.get("name", ""))) if compare else None
        diagnosis = make_doctor(history).diagnose(str(path), use_llm=use_llm)
        diagnosis.log_file = f"{target.get('name', '?')} (run {run_id}, job {target['id']})"
        for ref in diagnosis.evidence_refs:  # name the job, not the temporary file the log was read from
            if str(ref.get("source", "")).startswith("log:"):
                ref["source"] = f"log:{diagnosis.log_file}"
        results.append((target, diagnosis))
    return run, results


def report_markdown(repo: str, run: dict, results: List[Tuple[dict, Diagnosis]]) -> str:
    link = run.get("html_url", "")
    head = f"## PipelineDoctor: run #{run.get('id')} ({run.get('name', 'workflow')})\n\n"
    if link.startswith("https://"):
        head += f"[Open the run]({link}) · commit `{str(run.get('head_sha', ''))[:7]}`\n\n"
    if not results:
        return head + "No failed jobs to diagnose in this run.\n"
    return head + "\n".join(to_markdown(d) for _, d in results)


def sanitize(markdown: str) -> str:
    """Make report text safe to post: no @-mentions, no images, no raw HTML (except our details/summary),
    nothing that looks like our marker, and within GitHub's size limit. Code blocks are left as they are."""
    out, in_fence = [], False
    for line in markdown.splitlines():
        if FENCE.match(line):
            in_fence = not in_fence
        elif not in_fence:
            line = line.replace("<!--", "&lt;!--")
            line = ALLOWED_TAG.sub("&lt;", line)
            line = re.sub(r"!\[", r"!\\[", line)
            line = re.sub(r"@(?=[A-Za-z0-9])", "@​", line)
        out.append(line)
    text = "\n".join(out)
    if len(text) > MAX_COMMENT_CHARS:
        text = text[:MAX_COMMENT_CHARS] + "\n\n_(report shortened to fit GitHub's comment limit)_"
    return text


def publish_key(repo: str, pr: int, workflow_id) -> str:
    return hashlib.sha256(f"{repo.lower()}|{pr}|{workflow_id}".encode()).hexdigest()[:16]


def publish_comment(client: GitHubClient, repo: str, pr: int, run: dict, markdown: str,
                    author: str = "github-actions[bot]") -> str:
    """Create or update the one PipelineDoctor comment for this PR and workflow. Returns what happened."""
    marker = MARKER.format(key=publish_key(repo, pr, run.get("workflow_id")))
    body = f"{marker}\n{sanitize(markdown)}"

    def ours() -> List[dict]:
        found = [c for c in client.comments(repo, pr) if str(c.get("body", "")).startswith(marker)
                 and c.get("user", {}).get("login") == author]
        return sorted(found, key=lambda c: c.get("id", 0))

    existing = ours()
    if existing:
        client.update_comment(repo, existing[0]["id"], body)
        for extra in existing[1:]:
            client.delete_comment(repo, extra["id"])
        return f"updated comment {existing[0]['id']} on PR #{pr}"
    created = None
    try:
        created = client.create_comment(repo, pr, body)
        note = ""
    except GitHubError as exc:
        if exc.kind not in ("timeout", "network"):
            raise
        note = " (the answer was lost; found it on GitHub)"  # the write may have happened anyway
    after = ours()
    if not after:
        if isinstance(created, dict) and created.get("id"):
            return f"created comment {created['id']} on PR #{pr}"
        raise GitHubError("network", "the comment could not be confirmed on GitHub; it was not posted again")
    keep = after[0]
    if len(after) > 1:  # another publisher raced us: keep the oldest, with this report
        client.update_comment(repo, keep["id"], body)
        for extra in after[1:]:
            client.delete_comment(repo, extra["id"])
    return f"created comment {keep['id']} on PR #{pr}{note}"
