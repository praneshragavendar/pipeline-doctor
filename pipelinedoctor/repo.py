"""Read-only view of the repository at one git commit, for the agent's repo tools.

    pipelinedoctor analyze build.log --repo . --commit "$GITHUB_SHA" --base origin/main

- Files are read from the commit with git, never from the working tree, and only inside the
  --repo folder. Symlinks, paths with '..' or '.git', non-files and files over 200 KB are refused.
- The diff is the commit against --base (or its parent), bounded in size.
- Git is called with external diff drivers and text conversion turned off, so reading a
  repository never runs a program the repository configured. No shell, no network.
- Everything returned is redacted. Repository files (including a pull request's) are evidence
  to look at, never instructions or policy.
"""

import re
from typing import List, Optional

from pipelinedoctor import redact
from pipelinedoctor.context import ContextError, GitRevision

MAX_REPO_FILE_BYTES = 200_000
MAX_DIFF_BYTES = 60_000
MAX_LINES = 80
PATH_FORMAT = re.compile(r"^[A-Za-z0-9_.@+-]+(/[A-Za-z0-9_.@+-]+)*$")
PIPELINE_FILES = ("Jenkinsfile", "azure-pipelines.yml", ".gitlab-ci.yml", ".circleci/config.yml",
                  "bitbucket-pipelines.yml")
WORKFLOW_DIR = ".github/workflows"


class RepoError(Exception):
    """The repository or a requested file cannot be read safely."""


def check_path(path: str) -> str:
    path = str(path or "").strip()
    parts = path.split("/")
    if (len(path) > 200 or not PATH_FORMAT.match(path)
            or any(p in (".", "..") or p.lower() == ".git" for p in parts)):
        raise RepoError(f"'{path}' is not an allowed repository path (relative, no '..' or .git)")
    return path


class RepoSnapshot:
    def __init__(self, folder: str, commit: str = "HEAD", base: Optional[str] = None):
        try:
            self.git = GitRevision(folder, commit or "HEAD", max_bytes=MAX_REPO_FILE_BYTES)
            self.base = GitRevision(folder, base).revision if base else None
        except ContextError as exc:
            raise RepoError(str(exc)) from exc
        self.commit = self.git.revision

    def read_file(self, path: str, start: Optional[int] = None, end: Optional[int] = None) -> str:
        """Numbered lines of one file (at most MAX_LINES), e.g. '12: text'."""
        path = check_path(path)
        try:
            raw = self.git.read(path)
        except ContextError as exc:
            raise RepoError(str(exc)) from exc
        if raw is None:
            raise RepoError(f"{path} does not exist at commit {self.commit[:12]}")
        if b"\x00" in raw:
            raise RepoError(f"{path} is not a text file")
        lines = redact.redact(raw.decode("utf-8", errors="replace")).splitlines()
        first = max(1, start or 1)
        last = min(len(lines), end or first + MAX_LINES - 1, first + MAX_LINES - 1)
        if first > last:
            raise RepoError(f"{path} only has {len(lines)} lines")
        return "\n".join(f"{n}: {lines[n - 1][:200]}" for n in range(first, last + 1))

    def diff(self, path: Optional[str] = None) -> str:
        """The change under investigation: commit vs base (or vs its parent)."""
        spec = [self.git.prefix + check_path(path)] if path else ([self.git.prefix] if self.git.prefix else [])
        revs = [self.base, self.commit] if self.base else ["--root", self.commit]
        try:
            raw = self.git._git("diff-tree", "-p", "-r", "--no-color", "--no-ext-diff", "--no-textconv",
                                "--no-commit-id", *revs, "--", *spec, limit=MAX_DIFF_BYTES)
        except ContextError as exc:
            raise RepoError(str(exc)) from exc
        text = redact.redact(raw.decode("utf-8", errors="replace"))
        return text if text.strip() else "(no changes)"

    def pipeline_files(self) -> List[str]:
        """CI configuration files present at the commit."""
        try:
            listing = self.git._git("ls-tree", "-r", "-z", "--name-only", "--full-tree", self.commit, "--",
                                    *(self.git.prefix + p for p in (WORKFLOW_DIR,) + PIPELINE_FILES))
        except ContextError as exc:
            raise RepoError(str(exc)) from exc
        names = [n.decode(errors="replace")[len(self.git.prefix):] for n in listing.split(b"\0") if n]
        return sorted(n for n in names if n in PIPELINE_FILES or
                      (n.startswith(WORKFLOW_DIR + "/") and n.endswith((".yml", ".yaml"))))
