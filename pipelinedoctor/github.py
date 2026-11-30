"""Read-mostly GitHub adapter for `pipelinedoctor analyze-run`.

It fetches one workflow run, its failed jobs, each job's log and the last comparable successful run,
and (only when asked) creates or updates one PR comment. Everything goes through the REST API with a
token from the environment (GITHUB_TOKEN or GH_TOKEN); nothing is checked out or executed.

Limits and safety:
- Every request has a timeout; the whole fetch shares one deadline. JSON responses are capped at
  5 MB, job logs at 20 MB. Pagination follows `Link: rel="next"` on the API host only, up to 10 pages.
- Log downloads are redirects to a storage host: the redirect is followed WITHOUT the token.
- Rate limits, missing permissions, unknown runs and timeouts become GitHubError with a kind and a
  plain-English reason. Nothing retries in a loop.
- The run must belong to the repository asked for, and a PR is only used if its base is that
  repository (pushes and fork PRs have none, so no comment is possible there).

Minimum token permissions: `actions: read` (runs, jobs, logs); add `pull-requests: write` only for
`--comment`.
"""

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple

API_URL = "https://api.github.com"
TIMEOUT_SECONDS = 30.0
DEADLINE_SECONDS = 300.0
MAX_JSON_BYTES = 5_000_000
MAX_LOG_BYTES = 20_000_000
MAX_PAGES = 10
REPO_FORMAT = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
FAILED = ("failure", "timed_out")

# transport(method, url, headers, body, timeout, max_bytes) -> (status, headers (lower-case), body bytes)
Transport = Callable[[str, str, Dict[str, str], Optional[bytes], float, int], Tuple[int, Dict[str, str], bytes]]


class GitHubError(Exception):
    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind  # auth, forbidden, not_found, rate_limited, timeout, too_large, invalid, network


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # handled by the caller, so the token is never sent to another host


def urllib_transport(method: str, url: str, headers: Dict[str, str], body: Optional[bytes], timeout: float,
                     max_bytes: int) -> Tuple[int, Dict[str, str], bytes]:
    opener = urllib.request.build_opener(_NoRedirect)
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with opener.open(request, timeout=timeout) as response:
            return response.status, {k.lower(): v for k, v in response.headers.items()}, response.read(max_bytes + 1)
    except urllib.error.HTTPError as exc:
        return exc.code, {k.lower(): v for k, v in (exc.headers or {}).items()}, exc.read(min(max_bytes, 100_000) + 1)
    except (TimeoutError, OSError) as exc:
        if "timed out" in str(exc).lower():
            raise GitHubError("timeout", f"GitHub did not answer within {timeout:g}s") from exc
        raise GitHubError("network", f"could not reach GitHub: {exc}") from exc


def check_repo(repo: str) -> str:
    if not REPO_FORMAT.match(repo or "") or any(part in (".", "..") for part in repo.split("/")):
        raise GitHubError("invalid", f"'{repo}' is not an owner/name repository")
    return repo


class GitHubClient:
    def __init__(self, token: Optional[str], api_url: str = API_URL, transport: Optional[Transport] = None,
                 timeout: float = TIMEOUT_SECONDS, deadline_seconds: float = DEADLINE_SECONDS,
                 clock: Callable[[], float] = time.monotonic):
        if not token:
            raise GitHubError("auth", "no GitHub token: set GITHUB_TOKEN (or GH_TOKEN)")
        self.token = token
        self.api_url = api_url.rstrip("/")
        self.host = urllib.parse.urlparse(self.api_url).netloc
        self.transport = transport or urllib_transport
        self.timeout, self.clock = timeout, clock
        self.deadline = clock() + deadline_seconds

    # --- HTTP -----------------------------------------------------------------------------------

    def _send(self, method: str, url: str, body: Any = None, auth: bool = True, accept: str = "application/vnd.github+json",
              max_bytes: int = MAX_JSON_BYTES) -> Tuple[int, Dict[str, str], bytes]:
        left = self.deadline - self.clock()
        if left <= 0:
            raise GitHubError("timeout", "the time allowed for talking to GitHub ran out")
        headers = {"Accept": accept, "User-Agent": "pipelinedoctor", "X-GitHub-Api-Version": "2022-11-28"}
        if auth:
            headers["Authorization"] = f"Bearer {self.token}"
        data = json.dumps(body).encode() if body is not None else None
        if data is not None:
            headers["Content-Type"] = "application/json"
        status, response_headers, raw = self.transport(method, url, headers, data, min(self.timeout, left), max_bytes)
        if len(raw) > max_bytes:
            raise GitHubError("too_large", f"GitHub's response was larger than {max_bytes} bytes")
        if status in (403, 429) and (response_headers.get("x-ratelimit-remaining") == "0"
                                     or "retry-after" in response_headers):
            reset = response_headers.get("x-ratelimit-reset") or response_headers.get("retry-after", "?")
            raise GitHubError("rate_limited", f"GitHub rate limit reached (resets at {reset}); try again later")
        if status == 401:
            raise GitHubError("auth", "GitHub rejected the token (401)")
        if status == 403:
            raise GitHubError("forbidden", "the token is not allowed to do this (403); check its permissions")
        if status == 404:
            raise GitHubError("not_found", f"not found on GitHub (404): {urllib.parse.urlparse(url).path}")
        if status >= 400:
            raise GitHubError("network", f"GitHub answered HTTP {status}")
        return status, response_headers, raw

    def _json(self, method: str, path: str, params: Optional[Dict[str, Any]] = None, body: Any = None) -> Any:
        url = self.api_url + path + ("?" + urllib.parse.urlencode(params) if params else "")
        _, headers, raw = self._send(method, url, body)
        try:
            return json.loads(raw.decode("utf-8")) if raw else None
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise GitHubError("invalid", f"GitHub returned something that is not JSON: {exc}") from exc

    def _paged(self, path: str, params: Dict[str, Any], key: Optional[str] = None) -> List[dict]:
        url: Optional[str] = self.api_url + path + "?" + urllib.parse.urlencode(dict(params, per_page=100))
        items: List[dict] = []
        for _ in range(MAX_PAGES):
            if url is None:
                break
            _, headers, raw = self._send("GET", url)
            try:
                page = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise GitHubError("invalid", f"GitHub returned something that is not JSON: {exc}") from exc
            page = page.get(key) if key and isinstance(page, dict) else page
            if not isinstance(page, list):
                raise GitHubError("invalid", "GitHub returned an unexpected page shape")
            items.extend(i for i in page if isinstance(i, dict))
            url = self._next_link(headers.get("link", ""))
        return items

    def _next_link(self, header: str) -> Optional[str]:
        for part in header.split(","):
            match = re.search(r'<([^>]+)>\s*;\s*rel="next"', part)
            if match:
                url = match.group(1)
                # Only ever follow pagination on the API host, so the token can't be sent elsewhere.
                return url if urllib.parse.urlparse(url).netloc == self.host else None
        return None

    # --- runs, jobs, logs ---------------------------------------------------------------------

    def run(self, repo: str, run_id: int) -> dict:
        run = self._json("GET", f"/repos/{check_repo(repo)}/actions/runs/{int(run_id)}")
        if not isinstance(run, dict) or not isinstance(run.get("repository"), dict):
            raise GitHubError("invalid", "GitHub returned an unexpected run")
        if str(run["repository"].get("full_name", "")).lower() != repo.lower() or run.get("id") != int(run_id):
            raise GitHubError("invalid", f"run {run_id} does not belong to {repo}")
        return run

    def jobs(self, repo: str, run_id: int) -> List[dict]:
        jobs = self._paged(f"/repos/{check_repo(repo)}/actions/runs/{int(run_id)}/jobs", {"filter": "latest"}, "jobs")
        return [j for j in jobs if j.get("run_id") == int(run_id)]

    def job_log(self, repo: str, job_id: int) -> str:
        status, headers, raw = self._send("GET", f"{self.api_url}/repos/{check_repo(repo)}/actions/jobs/{int(job_id)}/logs",
                                          accept="application/vnd.github+json", max_bytes=MAX_LOG_BYTES)
        if status in (301, 302, 303, 307, 308):
            location = headers.get("location", "")
            if not location.startswith("https://"):
                raise GitHubError("invalid", "GitHub redirected the log download to a non-HTTPS address")
            _, _, raw = self._send("GET", location, auth=False, accept="*/*", max_bytes=MAX_LOG_BYTES)
        return raw.decode("utf-8", errors="replace")

    def comparable_success(self, repo: str, run: dict) -> Optional[dict]:
        """The latest earlier successful run of the same workflow, branch and event, or None."""
        workflow, branch = run.get("workflow_id"), run.get("head_branch")
        if not workflow or not branch:
            return None
        params = {"branch": branch, "status": "success", "event": run.get("event", "")}
        runs = self._json("GET", f"/repos/{check_repo(repo)}/actions/workflows/{int(workflow)}/runs",
                          dict(params, per_page=30))
        candidates = runs.get("workflow_runs", []) if isinstance(runs, dict) else []
        earlier = [r for r in candidates if isinstance(r, dict) and r.get("id") != run.get("id")
                   and str(r.get("created_at", "")) < str(run.get("created_at", ""))]
        return earlier[0] if earlier else None

    @staticmethod
    def pull_request(run: dict) -> Optional[int]:
        """The PR this run belongs to, only if its base is the run's own repository."""
        repo_id = run.get("repository", {}).get("id")
        for pr in run.get("pull_requests") or []:
            if isinstance(pr, dict) and pr.get("base", {}).get("repo", {}).get("id") == repo_id and pr.get("number"):
                return int(pr["number"])
        return None

    # --- PR comments (only with --comment) ----------------------------------------------------

    def comments(self, repo: str, number: int) -> List[dict]:
        return self._paged(f"/repos/{check_repo(repo)}/issues/{int(number)}/comments", {})

    def create_comment(self, repo: str, number: int, body: str) -> dict:
        return self._json("POST", f"/repos/{check_repo(repo)}/issues/{int(number)}/comments", body={"body": body})

    def update_comment(self, repo: str, comment_id: int, body: str) -> dict:
        return self._json("PATCH", f"/repos/{check_repo(repo)}/issues/comments/{int(comment_id)}", body={"body": body})

    def delete_comment(self, repo: str, comment_id: int) -> None:
        self._json("DELETE", f"/repos/{check_repo(repo)}/issues/comments/{int(comment_id)}")
