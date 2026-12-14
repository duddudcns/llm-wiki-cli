"""Claim review: after a write, find lines elsewhere that the new facts may
have made stale or duplicated, and verify how each one was handled.

Code does the selection and the verification; the agent only judges. The
judgement ("does this old line contradict the new one?") is the only part
that needs a model. Everything around it is cheap and exact in code: which
pages, which lines, and whether the fix actually landed. Asking the agent to
re-read whole pages or quote text back would spend tokens on work the
machine does better.

Two kinds of finding:

- ``conflict``: an active page linked to or from the written page, sharing
  at least ``min_shared_tags`` tags, has a line with a fact token (version,
  size, id) that shares words with a fact line this write added.
- ``duplicate``: an active page in the same project already holds at least
  ``dup_min_tokens`` of the distinctive tokens this write added. The same
  current-state facts now live in two places.

Findings are one JSON file each under ``.llmw/reviews/``, so file-sync tools
(Dropbox, OneDrive) never have to merge a shared list. A finding closes
itself only when a page that was read successfully no longer holds the
flagged fact. A read failure means "unknown", never "fixed".
"""

from __future__ import annotations

import datetime
import difflib
import hashlib
import json
import os
import re
import sqlite3
import tomllib
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePosixPath

from llmw.frontmatter import InvalidFrontmatterError, split_frontmatter
from llmw.korean import strip_josa
from llmw.parser import _mask_fences, extract_markdown_links, extract_wikilinks, mask_non_prose
from llmw.paths import ProjectPaths

# Digit-based boundaries, not `\b`: in Korean text a unit is written
# straight after the number ("50980바이트"), and `\b` sees Hangul as a word
# character, so the number would never be found. A number glued to Latin
# letters before it ("ZK3000") is a model name, not a value. A comma only
# blocks a match when it is a thousands separator (followed by a digit).
DEFAULT_TOKEN_PATTERNS = [
    r"(?<![\d.])\d+\.\d+\.\d+(?:\.\d+)?(?!\.?\d)",  # versions: 1.2.3, 4.5.6.7
    r"(?<![\d.A-Za-z])(?<!\d,)\d{4,}(?![\dA-Za-z]|,\d|\.\d)",  # sizes, counts, serials
    r"(?<![A-Za-z0-9])[A-Z]\d{4,}(?![A-Za-z0-9])",  # ids like Q12345
]
# Years and compact dates are everywhere and mean nothing on their own.
DEFAULT_TOKEN_EXCLUDE = r"^(?:19|20)\d{2}(?:\d{4})?$"
DEFAULT_SUPERSEDE_MARKERS = [
    "superseded", "replaced", "obsolete", "outdated", "대체", "철회", "정정", "변경됨",
]
DEFAULT_EXCLUDE_NAMES = ["conflicted copy", "충돌된 사본"]

ACTIONS = ("fixed", "superseded", "kept")
OPEN = "open"
PRESENT, ABSENT, UNKNOWN = "present", "absent", "unknown"

_ID_RE = re.compile(r"^[0-9a-f]{16}$")
_WINDOW = 70
_KEEP_NOTE_MIN = 10
_REVERSE_QUIET_DAYS = 7
_NEAR_CHARS = 200
_SIBLING_BONUS = 3

_WORD_RE = re.compile(r"[가-힣A-Za-z]{2,}")
_LIST_MARKER_RE = re.compile(r"^(?:[-*+]|\d+[.)])\s+")
_EMPHASIS_RE = re.compile(r"\*+|__|`")
_SPACE_RE = re.compile(r"\s+")


class ResolveError(ValueError):
    """A resolution was refused; the finding stays open."""


@dataclass
class ReviewConfig:
    enabled: bool = True
    min_shared_tags: int = 2
    min_shared_words: int = 2
    dup_min_tokens: int = 2
    dup_min_token_len: int = 5
    max_lines: int = 8
    conflict_requires_sibling: bool = True
    token_patterns: list[str] = field(default_factory=lambda: list(DEFAULT_TOKEN_PATTERNS))
    token_exclude: str = DEFAULT_TOKEN_EXCLUDE
    supersede_markers: list[str] = field(default_factory=lambda: list(DEFAULT_SUPERSEDE_MARKERS))
    exclude_names: list[str] = field(default_factory=lambda: list(DEFAULT_EXCLUDE_NAMES))


@dataclass
class Finding:
    id: str
    kind: str
    source: str
    target: str
    target_text: str
    target_lineno: int
    source_text: str
    created: str
    target_token: str = ""
    source_tokens: list[str] = field(default_factory=list)
    shared_tokens: list[str] = field(default_factory=list)
    created_at: str = ""
    status: str = OPEN
    session: str | None = None
    resolved: str | None = None
    note: str | None = None
    target_hash: str | None = None


@dataclass
class CheckResult:
    findings: list[Finding] = field(default_factory=list)
    error: str | None = None


# --- config -------------------------------------------------------------------

_INT_MIN = {
    "min_shared_tags": 1, "min_shared_words": 1, "dup_min_tokens": 1,
    "dup_min_token_len": 1, "max_lines": 1,
}


def load_review_config(paths: ProjectPaths) -> ReviewConfig:
    """Read ``[review]`` straight from config.toml. Kept apart from
    ``Config`` so adding it does not change what ``save_config`` writes.
    A bad value falls back to its default rather than disabling review."""
    config = ReviewConfig()
    try:
        data = tomllib.loads(paths.config_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return config
    section = data.get("review")
    if not isinstance(section, dict):
        return config
    for key, default in asdict(ReviewConfig()).items():
        value = section.get(key)
        if value is None or type(value) is not type(default):
            continue
        if isinstance(value, list) and not all(isinstance(v, str) for v in value):
            continue
        if isinstance(value, int) and not isinstance(value, bool) and value < _INT_MIN.get(key, 0):
            continue
        setattr(config, key, value)
    try:
        for pattern in config.token_patterns:
            re.compile(pattern)
    except re.error:
        config.token_patterns = list(DEFAULT_TOKEN_PATTERNS)
    try:
        re.compile(config.token_exclude)
    except re.error:
        config.token_exclude = DEFAULT_TOKEN_EXCLUDE
    return config


# --- text helpers -------------------------------------------------------------


def normalize(line: str) -> str:
    """One line as a comparison key: list markers, emphasis and spacing
    removed, so rewrapping or restyling a line is not mistaken for fixing it."""
    text = _LIST_MARKER_RE.sub("", line.strip())
    text = _EMPHASIS_RE.sub("", text)
    return _SPACE_RE.sub(" ", text).strip()


def _split_body(text: str) -> tuple[int, str]:
    """(file line number where the body starts, body)."""
    lines = text.split("\n")
    if lines and lines[0].strip() == "---":
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                return i + 1, "\n".join(lines[i + 1 :])
    return 0, text


def _body_lines(text: str) -> list[tuple[int, str]]:
    """(1-based file line number, text) for body lines outside fenced code.
    Fences follow the indexer's own rules (``~~~~`` may contain ```)."""
    offset, body = _split_body(text)
    out: list[tuple[int, str]] = []
    for i, line in enumerate(_mask_fences(body).split("\n")):
        if line.strip():
            out.append((offset + i + 1, line))
    return out


def _prose_lines(text: str) -> list[str]:
    """All file lines with code (fenced and inline) and comments blanked,
    same count as the file: for evidence checks, where a marker or link
    inside code must not count."""
    offset, body = _split_body(text)
    return [""] * offset + mask_non_prose(body).split("\n")


def _flat(text: str) -> str:
    return " ".join(normalize(line) for _, line in _body_lines(text))


class _Tokens:
    def __init__(self, config: ReviewConfig) -> None:
        self._patterns = [re.compile(p) for p in config.token_patterns]
        self._exclude = re.compile(config.token_exclude)

    def __call__(self, line: str) -> list[str]:
        seen: list[str] = []
        for pattern in self._patterns:
            for match in pattern.finditer(line):
                token = match.group(0)
                if token and not self._exclude.match(token) and token not in seen:
                    seen.append(token)
        return seen


def _words(line: str) -> set[str]:
    out: set[str] = set()
    for word in _WORD_RE.findall(line.lower()):
        out.add(strip_josa(word) or word)
    return out


def _shape(token: str) -> str:
    return re.sub(r"\d", "9", token)


def _siblings(a: str, b: str) -> bool:
    """Same kind of value, different value: a size next to a nearby size,
    a version next to a version of the same line, an id next to an id of
    the same series. That shape is what a stale claim looks like beside its
    replacement; an identical token is agreement, not conflict."""
    if a == b or _shape(a) != _shape(b):
        return False
    if a.isdigit():
        small, big = sorted((int(a), int(b)))
        return small > 0 and big <= 2 * small
    if "." in a:
        return a.split(".")[0] == b.split(".")[0]
    return a[0] == b[0]


def _is_sibling(token: str, added: set[str]) -> bool:
    return any(_siblings(token, a) for a in added)


def _window(norm_line: str, token: str) -> str:
    at = norm_line.find(token)
    if at < 0:
        return norm_line[: _WINDOW * 2]
    return norm_line[max(0, at - _WINDOW) : at + len(token) + _WINDOW].strip()


def _added_lines(before: str, after: str) -> list[str]:
    old = [line for _, line in _body_lines(before)] if before else []
    new = [line for _, line in _body_lines(after)]
    return [
        line[1:]
        for line in difflib.unified_diff(old, new, lineterm="", n=0)
        if line.startswith("+") and not line.startswith("+++")
    ]


def _hash(text: str, size: int = 12) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:size]


def _scope(rel: str) -> str:
    """Directory prefix that counts as "the same project" for duplicates."""
    parts = rel.split("/")
    if len(parts) >= 4 and parts[1] == "projects":
        return "/".join(parts[:3]) + "/"
    if len(parts) >= 3 and parts[1] == "_shared":
        return "wiki/_shared/"
    return "/".join(parts[:-1]) + "/"


def _now() -> str:
    return datetime.datetime.now().isoformat(timespec="seconds")


def _today() -> str:
    return datetime.date.today().isoformat()


# --- page access ---------------------------------------------------------------


def _safe_rel(rel: object) -> bool:
    if not isinstance(rel, str) or not rel.startswith("wiki/") or not rel.endswith(".md"):
        return False
    pure = PurePosixPath(rel)
    return not pure.is_absolute() and ".." not in pure.parts and "\\" not in rel


class _Page:
    """A page read for review: ``state`` is PRESENT (active, readable),
    ABSENT (gone from disk and index, or no longer active) or UNKNOWN
    (could not be read right now — a sync in progress, a lock, broken
    frontmatter). Only ABSENT may close a finding."""

    def __init__(self, paths: ProjectPaths, rel: str) -> None:
        self.text = ""
        self.state = UNKNOWN
        if not _safe_rel(rel):
            return
        path = paths.root / rel
        try:
            self.text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            self.state = UNKNOWN if _indexed(paths, rel) else ABSENT
            return
        except (OSError, UnicodeDecodeError):
            return
        try:
            meta, _ = split_frontmatter(self.text)
        except InvalidFrontmatterError:
            return
        self.state = PRESENT if str(meta.get("status") or "active") == "active" else ABSENT


def _indexed(paths: ProjectPaths, rel: str) -> bool:
    conn = _open_index(paths)
    if conn is None:
        return True  # cannot tell: treat as still there
    try:
        return conn.execute("SELECT 1 FROM pages WHERE path = ?", (rel,)).fetchone() is not None
    except sqlite3.Error:
        return True
    finally:
        conn.close()


def _open_index(paths: ProjectPaths) -> sqlite3.Connection | None:
    from llmw.queries import open_ro

    try:
        return open_ro(paths)
    except Exception:  # noqa: BLE001 - an unreadable index means "no review"
        return None


def _excluded(rel: str, config: ReviewConfig) -> bool:
    name = rel.rsplit("/", 1)[-1]
    if rel.startswith("wiki/archived/") or name == "index.md" or re.match(r"log.*\.md$", name):
        return True
    return any(marker in rel for marker in config.exclude_names)


# --- store --------------------------------------------------------------------


def _reviews_dir(paths: ProjectPaths) -> Path:
    return paths.llmw_dir / "reviews"


def _save(paths: ProjectPaths, finding: Finding) -> None:
    folder = _reviews_dir(paths)
    folder.mkdir(parents=True, exist_ok=True)
    tmp = folder / f"{finding.id}.{uuid.uuid4().hex}.tmp"
    try:
        tmp.write_text(json.dumps(asdict(finding), ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, folder / f"{finding.id}.json")
    finally:
        tmp.unlink(missing_ok=True)


def _load_one(file: Path) -> Finding | None:
    """A record is trusted only if its name, id and paths have the shape this
    module writes: the folder is shared through file sync and may hold
    conflict copies or damaged files."""
    if not _ID_RE.match(file.stem):
        return None
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("id") != file.stem:
        return None
    if not (_safe_rel(data.get("source")) and _safe_rel(data.get("target"))):
        return None
    known = set(Finding.__dataclass_fields__)
    try:
        return Finding(**{k: v for k, v in data.items() if k in known})
    except TypeError:
        return None


def _load_all(paths: ProjectPaths) -> list[Finding]:
    folder = _reviews_dir(paths)
    if not folder.is_dir():
        return []
    return [f for f in (_load_one(file) for file in sorted(folder.glob("*.json"))) if f]


_SETTLED_KEEP_DAYS = 30


def _prune_settled(paths: ProjectPaths, findings: list[Finding]) -> list[Finding]:
    """Drop ``fixed`` records settled more than 30 days ago, like backup
    pruning: every Stop and write reads the whole folder. Only ``fixed`` goes,
    because its fact is gone; a kept or superseded line is still on the page
    and its record is what stops the same id from being raised again."""
    cutoff = (datetime.date.today() - datetime.timedelta(days=_SETTLED_KEEP_DAYS)).isoformat()
    kept: list[Finding] = []
    for f in findings:
        path = _reviews_dir(paths) / f"{f.id}.json"
        if f.status == "fixed" and f.resolved and f.resolved < cutoff:
            # Re-read: another synced session may have reopened this id.
            current = _load_one(path)
            if current is not None and current.status == "fixed" and current.resolved == f.resolved:
                try:
                    path.unlink(missing_ok=True)
                    continue
                except OSError:
                    pass
        kept.append(f)
    return kept


def _reverse_is_quiet(existing: list[Finding], source: str, target: str) -> bool:
    """No finding from X back to Y while Y→X is open or was settled in the
    last week. Fixing page A after writing B adds B's facts to A; without
    this, the fix would raise a finding back against B and start a round.
    Same-direction findings are not suppressed: a new fact gets a new id."""
    cutoff = (datetime.date.today() - datetime.timedelta(days=_REVERSE_QUIET_DAYS)).isoformat()
    for f in existing:
        if f.source == target and f.target == source:
            if f.status == OPEN or (f.resolved or "") > cutoff:
                return True
    return False


# --- detection ----------------------------------------------------------------


def _neighbours(conn: sqlite3.Connection, rel: str, min_tags: int) -> list[str]:
    row = conn.execute("SELECT id FROM pages WHERE path = ?", (rel,)).fetchone()
    if row is None:
        return []
    pid = row[0]
    linked = {
        r[0]
        for r in conn.execute(
            "SELECT target_page_id FROM links WHERE source_page_id = ? AND target_page_id IS NOT NULL "
            "UNION SELECT source_page_id FROM links WHERE target_page_id = ?",
            (pid, pid),
        )
    }
    linked.discard(pid)
    if not linked:
        return []
    marks = ",".join("?" * len(linked))
    rows = conn.execute(
        f"SELECT p.path FROM tags t JOIN pages p ON p.id = t.page_id "
        f"WHERE t.page_id IN ({marks}) AND t.tag IN (SELECT tag FROM tags WHERE page_id = ?) "
        f"GROUP BY t.page_id HAVING COUNT(*) >= ? ORDER BY p.path",
        (*linked, pid, min_tags),
    )
    return [r[0] for r in rows]


def _conflicts(paths, conn, config, tokens, rel, added) -> list[Finding]:
    fact_lines = [(line, _words(line), tokens(line)) for line in added]
    fact_lines = [fl for fl in fact_lines if fl[2]]
    if not fact_lines:
        return []
    added_tokens = {t for _, _, toks in fact_lines for t in toks}
    scored: list[tuple[int, Finding]] = []
    for target in _neighbours(conn, rel, config.min_shared_tags):
        if _excluded(target, config):
            continue
        page = _Page(paths, target)
        if page.state != PRESENT:
            continue
        for lineno, line in _body_lines(page.text):
            found = tokens(line)
            if not found:
                continue
            words = _words(line)
            best = max(fact_lines, key=lambda fl: len(words & fl[1]))
            if len(words & best[1]) < config.min_shared_words:
                continue
            # Measured on a real vault: lines holding a same-kind, different
            # value were the relevant ones; lines matched on words alone were
            # nearly all noise. So by default only those are raised.
            siblings = [t for t in found if _is_sibling(t, added_tokens)]
            if config.conflict_requires_sibling and not siblings:
                continue
            norm = normalize(line)
            if not siblings:  # only when the sibling filter is turned off
                token = max(found, key=lambda t: len(_words(_window(norm, t)) & best[1]))
                siblings_and_sources = [(token, best)]
            else:
                # A long paragraph can hold several same-kind values; each is
                # its own question, paired with the added line that holds its
                # sibling, so the window lands on that claim.
                siblings_and_sources = []
                for t in siblings:
                    lines_with_sibling = [
                        fl for fl in fact_lines if any(_siblings(t, a) for a in fl[2])
                    ]
                    source = max(
                        lines_with_sibling,
                        key=lambda fl: len(_words(_window(norm, t)) & fl[1]),
                    )
                    siblings_and_sources.append((t, source))
            for token, source in siblings_and_sources:
                score = len(_words(_window(norm, token)) & source[1]) + _SIBLING_BONUS * bool(siblings)
                sibling = next((a for a in source[2] if _siblings(token, a)), source[2][0])
                scored.append((score, _new_finding(
                    "conflict", rel, target, _window(norm, token), lineno,
                    _window(normalize(source[0]), sibling),
                    target_token=token, source_tokens=sorted(source[2]),
                )))
    scored.sort(key=lambda sf: -sf[0])
    return [finding for _, finding in scored]


def _duplicates(paths, conn, config, tokens, rel, added) -> list[Finding]:
    distinctive: dict[str, str] = {}
    for line in added:
        for token in tokens(line):
            if len(token) >= config.dup_min_token_len and token not in distinctive:
                distinctive[token] = line
    if len(distinctive) < config.dup_min_tokens:
        return []
    scope = _scope(rel)
    # The index narrows the candidates with a substring test; the page is
    # then re-tokenized so "X509800" never counts as "50980".
    hits: dict[str, int] = {}
    for token in distinctive:
        for row in conn.execute(
            "SELECT path FROM pages WHERE substr(path, 1, ?) = ? AND path != ? "
            "AND (status IS NULL OR status = 'active') AND instr(body, ?) > 0",
            (len(scope), scope, rel, token),
        ):
            hits[row[0]] = hits.get(row[0], 0) + 1
    out: list[Finding] = []
    for target in sorted(p for p, n in hits.items() if n >= config.dup_min_tokens):
        if _excluded(target, config):
            continue
        page = _Page(paths, target)
        if page.state != PRESENT:
            continue
        lines = _body_lines(page.text)
        page_tokens = {t for _, line in lines for t in tokens(line)}
        shared = sorted(t for t in distinctive if t in page_tokens)
        if len(shared) < config.dup_min_tokens:
            continue
        best_no, best_line = max(
            lines, key=lambda nl: sum(1 for t in shared if t in tokens(nl[1]))
        )
        token = next((t for t in shared if t in tokens(best_line)), shared[0])
        out.append(_new_finding(
            "duplicate", rel, target, _window(normalize(best_line), token), best_no,
            _window(normalize(distinctive[token]), token),
            target_token=token, source_tokens=sorted(distinctive), shared_tokens=shared,
        ))
    return out


def _new_finding(
    kind, source, target, target_text, lineno, source_text, *,
    target_token, source_tokens, shared_tokens=(),
) -> Finding:
    # The new facts are part of the identity: a later write with a different
    # value is a different question and gets its own finding.
    facts = ",".join(shared_tokens or source_tokens)
    # The flagged token too: one paragraph can hold two siblings with the same
    # window, and each must stay its own question.
    where = f"{target_text}|{target_token}" if kind == "conflict" else ""
    key = f"{kind}|{source}|{target}|{where}|{facts}"
    return Finding(
        id=_hash(key, 16), kind=kind, source=source, target=target,
        target_text=target_text, target_lineno=lineno, source_text=source_text,
        created=_today(), created_at=_now(), target_token=target_token,
        source_tokens=list(source_tokens), shared_tokens=list(shared_tokens),
        session=os.environ.get("CLAUDE_CODE_SESSION_ID") or None,
    )


def _same_question_open(existing: list[Finding], finding: Finding) -> bool:
    for f in existing:
        if f.status != OPEN or (f.kind, f.source, f.target) != (finding.kind, finding.source, finding.target):
            continue
        if finding.kind == "duplicate" or (
            f.target_text == finding.target_text and f.target_token == finding.target_token
        ):
            return True
    return False


def check_write(paths: ProjectPaths, rel: str, before: str, after: str) -> CheckResult:
    """Detect and store findings for one write. Advisory to the write: it
    never raises, and reports why when it could not run."""
    result = CheckResult()
    config = load_review_config(paths)
    if not config.enabled:
        return result
    added = _added_lines(before, after)
    if not added:
        return result
    conn = _open_index(paths)
    if conn is None:
        return result
    tokens = _Tokens(config)
    try:
        candidates = _conflicts(paths, conn, config, tokens, rel, added)
        candidates += _duplicates(paths, conn, config, tokens, rel, added)
    except (sqlite3.Error, re.error, TypeError, ValueError) as exc:
        result.error = type(exc).__name__
        return result
    finally:
        conn.close()

    existing = _prune_settled(paths, _load_all(paths))
    known_ids = {f.id for f in existing}
    for finding in candidates:
        if finding.id in known_ids:
            continue
        if _same_question_open(existing, finding):
            continue
        if _reverse_is_quiet(existing, finding.source, finding.target):
            continue
        known_ids.add(finding.id)
        existing.append(finding)
        _save(paths, finding)
        result.findings.append(finding)
    return result


# --- presence and resolution -------------------------------------------------


def presence(paths: ProjectPaths, finding: Finding, config: ReviewConfig | None = None) -> str:
    """Whether the flagged fact is still where it was flagged."""
    config = config or load_review_config(paths)
    tokens = _Tokens(config)
    target = _Page(paths, finding.target)
    if target.state != PRESENT:
        return target.state
    if finding.kind == "duplicate":
        source = _Page(paths, finding.source)
        if source.state != PRESENT:
            return source.state
        tset = {t for _, line in _body_lines(target.text) for t in tokens(line)}
        sset = {t for _, line in _body_lines(source.text) for t in tokens(line)}
        still = [t for t in finding.shared_tokens if t in tset and t in sset]
        return PRESENT if len(still) >= config.dup_min_tokens else ABSENT
    flat = _flat(target.text)
    if finding.target_text in flat:
        return PRESENT
    # Restyled, rewrapped or re-punctuated but the same fact: the old token
    # is still in the text with most of the flagged words around it.
    # Matched on the raw digits, not the tokenizer: "48210 bytes" rewritten as
    # "48210bytes" drops out of the token list but still states the old value.
    token = finding.target_token
    if not token:
        return ABSENT
    want = _words(finding.target_text)
    need = max(2, len(want) // 2)
    for m in re.finditer(rf"(?<![\d.]){re.escape(token)}(?![\d]|\.\d)", flat):
        around = flat[max(0, m.start() - _WINDOW) : m.end() + _WINDOW]
        if len(_words(around) & want) >= need:
            return PRESENT
    return ABSENT


def _close(paths: ProjectPaths, finding: Finding, status: str, note: str | None = None) -> Finding:
    current = _load_one(_reviews_dir(paths) / f"{finding.id}.json")
    if current is not None and current.status != OPEN:
        return current  # someone else settled it first
    finding.status = status
    finding.resolved = _today()
    if note is not None:
        finding.note = note
    _save(paths, finding)
    return finding


def _matches_session(finding: Finding, session: str | None, since: str | None) -> bool:
    if session is None:
        return True
    if finding.session == session:
        return True
    # MCP writes (Codex, or an MCP host without the env var) carry no session
    # id; the hook records when this session first wrote through MCP.
    return finding.session is None and bool(since) and finding.created_at >= since


def open_findings(
    paths: ProjectPaths, session: str | None = None, since: str | None = None,
    autoclose: bool = True,
) -> list[Finding]:
    """Open findings, oldest first. One whose fact is gone from a page that
    was read successfully is closed as ``fixed`` on the way."""
    config = load_review_config(paths)
    out: list[Finding] = []
    for finding in _load_all(paths):
        if finding.status != OPEN:
            continue
        if not _matches_session(finding, session, since):
            continue
        if autoclose and presence(paths, finding, config) == ABSENT:
            _close(paths, finding, "fixed", note="line no longer present (auto)")
            continue
        out.append(finding)
    out.sort(key=lambda f: (f.created_at or f.created, f.id))
    return out


def autoclose_for(paths: ProjectPaths, rel: str) -> None:
    """After a write to ``rel``, close the findings it settled."""
    config = load_review_config(paths)
    for finding in _load_all(paths):
        if finding.status == OPEN and rel in (finding.target, finding.source):
            if presence(paths, finding, config) == ABSENT:
                _close(paths, finding, "fixed", note="line no longer present (auto)")


def _find(paths: ProjectPaths, finding_id: str) -> Finding:
    matches = [f for f in _load_all(paths) if f.id.startswith(finding_id)] if len(finding_id) >= 6 else []
    if len(matches) != 1:
        raise ResolveError(
            f"no finding {finding_id}" if not matches else f"{finding_id} is ambiguous; give more characters"
        )
    return matches[0]


def _link_targets(lines: list[str]) -> set[str]:
    """Link targets on prose lines, as page stems."""
    out: set[str] = set()
    text = "\n".join(lines)
    refs = list(extract_wikilinks(text))
    refs += extract_markdown_links(text)[0]
    for ref in refs:
        raw = (ref.target_raw or "").replace("\\", "/").split("#")[0].strip()
        if raw:
            out.add(PurePosixPath(raw).name.removesuffix(".md"))
    return out


def _near(prose: list[str], finding: Finding, tokens: _Tokens) -> list[str]:
    """Text right around the flagged fact: on its own line, ``_NEAR_CHARS``
    either side of the token (lines are often whole paragraphs, so "nearby
    lines" would take in unrelated links), plus the next prose line for a
    note written underneath."""
    hits = [
        i for i, line in enumerate(prose)
        if finding.target_token and finding.target_token in tokens(line)
    ]
    if not hits:
        return []
    at = min(hits, key=lambda i: abs(i + 1 - finding.target_lineno))
    line = prose[at]
    pos = line.find(finding.target_token)
    region = [line[max(0, pos - _NEAR_CHARS) : pos + len(finding.target_token) + _NEAR_CHARS]]
    following = next((p for p in prose[at + 1 :] if p.strip()), "")
    return region + [following[:_NEAR_CHARS]]


def _meaningful(note: str | None) -> bool:
    if not note or len(note.strip()) < _KEEP_NOTE_MIN:
        return False
    return len(set(_WORD_RE.findall(note.lower())) | set(re.findall(r"\d+", note))) >= 2


def resolve(
    paths: ProjectPaths, finding_id: str, action: str, note: str | None = None
) -> Finding:
    if action not in ACTIONS:
        raise ResolveError(f"action must be one of {', '.join(ACTIONS)}")
    finding = _find(paths, finding_id)
    if finding.status != OPEN:
        raise ResolveError(f"{finding.id} is already {finding.status}")
    config = load_review_config(paths)
    state = presence(paths, finding, config)
    if state == UNKNOWN:
        raise ResolveError(f"cannot read {finding.target} or {finding.source} right now; retry")

    if action == "fixed":
        if state == PRESENT:
            raise ResolveError(
                f"{finding.target}:{finding.target_lineno} still says: {finding.target_text}"
            )
        return _close(paths, finding, "fixed", note)

    if action == "superseded":
        if finding.kind != "conflict":
            raise ResolveError("superseded applies to conflict findings; for a duplicate, fix or keep")
        page = _Page(paths, finding.target)
        near = _near(_prose_lines(page.text), finding, _Tokens(config))
        source_stem = PurePosixPath(finding.source).name.removesuffix(".md")
        has_link = source_stem in _link_targets(near)
        has_marker = any(
            m.lower() in line.lower() for line in near for m in config.supersede_markers
        )
        if not (has_link and has_marker):
            raise ResolveError(
                f"next to the flagged fact at {finding.target}:{finding.target_lineno} add a "
                f"link to {source_stem} and a marker ({', '.join(config.supersede_markers)}), "
                "outside code"
            )
        return _close(paths, finding, "superseded", note)

    if not _meaningful(note):
        raise ResolveError(
            f"kept needs --note giving the reason in words (at least {_KEEP_NOTE_MIN} characters)"
        )
    finding.target_hash = _hash(_Page(paths, finding.target).text)
    return _close(paths, finding, "kept", note.strip())


# --- output -------------------------------------------------------------------


def format_findings(findings: list[Finding], max_lines: int = 8) -> list[str]:
    """Compact lines for the agent: short id, kind, where, the flagged text."""
    if not findings:
        return []
    shown = findings[:max_lines]
    out = [
        f"claim review: {len(findings)} line(s) may be stale or duplicated by this write. "
        "For each: fix the line (closes itself), or "
        "`llmw review resolve <id>... --action superseded|kept [--note ...]`."
    ]
    for f in shown:
        out.append(f"[{f.id[:8]}] {f.kind} {f.target}:{f.target_lineno} | {f.target_text}")
    if len(findings) > len(shown):
        out.append(f"(+{len(findings) - len(shown)} more: `llmw review`)")
    return out
