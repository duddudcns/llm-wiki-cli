"""Logic behind `llmw hook codex-pretooluse` / `llmw hook codex-stop` — the
Codex CLI plugin's PreToolUse and Stop hooks (see
`plugins/llm-wiki/hooks/hooks.json`).

Codex's hook payload/event model closely mirrors Claude Code's: the same
`session_id`/`cwd`/`tool_name`/`tool_input`/`stop_hook_active` fields, and
the same PreToolUse `permissionDecision` / Stop `decision: "block"` output
shapes as [[hook.py]]. What differs is the tool surface: Codex has no CLI
equivalent of `llmw` for the agent to shell out to, so file edits go
through the `apply_patch` tool and wiki search/write go through this
plugin's own MCP tools (`mcp__llm-wiki__llmw_search`,
`mcp__llm-wiki__llmw_write`, plus the `llmw_edit`/`llmw_patch`/
`llmw_archive` mutation tools added alongside them) rather than a Bash
command containing the literal string "llmw". This module ports
`hook.py`'s session-scoped search-before-work / update-after-work soft
gates to that tool surface, sharing the same `llmw.hook_state` session
store (session ids never collide across platforms, so one project can be
worked on from both a Claude Code and a Codex session without
cross-talk). The search gate answers "deny" rather than "ask" for the same
reason as [[hook.py]]: its message is addressed to the agent, which can
search and re-issue the patch itself, so interrupting the user for it buys
nothing.

Unlike the Claude Code integration, there is no wiki/raw PreToolUse guard
here: wiki mutations already only happen through the validated MCP
mutation tools in the intended Codex workflow, so an `apply_patch` call
is treated as "real work" for gating purposes without inspecting its
target path.
"""

from __future__ import annotations

from pathlib import Path

from llmw.hook import WIKI_MCP_MUTATE_TOOLS as _MUTATE_TOOLS
from llmw.hook import WIKI_MCP_SEARCH_TOOL as _SEARCH_TOOL
from llmw.hook import _claim_review_reason, note_mcp_write, permission_output
from llmw.hook_state import read_session_state, write_session_state
from llmw.paths import ProjectNotFoundError, ProjectPaths, find_project_root

# Imported at the point of use, not here: `llmw.indexer` pulls the
# parser -> frontmatter -> yaml chain, and hooks.json spawns this
# process on every matched tool call. See llmw/hook.py for the same
# treatment on the Claude side.


def _load_project_config(paths: ProjectPaths):
    from llmw.indexer import load_project_config

    return load_project_config(paths)

_SOURCE_EDIT_TOOLS = {"apply_patch"}
_WATCHED_TOOLS = _SOURCE_EDIT_TOOLS | {_SEARCH_TOOL} | _MUTATE_TOOLS

_SEARCH_GATE_MESSAGE = (
    "Search first: call `llmw_search`, or explicitly judge this task "
    "wiki-irrelevant — then retry this edit. Fires once per session: the "
    "retry goes through either way."
)

_UPDATE_GATE_MESSAGE = (
    "Source changed: call `llmw_write`/`llmw_edit`/`llmw_patch` with a "
    "meaningful `reason`, or explicitly decide no wiki update is needed."
)


def evaluate_codex_pretooluse(payload: dict) -> dict | None:
    tool_name = payload.get("tool_name")
    if tool_name not in _WATCHED_TOOLS:
        return None

    try:
        root = find_project_root(Path(payload.get("cwd") or "."))
    except ProjectNotFoundError:
        return None

    paths = ProjectPaths.for_project_root(root)
    session_id = payload.get("session_id")

    if tool_name == _SEARCH_TOOL:
        write_session_state(paths, session_id, searched=True)
        return None
    if tool_name in _MUTATE_TOOLS:
        write_session_state(paths, session_id, dirty=False, touched=[])
        note_mcp_write(paths, session_id)
        return None

    # tool_name == "apply_patch": a real source-file edit.
    config = _load_project_config(paths)
    state = write_session_state(paths, session_id, dirty=True)
    if config.hooks_search_gate == "off":
        return None
    if state.get("searched") or state.get("search_gate_shown"):
        return None
    write_session_state(paths, session_id, search_gate_shown=True)
    return permission_output("deny", _SEARCH_GATE_MESSAGE)


def evaluate_codex_stop(payload: dict) -> dict | None:
    if payload.get("stop_hook_active"):
        return None

    try:
        root = find_project_root(Path(payload.get("cwd") or "."))
    except ProjectNotFoundError:
        return None

    paths = ProjectPaths.for_project_root(root)
    # Same claim-review check as the Claude Code Stop hook: one block per new
    # finding id, independent of `dirty`, which every wiki write clears.
    review = _claim_review_reason(paths, payload.get("session_id"))
    review_block = {"decision": "block", "reason": review} if review else None
    config = _load_project_config(paths)
    if config.hooks_update_gate == "off":
        return review_block

    state = read_session_state(paths, payload.get("session_id"))
    if not state.get("dirty"):
        return review_block

    # Once per "source changed" episode, not every turn until the wiki is
    # touched — same reasoning as [[hook.py]]'s `evaluate_stop`.
    write_session_state(paths, payload.get("session_id"), dirty=False, touched=[])
    reason = f"{review}\n\n{_UPDATE_GATE_MESSAGE}" if review else _UPDATE_GATE_MESSAGE
    return {"decision": "block", "reason": reason}
