---
name: llm-wiki
description: Check, search, read, or update the project wiki and persistent project knowledge. Trigger on "check the wiki", "update the wiki", "what did we decide?", "project history", "프로젝트 위키", "위키 확인", "위키 업데이트", "전에 뭐로 결정했지?", and equivalents.
---

# LLM Wiki

Use native `llm-wiki` MCP tools; do not load the whole wiki manually. “Wiki” means this project unless context says otherwise.

## Workflow

1. Call `llmw_status`; before relevant substantial work or questions, call `llmw_search`, then `llmw_read` for matching pages. Mechanism claims are dated: when `updated` predates the code you are changing, verify the file/function detail in source — the recorded *why* still holds.
2. Record durable knowledge after work. **Mechanism, not narrative:** name the file/function call chain and order, and list those files under a `code:` frontmatter key so a later turn editing them is told this page exists. Use `llmw_edit` for exact changes, `llmw_patch` for diffs, `llmw_write` for new or replacement pages, and `llmw_archive` instead of delete; every mutation needs a meaningful `reason`. When a new page replaces an earlier decision *wholly*, pass `supersedes` with the old path so it is marked in the same write; when it overturns only part of one, leave that page active and add an inline "Superseded in vX — see Y" at the claim itself. When you correct a claim in a page body, update its `summary` in the same edit — search shows the summary first. A conflict between sources that is not settled yet stays at the claim, marked unresolved with both sources; do not pick a side silently. Bump `updated` when you re-checked a page's claims against current code, not merely because you touched the file.
3. After a write, `claim review:` lines may follow: each is a line in another page that this write may have made stale (`conflict`) or that repeats its facts (`duplicate`). Judge only those lines: fix the line (the finding closes itself), or add a link to the new page plus a marker at that line and run `llmw_review_resolve` with action `superseded`, or action `kept` with a note saying why it still holds. Current state (versions, sizes, settings) lives on one page, the component or overview page; decisions keep dated observations and link it, so move a duplicated fact there instead of copying it.
4. If no wiki exists, call `llmw_init` only when the user explicitly asks to create one; otherwise say initialization is needed.
5. Capture stated preferences or conventions without waiting to be asked: edit `.codex/rules/` for small always-apply rules, or write a wiki entry for a decision with a why. Briefly report it.

## Safety

- Never modify `raw/` or use generic file-edit tools on `wiki/*.md`; use MCP tools.

See [reference.md](reference.md) and [examples.md](examples.md).
