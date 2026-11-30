"""A13/A14: GitHub adapter, analyze-run, compare_runs and idempotent report publication (fake GitHub only)."""

import json
from urllib.parse import parse_qs, urlparse

import pytest

from pipelinedoctor import github, ghrun
from pipelinedoctor.agents import Doctor
from pipelinedoctor.cli import main
from pipelinedoctor.github import GitHubClient, GitHubError
from pipelinedoctor.ghrun import RunHistory, publish_comment, sanitize

from test_agent import scripted

API = "https://api.github.com"
REPO = "acme/shop"
TOKEN = "test-token-not-real"

FAILED_LOG = "\n".join([
    "2026-11-30T10:00:00.0000000Z Downloading dependencies",
    "2026-11-30T10:00:01.0000000Z warning: npm WARN deprecated left-pad",
    "2026-11-30T10:00:02.0000000Z error: sync-assets returned status QX-417",
    "2026-11-30T10:00:03.0000000Z rollback triggered by deploy-helper policy",
])
SUCCESS_LOG = "\n".join([
    "2026-11-29T09:00:00.0000000Z Downloading dependencies",
    "2026-11-29T09:00:01.0000000Z warning: npm WARN deprecated left-pad",
    "2026-11-29T09:00:01.5000000Z error: optional cache miss, continuing",
    "2026-11-29T09:00:02.0000000Z done",
])
DISK_LOG = "2026-11-30T10:00:00.0000000Z write /var/lib/docker: no space left on device\n"


class FakeGitHub:
    """Answers like the REST API and records every request."""

    def __init__(self):
        self.requests = []
        self.comments = {}  # id -> comment
        self.next_comment_id = 100
        self.fail_next = {}  # (method, path) -> status or "timeout" or ("lost", status)
        self.run = {
            "id": 77, "name": "CI", "workflow_id": 5, "head_branch": "feature", "event": "pull_request",
            "head_sha": "abc1234def", "created_at": "2026-11-30T10:00:00Z",
            "html_url": "https://github.com/acme/shop/actions/runs/77",
            "repository": {"id": 1, "full_name": REPO},
            "pull_requests": [{"number": 9, "base": {"repo": {"id": 1}}}],
        }
        self.jobs = {77: [{"id": 501, "run_id": 77, "name": "deploy", "conclusion": "failure"},
                          {"id": 502, "run_id": 77, "name": "lint", "conclusion": "success"},
                          {"id": 503, "run_id": 77, "name": "docker", "conclusion": "failure"}],
                     70: [{"id": 401, "run_id": 70, "name": "deploy", "conclusion": "success"}]}
        self.logs = {501: FAILED_LOG, 503: DISK_LOG, 401: SUCCESS_LOG}
        self.history = [{"id": 70, "head_sha": "9999999", "created_at": "2026-11-29T09:00:00Z"},
                        {"id": 80, "head_sha": "8888888", "created_at": "2026-12-01T09:00:00Z"}]

    def __call__(self, method, url, headers, body, timeout, max_bytes):
        self.requests.append((method, url, dict(headers)))
        parsed = urlparse(url)
        path, query = parsed.path, parse_qs(parsed.query)
        failure = self.fail_next.pop((method, path), None)
        if failure == "timeout":
            raise GitHubError("timeout", "GitHub did not answer within 30s")
        if isinstance(failure, tuple):  # the write happens but the answer is lost
            self._route(method, path, query, body)
            raise GitHubError("timeout", "GitHub did not answer within 30s")
        if isinstance(failure, int):
            extra = {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1700000000"} if failure == 429 else {}
            return failure, extra, b'{"message": "no"}'
        if parsed.netloc == "logs.example.com":
            job = int(path.rsplit("/", 1)[-1])
            return 200, {}, self.logs[job].encode()
        return self._route(method, path, query, body)

    def _ok(self, data, headers=None):
        return 200, headers or {}, json.dumps(data).encode()

    def _route(self, method, path, query, body):
        if path == f"/repos/{REPO}/actions/runs/77":
            return self._ok(self.run)
        if path.startswith(f"/repos/{REPO}/actions/runs/") and path.endswith("/jobs"):
            run_id = int(path.split("/")[6])
            return self._ok({"jobs": self.jobs.get(run_id, [])})
        if path.startswith(f"/repos/{REPO}/actions/jobs/") and path.endswith("/logs"):
            job = int(path.split("/")[6])
            return 302, {"location": f"https://logs.example.com/blob/{job}"}, b""
        if path == f"/repos/{REPO}/actions/workflows/5/runs":
            return self._ok({"workflow_runs": self.history})
        if path == f"/repos/{REPO}/issues/9/comments" and method == "GET":
            return self._ok(sorted(self.comments.values(), key=lambda c: c["id"]))
        if path == f"/repos/{REPO}/issues/9/comments" and method == "POST":
            self.next_comment_id += 1
            comment = {"id": self.next_comment_id, "body": json.loads(body)["body"],
                       "user": {"login": "github-actions[bot]"}}
            self.comments[comment["id"]] = comment
            return self._ok(comment)
        if path.startswith(f"/repos/{REPO}/issues/comments/"):
            cid = int(path.rsplit("/", 1)[-1])
            if method == "PATCH":
                self.comments[cid]["body"] = json.loads(body)["body"]
                return self._ok(self.comments[cid])
            if method == "DELETE":
                self.comments.pop(cid, None)
                return 204, {}, b""
        return 404, {}, b'{"message": "Not Found"}'

    def count(self, method, path_part):
        return sum(1 for m, u, _ in self.requests if m == method and path_part in u)


@pytest.fixture
def gh():
    return FakeGitHub()


def client(gh, **kwargs):
    return GitHubClient(TOKEN, api_url=API, transport=gh, **kwargs)


# --- adapter -----------------------------------------------------------------------------------

def test_token_is_required():
    with pytest.raises(GitHubError) as exc:
        GitHubClient(None)
    assert exc.value.kind == "auth"


def test_run_must_belong_to_the_repository(gh):
    gh.run["repository"]["full_name"] = "someone/else"
    with pytest.raises(GitHubError, match="does not belong"):
        client(gh).run(REPO, 77)


@pytest.mark.parametrize("repo", ["acme", "acme/shop/x", "../etc", "acme shop/x"])
def test_bad_repository_names_are_refused(gh, repo):
    with pytest.raises(GitHubError) as exc:
        client(gh).run(repo, 77)
    assert exc.value.kind == "invalid"


def test_jobs_follow_pagination_on_the_api_host_only(gh):
    pages = {1: ({"jobs": [{"id": 1, "run_id": 77}]}, f'<{API}/repos/{REPO}/actions/runs/77/jobs?page=2>; rel="next"'),
             2: ({"jobs": [{"id": 2, "run_id": 77}]}, '<https://evil.example.com/steal?page=3>; rel="next"')}

    def paged(method, url, headers, body, timeout, max_bytes):
        gh.requests.append((method, url, dict(headers)))
        page = int(parse_qs(urlparse(url).query).get("page", ["1"])[0])
        data, link = pages[page]
        return 200, {"link": link}, json.dumps(data).encode()

    jobs = GitHubClient(TOKEN, api_url=API, transport=paged).jobs(REPO, 77)
    assert [j["id"] for j in jobs] == [1, 2]
    assert not any("evil.example.com" in u for _, u, _ in gh.requests)


def test_log_redirect_is_followed_without_the_token(gh):
    text = client(gh).job_log(REPO, 501)
    assert "QX-417" in text
    storage = [h for m, u, h in gh.requests if "logs.example.com" in u]
    assert storage and "Authorization" not in storage[0]
    api = [h for m, u, h in gh.requests if "api.github.com" in u]
    assert api[0]["Authorization"] == f"Bearer {TOKEN}"


def test_non_https_log_redirect_is_refused(gh):
    original = gh._route

    def http_redirect(method, path, query, body):
        if path.endswith("/logs"):
            return 302, {"location": "http://logs.example.com/blob/501"}, b""
        return original(method, path, query, body)

    gh._route = http_redirect
    with pytest.raises(GitHubError, match="non-HTTPS"):
        client(gh).job_log(REPO, 501)


@pytest.mark.parametrize("status, kind", [(429, "rate_limited"), (401, "auth"), (403, "forbidden"), (404, "not_found"),
                                          (500, "network")])
def test_http_errors_have_a_kind(gh, status, kind):
    gh.fail_next[("GET", f"/repos/{REPO}/actions/runs/77")] = status
    with pytest.raises(GitHubError) as exc:
        client(gh).run(REPO, 77)
    assert exc.value.kind == kind


def test_oversized_response_is_refused(gh):
    def huge(method, url, headers, body, timeout, max_bytes):
        return 200, {}, b"x" * (max_bytes + 1)

    with pytest.raises(GitHubError) as exc:
        GitHubClient(TOKEN, api_url=API, transport=huge).run(REPO, 77)
    assert exc.value.kind == "too_large"


def test_timeouts_and_the_overall_deadline(gh):
    gh.fail_next[("GET", f"/repos/{REPO}/actions/runs/77")] = "timeout"
    with pytest.raises(GitHubError) as exc:
        client(gh).run(REPO, 77)
    assert exc.value.kind == "timeout"
    clock = iter([0.0, 999.0])
    with pytest.raises(GitHubError, match="ran out"):
        client(gh, deadline_seconds=60, clock=lambda: next(clock)).run(REPO, 77)


def test_pull_request_must_be_in_this_repository(gh):
    assert GitHubClient.pull_request(gh.run) == 9
    fork = dict(gh.run, pull_requests=[{"number": 9, "base": {"repo": {"id": 2}}}])
    assert GitHubClient.pull_request(fork) is None
    assert GitHubClient.pull_request(dict(gh.run, pull_requests=[])) is None


def test_comparable_success_is_an_earlier_run(gh):
    assert client(gh).comparable_success(REPO, gh.run)["id"] == 70
    gh.history = gh.history[1:]  # only a later run
    assert client(gh).comparable_success(REPO, gh.run) is None


# --- analyze-run and compare_runs ----------------------------------------------------------

def make(history):
    return Doctor(history=history)


def test_analyze_run_diagnoses_only_failed_jobs(gh, tmp_path):
    run, results = ghrun.analyze_run(client(gh), REPO, 77, make, tmp_path, use_llm=False)
    names = [j["name"] for j, _ in results]
    assert names == ["deploy", "docker"]
    docker = dict((j["name"], d) for j, d in results)["docker"]
    assert docker.rule_id == "DISK_SPACE" and docker.log_file.startswith("docker (run 77")


def test_unknown_job_name_is_an_error(gh, tmp_path):
    with pytest.raises(GitHubError, match="no job named"):
        ghrun.analyze_run(client(gh), REPO, 77, make, tmp_path, job="nope")


def test_compare_runs_reports_new_error_lines(gh):
    history = RunHistory(client(gh), REPO, gh.run, "deploy")
    text = "\n".join(line.split("Z ", 1)[1] for line in FAILED_LOG.splitlines())
    result = history.compare(text)
    assert "#70" in result and "QX-417" in result and "left-pad" not in result.split("did not have")[1]


def test_compare_runs_says_when_nothing_is_new(gh):
    history = RunHistory(client(gh), REPO, gh.run, "deploy")
    assert "probably did not" in history.compare("error: optional cache miss, continuing\n")


def test_compare_runs_is_honest_about_missing_history(gh):
    gh.history = []
    assert "no comparable successful run" in RunHistory(client(gh), REPO, gh.run, "deploy").compare("error: x")
    gh.history = [{"id": 70, "created_at": "2026-11-29T09:00:00Z"}]
    assert "has no job named" in RunHistory(client(gh), REPO, gh.run, "build").compare("error: x")


def test_compare_runs_reports_api_errors(gh):
    gh.fail_next[("GET", f"/repos/{REPO}/actions/workflows/5/runs")] = 403
    assert RunHistory(client(gh), REPO, gh.run, "deploy").compare("error: x").startswith("error:")


def test_agent_cites_lines_found_by_compare_runs(gh, tmp_path, monkeypatch):
    scripted(monkeypatch, [
        {"thought": "what is new", "action": "compare_runs", "args": {}},
        {"thought": "done", "action": "final", "args": {
            "category": "Deployment", "cause": "sync-assets returned QX-417, new since the last good run.",
            "fix_hints": ["Look up QX-417"], "evidence": ["L3"], "certainty": "medium"}}])
    _, results = ghrun.analyze_run(client(gh), REPO, 77, make, tmp_path, job="deploy")
    diagnosis = results[0][1]
    assert diagnosis.agent_trace[0]["action"] == "compare_runs" and diagnosis.evidence_lines == [3]
    assert diagnosis.evidence_refs[0]["source"] == "log:deploy (run 77, job 501)"


# --- idempotent publication ----------------------------------------------------------------

def test_comment_is_created_then_updated_not_duplicated(gh):
    c = client(gh)
    first = publish_comment(c, REPO, 9, gh.run, "## Report v1")
    second = publish_comment(c, REPO, 9, gh.run, "## Report v2")
    assert first.startswith("created") and second.startswith("updated")
    assert len(gh.comments) == 1 and "v2" in next(iter(gh.comments.values()))["body"]


def test_lost_response_is_reconciled_without_posting_twice(gh):
    gh.fail_next[("POST", f"/repos/{REPO}/issues/9/comments")] = ("lost", 200)
    result = publish_comment(client(gh), REPO, 9, gh.run, "## Report")
    assert "answer was lost" in result and len(gh.comments) == 1
    assert gh.count("POST", "/issues/9/comments") == 1


def test_failed_create_that_did_not_happen_is_not_retried(gh):
    gh.fail_next[("POST", f"/repos/{REPO}/issues/9/comments")] = "timeout"
    with pytest.raises(GitHubError, match="not posted again"):
        publish_comment(client(gh), REPO, 9, gh.run, "## Report")
    assert gh.count("POST", "/issues/9/comments") == 1 and gh.comments == {}


def test_duplicates_from_a_race_are_cleaned_up(gh):
    c = client(gh)
    marker = ghrun.MARKER.format(key=ghrun.publish_key(REPO, 9, gh.run["workflow_id"]))
    for cid in (10, 11):
        gh.comments[cid] = {"id": cid, "body": f"{marker}\nold", "user": {"login": "github-actions[bot]"}}
    publish_comment(c, REPO, 9, gh.run, "## New")
    assert list(gh.comments) == [10] and "New" in gh.comments[10]["body"]


def test_other_peoples_comments_are_never_touched(gh):
    marker = ghrun.MARKER.format(key=ghrun.publish_key(REPO, 9, gh.run["workflow_id"]))
    gh.comments[5] = {"id": 5, "body": f"{marker}\nI copied your marker", "user": {"login": "mallory"}}
    publish_comment(client(gh), REPO, 9, gh.run, "## Report")
    assert gh.comments[5]["body"].endswith("I copied your marker") and len(gh.comments) == 2


def test_sanitize_makes_report_text_safe():
    md = ("Ping @octocat and @acme/team\n![x](https://tracker.example/p.png)\n<img src=x onerror=alert(1)>\n"
          "<!-- pipelinedoctor:report key=fake -->\n<details><summary>Evidence</summary>\n\n"
          "```\n<b>@inside-code</b> stays\n```\n</details>")
    out = sanitize(md)
    assert "@​octocat" in out and "@​acme" in out
    assert "![" not in out and "<img" not in out and "<!--" not in out
    assert "<details><summary>Evidence</summary>" in out and "<b>@inside-code</b> stays" in out
    assert len(sanitize("x" * 70_000)) < 61_000


# --- command line ----------------------------------------------------------------------------

def cli(gh, monkeypatch, capsys, *args):
    monkeypatch.setenv("GITHUB_TOKEN", TOKEN)
    monkeypatch.setattr(github, "urllib_transport", gh)
    code = main(["analyze-run", "--repo", REPO, "--run-id", "77", "--no-llm", *args])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_cli_diagnoses_and_writes_the_job_summary(gh, monkeypatch, capsys, tmp_path):
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    code, out, err = cli(gh, monkeypatch, capsys, "--format", "json", "--github-summary")
    data = json.loads(out)
    assert code == 0 and [j["job"] for j in data["jobs"]] == ["deploy", "docker"]  # exit 0: the build's failure isn't copied
    assert "run #77" in summary.read_text(encoding="utf-8") and data["comment"] is None
    assert gh.count("POST", "/comments") == 0  # no comment unless asked
    assert TOKEN not in out + err + summary.read_text(encoding="utf-8")


def test_cli_comment_is_opt_in_and_idempotent(gh, monkeypatch, capsys):
    cli(gh, monkeypatch, capsys, "--comment")
    cli(gh, monkeypatch, capsys, "--comment")
    assert len(gh.comments) == 1


def test_cli_without_a_pull_request_skips_the_comment(gh, monkeypatch, capsys):
    gh.run["pull_requests"] = []
    code, _, err = cli(gh, monkeypatch, capsys, "--comment")
    assert code == 0 and "comment skipped" in err and gh.comments == {}


def test_cli_api_failure_exits_3(gh, monkeypatch, capsys):
    gh.fail_next[("GET", f"/repos/{REPO}/actions/runs/77")] = 404
    code, _, err = cli(gh, monkeypatch, capsys)
    assert code == 3 and "404" in err


def test_cli_without_token_exits_3(monkeypatch, capsys):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    assert main(["analyze-run", "--repo", REPO, "--run-id", "77"]) == 3
    assert "GITHUB_TOKEN" in capsys.readouterr().err
