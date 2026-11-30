"""Team context: optional notes and policy from a trusted `.pipelinedoctor/` folder.

    .pipelinedoctor/
        CONTEXT.md               team notes: architecture, build steps, who to escalate to
        policy.yaml              what PipelineDoctor may do (see policy.py)
        runbooks/<name>.md       approved runbooks the agent can read
        services/<name>.md       notes for one service (used with --service)
        environments/<name>.md   notes for one environment (used with --environment)

Trust rules:
- Context is only read from folders named with --context (or PIPELINEDOCTOR_CONTEXT). Several
  folders form layers, outermost first (e.g. an org folder, then the repo's folder).
- With --context-revision, files are read from that git revision instead of the working tree,
  so a pull request that edits `.pipelinedoctor/` cannot change its own policy.
- No context configured, or a folder with none of these files: generic mode, as before.
- A context folder that cannot be read, or a policy file that is invalid, fails closed:
  retries and external AI are switched off, and diagnosis still runs.
- Symlinks, paths outside the folder, binary files and files over 20 KB are refused.
- Text is redacted on load. Every file is recorded with its path, scope, revision and sha256.
- Context describes the team's setup. It is not evidence that a cause is true.
"""

import hashlib
import re
import subprocess
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Iterator, List, Optional, Tuple

import yaml

from pipelinedoctor import redact
from pipelinedoctor.linter import LintIssue
from pipelinedoctor.policy import GENERIC, NAME_FORMAT, PolicyError, TeamPolicy, check_policy_data, resolve_policy

MAX_FILE_BYTES = 20_000
STALE_AFTER_DAYS = 180
GIT_TIMEOUT = 15
REVIEWED = re.compile(r"(?im)^\s*last reviewed:\s*(\d{4}-\d{2}-\d{2})\s*$")
NOT_PROOF = "Team notes (they describe the setup; they are not proof of the cause)"


class ContextError(Exception):
    """A context file or folder cannot be read safely."""


class _Folder:
    """Reads files from a trusted folder on disk, refusing symlinks and paths outside it."""

    revision: Optional[str] = None

    def __init__(self, folder: str):
        path = Path(folder)
        if not path.is_dir():
            raise ContextError(f"context folder {folder} does not exist")
        self.label = folder.rstrip("/\\") or folder
        self.root = path.resolve()

    def read(self, rel: str) -> Optional[bytes]:
        target = self.root
        for part in rel.split("/"):
            target = target / part
            if target.is_symlink():
                raise ContextError(f"{rel} is a symlink; symlinks are not followed")
        try:
            if not target.exists():
                return None
            if not target.resolve().is_relative_to(self.root) or not target.is_file():
                raise ContextError(f"{rel} is not a regular file inside the context folder")
            if target.stat().st_size > MAX_FILE_BYTES:
                raise ContextError(f"{rel} is too large (over {MAX_FILE_BYTES} bytes)")
            return target.read_bytes()
        except OSError as exc:
            raise ContextError(f"{rel} could not be read ({exc.strerror or exc})") from exc

    def names(self, subdir: str) -> List[str]:
        folder = self.root / subdir
        try:
            if folder.is_symlink() or not folder.is_dir():
                return []
            return sorted(p.name for p in folder.iterdir() if p.suffix == ".md")
        except OSError:
            return []


class GitRevision:
    """Reads files as they are in one git commit (never the working tree). Also used for repo tools."""

    def __init__(self, folder: str, revision: str, max_bytes: int = MAX_FILE_BYTES):
        if not Path(folder).is_dir():
            raise ContextError(f"context folder {folder} does not exist")
        if not revision or revision.startswith("-"):
            raise ContextError(f"'{revision}' is not a valid git revision")
        self.cwd = folder
        self.max_bytes = max_bytes
        self.label = folder.rstrip("/\\") or folder
        top = Path(self._git("rev-parse", "--show-toplevel").decode().strip()).resolve()
        try:
            prefix = Path(folder).resolve().relative_to(top).as_posix()
        except ValueError:
            raise ContextError(f"context folder {folder} is not inside its git repository") from None
        self.prefix = "" if prefix == "." else prefix + "/"
        try:
            self.revision = self._git("rev-parse", "--verify", "--quiet", f"{revision}^{{commit}}").decode().strip()
        except ContextError:
            raise ContextError(f"git revision '{revision}' was not found") from None

    def _git(self, *args: str, limit: Optional[int] = None) -> bytes:
        """Run a read-only git command. With `limit`, stop reading after that many bytes."""
        # --literal-pathspecs: '*', '?' and '[' in folder names are plain characters, not wildcards.
        command = ["git", "--literal-pathspecs", "-C", self.cwd, *args]
        try:
            if limit is None:
                done = subprocess.run(command, capture_output=True, timeout=GIT_TIMEOUT, check=False)
                code, out, err = done.returncode, done.stdout, done.stderr
            else:
                with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
                    out = proc.stdout.read(limit + 1)
                    if len(out) > limit:
                        proc.kill()
                        return out[:limit]
                    code, err = proc.wait(timeout=GIT_TIMEOUT), b""
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ContextError(f"git {args[0]} failed: {exc}") from exc
        if code != 0:
            raise ContextError(f"git {args[0]} failed: {err.decode(errors='replace').strip()[:200]}")
        return out

    def read(self, rel: str) -> Optional[bytes]:
        listing = self._git("ls-tree", "-z", "--full-tree", self.revision, "--", self.prefix + rel)
        if not listing:
            return None
        mode, kind, sha = listing.split(b"\t", 1)[0].split()
        if mode == b"120000":
            raise ContextError(f"{rel} is a symlink in git; symlinks are not followed")
        if kind != b"blob":
            raise ContextError(f"{rel} is not a regular file")
        if int(self._git("cat-file", "-s", sha.decode())) > self.max_bytes:
            raise ContextError(f"{rel} is too large (over {self.max_bytes} bytes)")
        return self._git("cat-file", "blob", sha.decode())

    def names(self, subdir: str) -> List[str]:
        return []  # lint lists files on disk only


@dataclass(frozen=True)
class ContextFile:
    kind: str  # "context" or "policy"
    rel: str  # path inside the context folder, e.g. "CONTEXT.md"
    path: str  # folder + rel, for reports
    scope: str  # "layer 1", "service:orders", "environment:staging"
    revision: Optional[str]
    sha256: str  # of the file's bytes, before redaction
    text: str = ""  # redacted text (empty for policy files)

    def cite(self) -> str:
        rev = f", rev {self.revision[:12]}" if self.revision else ""
        return f"{self.rel} ({self.scope}{rev}, sha256:{self.sha256[:12]})"


def _decode(rel: str, raw: bytes) -> str:
    if b"\x00" in raw:
        raise ContextError(f"{rel} is not a text file")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ContextError(f"{rel} is not UTF-8 text") from None


def _first_line(exc: Exception) -> str:
    return (str(exc).strip().splitlines() or [type(exc).__name__])[0]


def _read_text(source, rel: str, scope: str) -> Tuple[Optional[ContextFile], bool]:
    """Read one file. Returns (file or None if absent, whether secret-like text was masked)."""
    raw = source.read(rel)
    if raw is None:
        return None, False
    text = _decode(rel, raw)
    masked = redact.redact(text)
    return ContextFile("context", rel, f"{source.label}/{rel}", scope, source.revision,
                       hashlib.sha256(raw).hexdigest(), masked), masked != text


def _sections(text: str) -> Iterator[Tuple[str, str]]:
    title, body = "", []
    for line in text.splitlines():
        if line.startswith("#"):
            if title or "".join(body).strip():
                yield title, "\n".join(body)
            title, body = line.lstrip("#").strip(), []
        else:
            body.append(line)
    if title or "".join(body).strip():
        yield title, "\n".join(body)


def _stale_note(f: ContextFile, today: date) -> Optional[str]:
    found = REVIEWED.search(f.text)
    if not found:
        return None
    try:
        reviewed = date.fromisoformat(found.group(1))
    except ValueError:
        return f"{f.path} has an invalid 'Last reviewed' date"
    days = (today - reviewed).days
    if days > STALE_AFTER_DAYS:
        return f"{f.path} was last reviewed {days} days ago; check it is still accurate"
    return None


@dataclass
class TeamContext:
    policy: TeamPolicy = GENERIC
    files: List[ContextFile] = field(default_factory=list)  # descriptive notes the agent can read
    policy_files: List[ContextFile] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    sources: list = field(default_factory=list)

    def provenance(self) -> List[dict]:
        return [{"kind": f.kind, "path": f.path, "scope": f.scope, "revision": f.revision, "sha256": f.sha256}
                for f in self.policy_files + self.files]

    @property
    def digest(self) -> str:
        """One hash for everything loaded; it changes only when content (or where it applies) changes."""
        lines = sorted(f"{f.kind}:{f.scope}:{f.rel}:{f.sha256}" for f in self.policy_files + self.files)
        return hashlib.sha256("\n".join(lines).encode()).hexdigest()

    def get_context(self, section: str) -> str:
        """Agent tool: with no section, list the sections; with one, return the matching sections."""
        if not self.files:
            return "no team context is configured"
        wanted = str(section or "").strip().lower()
        if not wanted:
            lines = [f"{NOT_PROOF}. Sections:"]
            for f in self.files:
                titles = [t for t, _ in _sections(f.text) if t]
                lines.append(f"- {f.cite()}: {', '.join(titles) or '(no headings)'}")
            lines.append('Call get_context with {"section": "<name>"} to read one.')
            return "\n".join(lines)
        found = [f"[{f.cite()}] {title}\n{body.strip()}" for f in self.files
                 for title, body in _sections(f.text) if wanted in title.lower()]
        if not found:
            return f"no section matches '{section}'; call get_context with no section to list them"
        return f"{NOT_PROOF}:\n" + "\n\n".join(found)

    def get_runbook(self, name: str) -> str:
        """Agent tool: read runbooks/<name>.md from the innermost layer that has it."""
        name = str(name or "").strip()
        name = name[:-3] if name.endswith(".md") else name
        if not NAME_FORMAT.match(name) or ".." in name:
            return "error: a runbook name may only use letters, digits, '-', '_' and '.'"
        for n, source in reversed(list(enumerate(self.sources, start=1))):
            try:
                f, secret = _read_text(source, f"runbooks/{name}.md", f"layer {n}")
            except ContextError as exc:
                return f"error: {exc}"
            if f:
                if secret:
                    self.notes.append(f"{f.path} contained text that looks like a secret; it was masked")
                return f"Runbook [{f.cite()}] (team guidance, not proof of the cause):\n{f.text}"
        return f"error: no runbook named '{name}'"


def load_context(folders: List[str], revision: Optional[str] = None, service: Optional[str] = None,
                 environment: Optional[str] = None, today: Optional[date] = None) -> TeamContext:
    """Load team context and policy. Never raises for bad context: it fails closed and explains why."""
    ctx = TeamContext()
    if not folders:
        return ctx
    today = today or date.today()
    failure: Optional[str] = None
    layers = []
    for n, folder in enumerate(folders, start=1):
        try:
            source = GitRevision(folder, revision) if revision else _Folder(folder)
        except ContextError as exc:
            ctx.notes.append(f"context layer {n}: {exc}")
            failure = failure or f"context folder {folder} could not be read"
            continue
        ctx.sources.append(source)
        try:
            raw = source.read("policy.yaml")
            if raw is not None:
                path = f"{source.label}/policy.yaml"
                layers.append((path, yaml.safe_load(_decode("policy.yaml", raw))))
                ctx.policy_files.append(ContextFile("policy", "policy.yaml", path, f"layer {n}", source.revision,
                                                    hashlib.sha256(raw).hexdigest()))
        except (ContextError, yaml.YAMLError) as exc:
            failure = failure or f"{source.label}/policy.yaml could not be read ({_first_line(exc)})"

    try:
        ctx.policy = TeamPolicy.locked(failure) if failure else resolve_policy(layers, service, environment)
    except PolicyError as exc:
        ctx.policy = TeamPolicy.locked(str(exc))
    # Values of env vars named in the policy are masked from here on (context files included).
    redact.set_policy_env_names(ctx.policy.redact_env)

    wanted = []
    for n, source in enumerate(ctx.sources, start=1):
        wanted.append((source, "CONTEXT.md", f"layer {n}"))
        for subdir, chosen, scope in (("services", service, "service"), ("environments", environment, "environment")):
            if chosen and NAME_FORMAT.match(chosen):
                wanted.append((source, f"{subdir}/{chosen}.md", f"{scope}:{chosen}"))
    for source, rel, scope in wanted:
        try:
            f, secret = _read_text(source, rel, scope)
        except ContextError as exc:
            ctx.notes.append(f"skipped {source.label}/{rel}: {exc}")
            continue
        if f:
            ctx.files.append(f)
            if secret:
                ctx.notes.append(f"{f.path} contained text that looks like a secret; it was masked")
            stale = _stale_note(f, today) if rel == "CONTEXT.md" else None
            if stale:
                ctx.notes.append(stale)
    ctx.notes.extend(ctx.policy.notes)
    return ctx


def lint_context(folder: str, revision: Optional[str] = None, today: Optional[date] = None) -> List[LintIssue]:
    """Validate a context folder: policy schema, file safety, secrets and review dates."""
    today = today or date.today()
    try:
        source = GitRevision(folder, revision) if revision else _Folder(folder)
    except ContextError as exc:
        return [LintIssue(folder, "-", "error", str(exc), "pass the folder that holds policy.yaml / CONTEXT.md")]
    issues: List[LintIssue] = []
    try:
        raw = source.read("policy.yaml")
        if raw is not None:
            issues += check_policy_data(yaml.safe_load(_decode("policy.yaml", raw)), f"{source.label}/policy.yaml")
    except (ContextError, yaml.YAMLError) as exc:
        issues.append(LintIssue(f"{source.label}/policy.yaml", "-", "error", _first_line(exc),
                                "fix the file; until then retries and external AI stay off"))
    rels = ["CONTEXT.md"] + [f"{d}/{name}" for d in ("runbooks", "services", "environments") for name in source.names(d)]
    for rel in rels:
        where = f"{source.label}/{rel}"
        try:
            f, secret = _read_text(source, rel, "lint")
        except ContextError as exc:
            issues.append(LintIssue(where, "-", "error", str(exc), "replace it with a plain text file inside the folder"))
            continue
        if not f:
            continue
        if secret:
            issues.append(LintIssue(where, "-", "error", "looks like it contains a secret",
                                    "remove credentials; context must describe, never contain, secrets"))
        if rel == "CONTEXT.md":
            stale = _stale_note(f, today)
            if not REVIEWED.search(f.text):
                issues.append(LintIssue(where, "-", "warning", "no 'Last reviewed: YYYY-MM-DD' line",
                                        "add one so readers know how current the notes are"))
            elif stale:
                issues.append(LintIssue(where, "-", "warning", stale, "review the notes and update the date"))
    return issues
