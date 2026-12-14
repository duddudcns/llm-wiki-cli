"""Logic behind `llmw hook pretooluse` / `llmw hook session-start` /
`llmw hook userpromptsubmit` / `llmw hook stop` — the Claude Code plugin's
PreToolUse, SessionStart, UserPromptSubmit, and Stop hooks (see
`plugin/hooks/hooks.json`).

Claude Code's native Edit/Write/NotebookEdit tools know nothing about
`llmw`: they can silently overwrite `raw/` (meant to be immutable) or
mutate `wiki/*.md` without the `--reason` audit log, frontmatter
validation, or automatic backup that `llmw write`/`edit`/`patch` provide.
`evaluate_pretooluse` redirects those calls back to the sanctioned
commands instead — and, since a shell redirect or `Set-Content` would
otherwise walk right around a guard that only watches the native tools,
blocks a Bash/PowerShell command that looks like it *writes* into
`wiki/*.md` or `raw/**`. Reading those paths from the shell is never
gated: only writes can break frontmatter, the reason log, or the index.
`evaluate_sessionstart` and `evaluate_userpromptsubmit` just remind the
agent the wiki exists and is worth checking.

`evaluate_pretooluse` also carries two session-scoped soft gates, tracked
via `llmw.hook_state`:

- **Search-before-work**: the first real source-file edit (outside
  `wiki/`/`raw/`/`.llmw/`) in a session that hasn't run `llmw search` yet
  gets a one-time "deny" permission response instead of silently
  proceeding. "deny" rather than "ask" deliberately: the reason text goes
  to the agent, which can search and re-issue the edit on its own, where
  an "ask" stops to interrupt the *user* for a decision only the agent can
  act on. The flag below is set before the deny is returned, so the retry
  always passes — this is a nudge that forces a moment of judgment, not a
  hard block.
- **Update-after-work**: every real source-file edit marks the session
  "dirty", and `evaluate_stop` (the Stop hook) uses that to remind the
  agent once to update the wiki before ending a turn that changed source
  but never touched it. A successful `llmw write`/`edit`/`patch`/`archive`
  clears the flag from inside the command itself, keyed off
  `CLAUDE_CODE_SESSION_ID` (see `hook_state.clear_dirty_for_env_session`),
  as does a direct call to this plugin's own `mcp__llm-wiki__llmw_write`/
  `llmw_edit`/`llmw_patch`/`llmw_archive` MCP tools (a Claude Code session
  can have that server registered too, not just Codex — see
  `codex_hook.py`).

Neither flag is ever inferred from a shell command string. Pattern-matching
one told us a mutation was *about to* run, which was wrong for `llmw edit
--help`, for a command that then failed, and for the words appearing in an
unquoted argument — and it depended on this module recognizing whichever
tool name the harness used. The commands mark themselves instead.

`evaluate_pretooluse`'s wiki/raw guard fails open: anything that isn't a
mutation of `wiki/*.md` or `raw/**` inside a real llmw project (including
"no `.llmw` project found at all") returns `None` from that part of the
logic. The two soft gates above fail open the same way outside a real
llmw project, and can each be turned off independently via
`.llmw/config.toml`.
"""

from __future__ import annotations

import re
from pathlib import Path

from llmw.hook_state import read_session_state, write_session_state
from llmw.paths import ProjectNotFoundError, ProjectPaths, find_project_root

# `llmw.indexer` drags in the parser -> frontmatter -> yaml chain and
# `llmw.status` walks it further; together ~50ms of import that the common
# PreToolUse answer (a shell command naming no wiki/raw path) never needs.
# hooks.json spawns this process per matched tool call, so both are
# imported at the point of use instead.


def _load_project_config(paths: ProjectPaths):
    """Project config, or the defaults if it cannot be read.

    A hook must never break a tool call, so `hook_entry.run_event`
    swallows every exception — which meant one typo in `config.toml`
    raised here and silently switched the raw/ immutability guard and the
    wiki write guard *off*, with no message anywhere. Failing open on a
    parse error is right for a hook; giving up the protection is not.
    Defaults keep the guards running, and `llmw health` still reports the
    broken file loudly to whoever asks.
    """
    from llmw.config import Config, ConfigError
    from llmw.indexer import load_project_config

    try:
        return load_project_config(paths)
    except (ConfigError, OSError):
        return Config()


def _build_status(paths: ProjectPaths):
    from llmw.status import build_status

    return build_status(paths)

_GUARDED_TOOLS = {"Edit", "Write", "NotebookEdit"}
# Both shell tools available in a Claude Code session (Bash, and the
# PowerShell tool offered on Windows) get the same command-string
# treatment below — neither is gated, both are only watched for
# `llmw search`/`llmw write|edit|patch|archive`.
_SHELL_TOOLS = {"Bash", "PowerShell"}

# This plugin's own MCP server (see `mcp_server.py`) exposes these tools.
# Nothing in the Claude Code plugin manifest registers that server today,
# but a project can wire it up itself (or a future release of this plugin
# could) — if so, calls to it must clear the same session-state flags a
# shelled-out `llmw write`/`edit`/... does, or `evaluate_stop` nags about
# an "un-updated" wiki that was in fact just updated through the MCP tool
# instead of a shell command. `codex_hook.py` imports these two names
# rather than redefining its own copy, so the two integrations can't drift.
WIKI_MCP_SEARCH_TOOL = "mcp__llm-wiki__llmw_search"
WIKI_MCP_MUTATE_TOOLS = {
    "mcp__llm-wiki__llmw_write",
    "mcp__llm-wiki__llmw_edit",
    "mcp__llm-wiki__llmw_patch",
    "mcp__llm-wiki__llmw_archive",
}

# Heuristic, not a real shell parser: matches `llmw <subcommand>` and the
# `llmw.exe <subcommand>` (Windows, e.g. a venv's Scripts/llmw.exe with no
# global `llmw` on PATH) / `python -m llmw[.cli] <subcommand>` /
# `--root <path>` variants seen in the docs (an env-var prefix like
# `LLMW_ROOT=... llmw search` or a wrapper like `uv run llmw search`
# already matches — the lookbehind only checks the character immediately
# before this pattern, not the whole prefix).
_LLMW_INVOCATION = r"(?:llmw(?:\.exe)?|python3?\s+-m\s+llmw(?:\.cli)?)"
_ROOT_FLAG = r"(?:\s+--root(?:=\S+|\s+\S+))?"
_LLMW_MUTATE_RE = re.compile(
    rf"(?<![\w-]){_LLMW_INVOCATION}{_ROOT_FLAG}\s+(write|edit|patch|archive)(?![\w-])"
)

# Prose that merely *mentions* `llmw write` — a commit message, a
# `--reason` string, a heredoc body — must not exempt a command from the
# shell-write guard, so heredoc / here-string bodies and quoted strings
# are stripped before matching.
# ponytail: string scrub, not a shell parser — `bash -c 'llmw write ...'`
# is missed (fails toward one spurious deny the agent can re-issue as
# `llmw write`, never toward an unguarded write); tokenize properly only
# if that turns out to bite.
_HEREDOC_RE = re.compile(r"<<-?\s*(['\"]?)(\w+)\1.*?^\s*\2\s*$", re.DOTALL | re.MULTILINE)
_PS_HERESTRING_RE = re.compile(r"@(['\"]).*?^\1@", re.DOTALL | re.MULTILINE)
_QUOTED_RE = re.compile(r"'[^']*'|\"[^\"]*\"", re.DOTALL)


def _strip_shell_literals(command: str) -> str:
    """Blank out heredoc bodies and quoted strings so only real command
    text is matched against the `llmw` patterns above. Heredocs first —
    quote-stripping would otherwise eat the `'EOF'` delimiter."""
    for pattern in (_HEREDOC_RE, _PS_HERESTRING_RE):
        command = pattern.sub(" ", command)
    # A quoted string collapses to a single placeholder token rather than
    # whitespace: it was one argument, and `llmw --root "<path>" search`
    # still has to read as an argument-shaped thing to match.
    return _QUOTED_RE.sub("_", command)


# The wiki/raw guard below only reaches native Edit/Write calls; a shell
# command can rewrite `wiki/*.md` with a redirect or `Set-Content` and
# bypass llmw's reason log/validation/backup entirely. These two patterns
# are the "did this command mutate a file, and which paths did it name"
# heuristic that closes the common accidental case.
# ponytail: substring/verb heuristic — `python -c ...`, a variable-held
# path, or an unusual writer slips through. A real bypass can't be stopped
# by command parsing at all; this only has to catch the honest slip.
# `sed` is the one verb here that does *not* write by default: `sed -n
# '1,5p' wiki/x.md` is a read, and `sed ... > wiki/x.md` is already caught
# by the `>`. Only the in-place form counts, so reading a wiki page with
# sed stops tripping a guard about writes.
# ponytail: `-i` is only recognized as sed's *first* option (`sed -i`,
# `sed -i.bak`, `sed --in-place`); `sed -e ... -i f` slips through — widen
# only if that ever shows up for real.
_SHELL_MUTATION_RE = re.compile(
    r"(?<![\w-])(?:>>?|tee|rm|mv|cp|ln|touch|truncate|dd"
    r"|Set-Content|Add-Content|Clear-Content|Out-File"
    r"|New-Item|Remove-Item|Move-Item|Copy-Item)(?![\w-])"
    r"|(?<![\w-])sed\s+\S*-i",
    re.IGNORECASE,
)
_PATH_TOKEN_RE = re.compile(r"[^\s'\"|;&()<>]+")
# Tokens holding a glob or an unexpanded variable resolve to garbage paths.
_UNRESOLVABLE_CHARS = set("*?[]$%~")


def permission_output(decision: str, reason: str) -> dict:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": decision,
            "permissionDecisionReason": reason,
        }
    }


def _target_path(tool_input: dict) -> str | None:
    # Hosts are not obliged to send the shape this expects, and a future
    # one need only differ slightly. Nothing here may raise: the outer
    # entry catches everything, which is precisely how a guard can go
    # quiet without anyone noticing.
    if not isinstance(tool_input, dict):
        return None
    target = tool_input.get("file_path") or tool_input.get("notebook_path")
    return target if isinstance(target, str) else None


def _wiki_edit_message(rel_path: str) -> str:
    return (
        f'Use `llmw edit "{rel_path}" --reason "<why>" --old "<old>" '
        '--new "<new>"`; use `llmw write`, `llmw patch`, or `llmw archive` '
        "when appropriate. Direct `wiki/*.md` edits are blocked."
    )


def _raw_deny_message(rel_path: str) -> str:
    return f'raw/ is immutable: do not modify "{rel_path}".'


def _raw_ask_message(rel_path: str) -> str:
    return f'Creating raw/ source "{rel_path}" requires user confirmation.'


_SEARCH_GATE_MESSAGE = (
    'Search first: `llmw search "<topic>"`, or explicitly judge this task '
    "wiki-irrelevant — then retry this edit. Fires once per session: the "
    "retry goes through either way."
)


def evaluate_pretooluse(payload: dict) -> dict | None:
    tool_name = payload.get("tool_name")

    if tool_name in _SHELL_TOOLS:
        return _evaluate_shell_pretooluse(payload)

    if tool_name == WIKI_MCP_SEARCH_TOOL or tool_name in WIKI_MCP_MUTATE_TOOLS:
        return _evaluate_wiki_mcp_pretooluse(payload, tool_name)

    if tool_name not in _GUARDED_TOOLS:
        return None

    raw_path = _target_path(payload.get("tool_input") or {})
    if not raw_path:
        return None

    try:
        fs_path = Path(raw_path.replace("\\", "/")).resolve()
    except (OSError, ValueError):
        return None

    try:
        root = find_project_root(fs_path.parent)
    except ProjectNotFoundError:
        return None

    paths = ProjectPaths.for_project_root(root)
    config = _load_project_config(paths)
    guard = config.hooks_wiki_guard

    is_raw = paths.is_inside_raw(fs_path)
    is_wiki_md = paths.is_inside_wiki(fs_path) and fs_path.suffix.lower() == ".md"

    if guard != "off":
        if is_raw:
            rel = paths.rel(fs_path)
            if tool_name == "Write" and not fs_path.exists():
                return permission_output("ask", _raw_ask_message(rel))
            return permission_output("deny", _raw_deny_message(rel))

        if is_wiki_md:
            rel = paths.rel(fs_path)
            decision = "ask" if guard == "ask" else "deny"
            return permission_output(decision, _wiki_edit_message(rel))

    if is_raw or paths.is_inside_wiki(fs_path) or paths.is_inside_llmw(fs_path):
        return None

    return _track_source_edit(payload, paths, config)


def _touched_rel(paths: ProjectPaths, payload: dict) -> list[str]:
    """The edited file as a project-root-relative POSIX path, to match the
    shape pages declare in `code:`. Empty when the path is outside the
    project or unreadable — the nudge simply names no pages then.

    Covers the native Edit/Write tools only. A source file rewritten
    through the shell (`sed -i`, a `>` redirect, a script) arrives as
    `tool_input.command` and is handled by `_evaluate_shell_pretooluse`,
    which deliberately keeps its hands off session state — so a
    shell-driven session still gets the plain reminder, not a named page.
    """
    # `_target_path`, not `file_path` directly: NotebookEdit is already
    # one of the guarded tools and carries `notebook_path` instead.
    raw = _target_path(payload.get("tool_input") or {})
    if not raw:
        return []
    try:
        rel = Path(str(raw)).resolve().relative_to(Path(paths.project_root).resolve())
    except (ValueError, OSError):
        return []
    return [rel.as_posix()]


def _track_source_edit(payload: dict, paths: ProjectPaths, config) -> dict | None:
    """A real source-file edit outside wiki/raw/.llmw: mark the session
    dirty (for the Stop-hook update reminder) and, on the first such edit
    of a session that hasn't searched yet, block once with a message
    telling the agent to search and retry. Unlike `_guard_shell_wiki_write`
    this denies rather than asks: the recipient is the agent (which can
    act on it and re-issue the edit), not the user."""
    session_id = payload.get("session_id")
    state = write_session_state(
        paths, session_id, dirty=True, touched=_touched_rel(paths, payload)
    )

    if config.hooks_search_gate == "off":
        return None
    if state.get("searched") or state.get("search_gate_shown"):
        return None

    write_session_state(paths, session_id, search_gate_shown=True)
    return permission_output("deny", _SEARCH_GATE_MESSAGE)


def _evaluate_shell_pretooluse(payload: dict) -> dict | None:
    """Bash/PowerShell calls are checked for a raw shell write into
    `wiki/*.md` or `raw/**`, which would otherwise walk straight around the
    guard that covers the native Edit/Write tools. Both shell tools use the
    same `tool_input.command` shape, so one implementation covers either.

    Session state is deliberately *not* touched here: `llmw search` and
    `llmw write`/`edit`/`patch`/`archive` record themselves when they
    actually run (`hook_state.mark_searched_for_env_session` /
    `clear_dirty_for_env_session`). Guessing from the command string
    cleared the update gate for `llmw edit --help`, for a command that
    then failed, and for the words showing up in an unquoted argument."""
    command = (payload.get("tool_input") or {}).get("command")
    if not command or not isinstance(command, str):
        return None
    if not _SHELL_MUTATION_RE.search(command):
        return None

    try:
        root = find_project_root(Path(payload.get("cwd") or "."))
    except ProjectNotFoundError:
        return None

    # A sanctioned llmw mutation naming a wiki path is not a bypass — and
    # it trips the mutation regex above all on its own, since page content
    # piped in via `--stdin <<EOF` routinely holds a `>` markdown
    # blockquote that reads exactly like a redirect.
    if _LLMW_MUTATE_RE.search(_strip_shell_literals(command)):
        return None

    paths = ProjectPaths.for_project_root(root)
    return _guard_shell_wiki_write(paths, command, payload.get("cwd"))


def _guard_shell_wiki_write(paths: ProjectPaths, command: str, cwd: str | None) -> dict | None:
    """Block a shell command that looks like it writes to `wiki/*.md` or
    `raw/**`, following the same `wiki_guard` setting as the Edit-tool
    path: "deny" by default, "ask" only when configured. This used to
    always "ask" on the grounds that a command string is guesswork and a
    wrong deny would strand the agent — but the reason text of a deny goes
    to the *agent*, which can re-issue the work as `llmw write`/`edit`/
    `patch`/`archive`, while an "ask" interrupts the *user* over a decision
    only the agent can act on (same reasoning as the search gate). Reads
    no longer reach here at all, so what's left is writes, and writes have
    an llmw equivalent every time; `wiki_guard = "ask"` stays available for
    a project that does need to approve one-off shell surgery by hand."""
    guard = _load_project_config(paths).hooks_wiki_guard
    if guard == "off":
        return None
    decision = "ask" if guard == "ask" else "deny"

    # The hook process's own cwd is not the session's — with no `cwd` in the
    # payload, resolve relative tokens against the project root instead.
    base = Path(cwd) if cwd else paths.project_root
    for token in _PATH_TOKEN_RE.findall(command):
        token = token.strip("'\"")
        if "/" not in token and "\\" not in token:
            continue
        if set(token) & _UNRESOLVABLE_CHARS:
            continue
        try:
            fs_path = (base / token.replace("\\", "/")).resolve()
        except (OSError, ValueError):
            continue
        if paths.is_inside_raw(fs_path):
            return permission_output(decision, _raw_deny_message(paths.rel(fs_path)))
        if paths.is_inside_wiki(fs_path) and fs_path.suffix.lower() == ".md":
            return permission_output(decision, _wiki_edit_message(paths.rel(fs_path)))
    return None


def _evaluate_wiki_mcp_pretooluse(payload: dict, tool_name: str) -> None:
    """A direct call to this plugin's own llm-wiki MCP tools rather than a
    shell-invoked `llmw` command — same session-state bookkeeping as
    `_evaluate_shell_pretooluse`, keyed off the MCP tool name instead of
    parsing a command string."""
    try:
        root = find_project_root(Path(payload.get("cwd") or "."))
    except ProjectNotFoundError:
        return None

    paths = ProjectPaths.for_project_root(root)
    session_id = payload.get("session_id")

    if tool_name == WIKI_MCP_SEARCH_TOOL:
        write_session_state(paths, session_id, searched=True)
    else:
        write_session_state(paths, session_id, dirty=False, touched=[])
        note_mcp_write(paths, session_id)
    return None


_NO_PROJECT_HINT = (
    "No llmw wiki here. Run `llmw init` for persistent project knowledge."
)


def evaluate_sessionstart(cwd: str) -> str | None:
    try:
        root = find_project_root(Path(cwd))
    except ProjectNotFoundError:
        return _NO_PROJECT_HINT

    paths = ProjectPaths.for_project_root(root)
    status = _build_status(paths)
    # Relative to the project root (not `paths.root`/wiki_root), so this
    # correctly reads "ai-wiki/wiki" when the wiki is nested there.
    wiki_rel = paths.wiki.resolve().relative_to(paths.project_root.resolve()).as_posix()

    if not status.index_exists:
        pages_note = "index not built yet — run `llmw rebuild`"
    else:
        pages_note = f"{status.wiki_page_count} pages indexed"

    text = (
        f"llmw wiki: {wiki_rel}/ ({pages_note}). Search with `llmw search`; "
        "change wiki only through `llmw write`/`edit`/`patch`/`archive`."
    )
    try:
        from llmw.claims import open_findings

        # Counted without re-reading pages: SessionStart must stay fast.
        pending = len(open_findings(paths, autoclose=False))
    except Exception:  # noqa: BLE001
        pending = 0
    if pending:
        text += f" Claim reviews open: {pending} (`llmw review`)."
    return text


_PROMPT_REMINDER = (
    "Project wiki available: run `llmw search` before substantive work if relevant."
)

# Below this, a prompt is almost certainly a trivial reply ("ok", "thanks",
# "yes continue") or a slash command with no chance of being wiki-relevant —
# reminding the agent to search there just teaches it to tune the reminder
# out, and can even prompt a pointless `llmw search` call mid-task. This is
# a length check, not a relevance guess: still no keyword-matching.
_TRIVIAL_WORD_THRESHOLD = 4
_TRIVIAL_CHAR_THRESHOLD = 20


def _is_trivial_prompt(prompt: str) -> bool:
    stripped = prompt.strip()
    if stripped.startswith("/"):
        return True
    return (
        len(stripped) < _TRIVIAL_CHAR_THRESHOLD
        and len(stripped.split()) < _TRIVIAL_WORD_THRESHOLD
    )


def evaluate_userpromptsubmit(payload: dict) -> str | None:
    """UserPromptSubmit hook: on every non-trivial user message, remind the
    agent to search the wiki itself before starting work. Deliberately does
    not try to guess relevance by keyword-matching the prompt text — a
    mechanical match can miss a note that's phrased differently, and a
    false "no related notes" signal is worse than a generic reminder; the
    actual search is left to the agent's own judgment. Fails open (returns
    None) outside a real llmw project or for a trivially short prompt.
    """
    prompt = payload.get("prompt")
    if not prompt or not isinstance(prompt, str):
        return None

    if _is_trivial_prompt(prompt):
        return None

    try:
        find_project_root(Path(payload.get("cwd") or "."))
    except ProjectNotFoundError:
        return None

    return _PROMPT_REMINDER


_UPDATE_GATE_MESSAGE = (
    "Source changed: record durable knowledge with `llmw write`/`edit`/"
    "`patch` and `--reason`, or explicitly decide no wiki update is needed."
)


# How many pages the reminder will name. The point is to hand the agent a
# short list it can act on, not to enumerate everything adjacent to a wide
# refactor — this hook already documents reminder fatigue as the reason
# its trivial-prompt filter exists.
_MAX_NAMED_PAGES = 5


def _update_gate_reason(paths: ProjectPaths, touched: object) -> str:
    """The plain reminder, plus the pages that say they describe what
    changed this turn.

    Answering "which page went stale?" is the part the agent otherwise has
    to remember unaided — the same burden that produced the staleness
    problem — and the information exists right here: PreToolUse recorded
    the files, and pages declare their own `code:` list.

    Only a declared list is precise enough to use. Searching page bodies
    for the filename was measured on this repo's wiki and does not
    discriminate: "hook" appears in 20 of 30 pages and every FTS result
    scores a flat 0.0, because IDF collapses on a small corpus that is
    topically about its own search terms.
    """
    if not isinstance(touched, list) or not touched:
        return _UPDATE_GATE_MESSAGE

    # Imported here rather than at module scope: `llmw.queries` is
    # sqlite3-only, and Stop is the one event that needs it.
    from llmw.queries import open_ro, pages_declaring_files

    conn = open_ro(paths)
    if conn is None:
        return _UPDATE_GATE_MESSAGE
    try:
        named, total = pages_declaring_files(conn, list(touched), _MAX_NAMED_PAGES)
    finally:
        conn.close()

    if not named:
        return _UPDATE_GATE_MESSAGE
    # Say what was left out. A cap that hides itself reads as "these are
    # all of them", which is worse than the long list it replaced.
    more = f" (+{total - len(named)} more of {total})" if total > len(named) else ""
    return (
        f"{_UPDATE_GATE_MESSAGE}\n"
        f"Pages describing what changed, newest first{more}: {', '.join(named)}"
    )


def evaluate_stop(payload: dict) -> dict | None:
    """Stop hook: fires at the end of every agent turn. If source files
    changed this session since the wiki was last touched, blocks the stop
    once with a reminder — relies on Claude Code's `stop_hook_active` flag
    (set on the forced-continuation retry) to fire at most once per turn
    rather than looping. Fails open outside a real llmw project or once
    the update gate is turned off."""
    if payload.get("stop_hook_active"):
        return None

    try:
        root = find_project_root(Path(payload.get("cwd") or "."))
    except ProjectNotFoundError:
        return None

    paths = ProjectPaths.for_project_root(root)
    review = _claim_review_reason(paths, payload.get("session_id"))
    review_block = {"decision": "block", "reason": review} if review else None
    config = _load_project_config(paths)
    if config.hooks_update_gate == "off":
        return review_block

    state = read_session_state(paths, payload.get("session_id"))
    if not state.get("dirty"):
        return review_block

    # Fires once per "source changed" episode, not on every turn until the
    # wiki is touched: a turn that legitimately needs no wiki update would
    # otherwise re-block at the end of every later turn in the session,
    # with nothing left for the agent to act on. New source edits set the
    # flag again and earn a fresh reminder.
    write_session_state(paths, payload.get("session_id"), dirty=False, touched=[])
    reason = _update_gate_reason(paths, state.get("touched"))
    if review:
        reason = f"{review}\n\n{reason}"
    return {"decision": "block", "reason": reason}


def _claim_review_reason(paths: ProjectPaths, session_id: str | None) -> str | None:
    """Open claim-review findings this session created, each blocking the
    stop once. A single wiki write clears `dirty`, which is exactly how a
    stale linked page slipped through before; this check does not depend on
    it. Ids already shown are remembered so the same list never blocks
    twice — after that they live in `llmw review` and `lint`."""
    if not session_id:
        return None
    try:
        from llmw.claims import format_findings, load_review_config, open_findings

        state = read_session_state(paths, session_id)
        findings = open_findings(paths, session=session_id, since=state.get("review_since"))
        shown = set(state.get("review_blocked") or [])
        new = [f for f in findings if f.id not in shown]
        if not new:
            return None
        ids = sorted(shown | {f.id for f in findings})
        saved = write_session_state(paths, session_id, review_blocked=ids)
        # Block only once the "already shown" record is on disk. If it could
        # not be saved, the next Stop would see the same ids as new and block
        # again, every turn: fail open instead.
        if not set(ids) <= set(saved.get("review_blocked") or []):
            return None
        if read_session_state(paths, session_id).get("review_blocked") != saved.get("review_blocked"):
            return None
        return "\n".join(format_findings(new, load_review_config(paths).max_lines))
    except Exception:  # noqa: BLE001 - a hook must never crash a turn
        return None


def note_mcp_write(paths: ProjectPaths, session_id: str | None) -> None:
    """Remember when this session first wrote through the MCP tools. The MCP
    server process has no session id of its own, so its findings carry none;
    the Stop hook attributes those created after this moment to the session."""
    if not session_id:
        return
    import datetime

    state = read_session_state(paths, session_id)
    if not state.get("review_since"):
        write_session_state(
            paths, session_id,
            review_since=datetime.datetime.now().isoformat(timespec="seconds"),
        )
