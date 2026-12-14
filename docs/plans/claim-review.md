# Plan: Claim review on write (stale claims + duplicated state)

Living checklist. Status legend: `[ ]` not started · `[~]` in progress · `[x]` done

## Problem

Two failures the existing hooks do not catch, both observed in a real vault:

1. **Stale claim in a linked page.** Page B (new decision) links page A and
   records a new fact ("app rebuilt, now N2 bytes"). A still says "board still
   runs the N1-byte build". The writer of B saw A (it linked it) and still did
   not fix it. The Stop hook only checks that *some* wiki write happened, and
   one write clears `dirty`/`touched` for the whole session.
2. **Duplicated current state.** The same current-state facts (a build size, a
   program version) get copied into several pages, so every later change has
   to find and fix all copies, and some are missed.

Rules alone ("update touched pages", "keep current state in one place")
already exist in `schema.md` and are not followed. The fix must make the agent
produce evidence that the machine can check, without spending tokens on work
code can do.

## Design principle: code selects and verifies, the agent only judges

| Step | Who | Token cost |
|---|---|---|
| Pick candidate pages | code (SQL on links + tags) | 0 |
| Pick candidate lines | code (fact tokens + word overlap) | 0 |
| Decide "does this line conflict / duplicate?" | agent | a few lines per write |
| Check the stated disposition actually happened | code | 0 |
| Remember unresolved items across sessions/PCs | code (files under `.llmw/`) | 0 |

The agent never re-reads whole pages or retypes quotes: it answers with a
finding id and one action.

## Measured on a real vault (1,371 pages, read-only replay)

- Incident replay (B written while A held the old claim): candidate set = A
  only; 6 candidate lines in A, and the stale-claim line is one of them
  (verified on untruncated output). Some lines are whole long paragraphs, so
  output shows a window around the matched token.
- Duplication replay: exactly the 2 pages that really duplicated the state.
- Last 52 edit pairs from backups: conflict check 0 lines in 37/52, total 54
  lines, max 26 (→ cap). Duplication check 0 in 42/52, total 14 pages.
- Newly created pages (35 most recent `write`s, replayed with empty
  "before", whole body = added): conflict 0 lines in 34/35, max 8 (the
  incident page itself); duplicates median 0, max 3 pages.
- First duplication draft (all pages, any single token) flagged up to 78 pages
  per write: hence same-project scope and ≥2 shared tokens.

## Phase 1 — detection (`src/llmw/claims.py`, new)

- [ ] `fact_tokens(line)`: version strings `a.b.c(.d)`, integers ≥4 digits
      (bare years 19xx/20xx excluded), `COM\d+`, ids like `[A-Z]\d{4,}`.
      Fenced code blocks and frontmatter are skipped.
- [ ] `added_lines(before, after)`: body lines added by this write
      (difflib, frontmatter stripped). `write` of a new page = all body lines.
- [ ] **Conflict candidates:** active pages with a direct link either way to
      the written page AND ≥2 shared tags. Within each, lines that contain a
      fact token and share ≥2 words (Hangul/Latin, ≥2 chars, lowercased) with
      an added line that also contains a fact token. Words go through
      `korean.strip_josa` so particles do not hide a match.
- [ ] **Duplicate candidates:** active pages in the same project
      (`wiki/projects/<slug>/` or `wiki/_shared/`) whose body contains ≥2 of
      the distinctive tokens (len ≥5, not `COM`) from the added lines. Report
      the matching lines.
- [ ] Excluded pages: non-active status, `wiki/log*.md`, `wiki/index.md`,
      archived, sync-conflict copies (name contains "conflicted copy" or the
      localized marker — configurable list).
- [ ] **No fix-induced loop:** skip a finding for page pair {X, Y} (either
      direction) when a finding for that pair is open, or was resolved in the
      last 7 days. Fixing A after writing B must produce 0 new findings.
- [ ] Caps: ≤8 lines per write in total (conflict first); each line shown as
      a ≤160-char window around the first matched token. Anything over the cap is counted ("+N more"), still stored.
- [ ] Uses the freshly built index (runs after `index_changed`). No full-body
      FTS `terms` scan (the `related.py` default path reads every body).
- [ ] Config `[review]` in `.llmw/config.toml`: `enabled` (default true),
      `min_shared_tags` 2, `min_shared_words` 2, `dup_min_tokens` 2,
      `max_lines` 8, `exclude_globs`, `token_patterns` (default: versions,
      ≥4-digit numbers, `[A-Z]\d{4,}`; site-specific ones like `COM\d+` go
      in config, not code), `supersede_markers`.

## Phase 2 — findings store + resolution

- [ ] One JSON file per finding: `.llmw/reviews/<id>.json` (one file per item
      so file-sync tools do not create conflict copies of a shared list).
      Fields: id, kind (`conflict`|`duplicate`), source page, target page,
      target line text (normalized), source line text, created, status,
      session (`CLAUDE_CODE_SESSION_ID` when set).
- [ ] **Auto-close:** when listing/checking, a finding whose target line (and
      for duplicates, source line) no longer exists is closed by code as
      `fixed` with no agent action.
- [ ] id = short hash of (kind, source, target, normalized target line). A
      finding already resolved with the same id is not reopened.
- [ ] Line normalization: collapse whitespace, strip list markers/emphasis
      (`-`, `*`, `**`, backticks), so rewrapping or bolding does not make
      "fixed" look like "unchanged".
- [ ] `llmw review` — list open findings, compact (`id kind target:line text`).
      `--json` for tools.
- [ ] `llmw review resolve <id> --action <a> [--note "..."]`, verified:
  - `fixed`: the normalized target line no longer appears in the target page
    (for `duplicate`, either the target line or the source line is gone).
  - `superseded`: target line still there, and within ±3 lines of it a link
    to the source page plus a marker (configurable words, default
    `superseded|대체|철회|정정|→`).
  - `kept`: `--note` required (≥10 chars); stores the target page body hash.
  - Failed verification: exit 1 with the reason; the finding stays open. No
    repeated blocking anywhere: open findings surface in write output, `lint`
    and `status`.
- [ ] MCP: `review_list`, `review_resolve` tools mirroring the CLI.

## Phase 3 — surfacing

- [ ] `write`/`edit`/`patch` (CLI + MCP): after a successful write, findings
      are emitted through the existing `on_notice` channel: one header line +
      ≤8 finding lines + the resolve command. Zero findings → no output.
- [ ] `lint`: new `open_claim_reviews` count/list (not part of `is_clean`
      failure until a later release, to avoid breaking existing CI users).
- [ ] `status --brief`: one line `claim reviews open: N` when N>0.
- [ ] Stop hook: if findings created in this session are still open after
      auto-close, **block once** with the compact list (independent of the
      `dirty` flag, which a single write clears). The blocked ids are stored
      in session state so the same ids never block twice; later they show in
      `lint` and SessionStart (one line). Uses `stop_hook_active` like today.

## Phase 4 — rules + skill text

- [ ] Plugin `SKILL.md` (+ template copy, parity test): after a write that
      prints findings, resolve each with `llmw review resolve`; current-state
      facts live on the component/overview page, decisions keep dated
      observations and link it.
- [ ] Vault `schema.md` (user side, not this repo): "current state in one
      place" rule.

## Phase 5 — tests (TDD, synthetic pages only — public repo)

- [ ] Incident replay: A (old claim) linked by new B with 2 shared tags →
      1 conflict finding pointing at A's line; unrelated A' (1 shared tag) → none.
- [ ] Duplicate: new page repeats 2 version/size tokens from a same-project
      page → finding; different project → none; one token → none.
- [ ] resolve: fixed passes only after the line is changed; superseded needs
      link + marker near the line; kept needs note; rewrap/bold does not fool
      `fixed`. Resolved finding not reopened by the next write.
- [ ] Loop: write B → finding on A → fix A (adds the new value to A) → 0 new
      findings; finding auto-closes.
- [ ] Stop: blocks once for this session's open findings, never twice for
      the same ids, ignores other sessions' findings.
- [ ] Caps and "+N more". Disabled config → no findings. No index → no crash.
- [ ] MCP write returns findings in `notices`; MCP resolve works.
- [ ] Version lockstep 0.1.35, docs parity for any doc touched.

## Phase 6 — real-vault trial (on a copy, never the live vault)

- [ ] Run the dev build only via `uv run` in the clone (the installed global
      `llmw` drives the live hooks; do not reinstall it). Copy only `wiki/`,
      `index.md`, `log.md`, `schema.md`, `.llmw/config.toml` to a temp dir,
      `rebuild` there, and confirm `status` shows the copy's root before any
      write. Delete the copy afterwards.
- [ ] On the copy: pick ~2 projects × ~5 recent edit pairs
      from backups; replay through the dev build; record findings count,
      precision (judged), tokens printed.
- [ ] Replay the incident from backups → finding appears; resolve it.

## Phase 7 — live vault cleanup (after review, user's vault)

- [ ] Remove today's duplicated current-state facts from the two decision
      pages; keep them on the component page; decisions link it.
- [ ] Add the "current state in one place" rule to the vault `schema.md`.

## Known limits

- `fixed` passes when the line changed at all; it cannot tell a correct fix
  from a cosmetic one. Code verifies that the step was done, not that the
  judgement was right.
- Detection is token/word overlap: a contradicting claim with no number,
  version or id in it is not found.

## Out of scope (this release)

- `code:` path normalization (absolute → root-relative, case-insensitive) and
  Codex `apply_patch` file names: separate change, separate release.
- Semantic contradiction detection beyond token/word overlap.

## Review round 2 (Codex, after the first implementation) — applied

- Presence is three-valued (present / absent / unknown). Only a page read
  successfully, or one gone from both disk and index, can close a finding;
  a lock, a sync gap or broken frontmatter is "unknown".
- Duplicates are re-judged on every shared token, re-tokenized on both
  sides (no substring hits like `X509800`), with exact-prefix project scope.
- The finding id includes the new facts' tokens; only the reverse direction
  is quieted for 7 days. A later different value raises a new finding.
- `superseded` checks the real link target and ignores markers and links in
  code; `kept` needs a note with words. Restyling or rewrapping the line is
  not `fixed`: the old token must leave its context.
- Codex: MCP writes record `review_since` in the hook session state; the
  Codex Stop hook runs the same check. Records are validated (id = file
  name, 16 hex; paths under `wiki/`), temp files are unique.
- Ids are 16 hex; output shows 8, resolve accepts any unique prefix ≥6.
- `log*.md` excluded; Korean markers in the defaults; config key is
  `exclude_names` (substring match), not globs.
- Stop fails open when it cannot save the "already shown" ids.

## Round 3 (advisor, after measuring precision on the vault copy) — applied

- Precision on the incident replay: of 9 conflict lines raised by word
  overlap, the 4 that held a same-kind, different value were all relevant;
  the other 5 (an IP address, a delay, a commit-hash fragment) were all
  noise. Conflicts now require such a sibling value on the line
  (`conflict_requires_sibling`, default true). Sibling = same digit shape and
  within 2x for numbers, same major for versions, same letter for ids.
- After the change: incident replay raises 6 conflicts + 1 duplicate, both
  stale-claim lines among them with the window on the value; the 14-edit
  replay across four projects raises 0.
- A paragraph with several sibling values yields one finding per value.
- `superseded` evidence must sit within 200 characters of the flagged value
  (or on the next prose line); `→` is no longer a default marker. On the
  copy, `superseded` without any edit was refused for both stale lines.
- `kept` takes one id per call. Real hook entry points (`llmw hook stop`)
  on the copy: first call blocks (0.3 s), repeats and the forced
  continuation are silent; SessionStart 0.8 s.

## Round 4 (final narrow review)

- A conflict id now includes the flagged token, so two sibling values in one
  window (a size and a version on the same line) are two findings.
- Presence matches the old value on raw digits, so gluing a unit to it
  ("NNNNN bytes" to "NNNNNbytes") no longer counts as a fix.
- The next prose line counts toward `superseded` only for its first 200 chars.
- Pruning removes only `fixed` records older than 30 days, after re-reading
  each one; `kept` and `superseded` records stay, because their line is still
  on the page and the record is what keeps the same id from being raised again.
- MCP `llmw_review_resolve` refuses an empty id list.
