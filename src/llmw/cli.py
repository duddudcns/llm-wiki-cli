"""llmw CLI entry point (typer app)."""

from __future__ import annotations

import json as jsonlib
from pathlib import Path
from typing import Optional

import typer
from typer.core import TyperCommand

try:
    from typer._click.exceptions import UsageError
except ImportError:  # Typer versions before Click was vendored
    from click import UsageError
from rich.console import Console

import sys

from llmw import __version__
from llmw.archive import PageNotFoundForArchiveError, archive_page as do_archive
from llmw.bootstrap import ProjectAlreadyExistsError, UnknownLayoutError, init_project
from llmw.config import ConfigError
from llmw.freshness import describe as describe_freshness
from llmw.frontmatter import InvalidFrontmatterError
from llmw.graph import build_graph, write_graph_html, write_graph_json
from llmw.health import check_health
from llmw.hook_entry import run_event
from llmw.hook_state import clear_dirty_for_env_session, mark_searched_for_env_session
from llmw.indexer import index_changed, rebuild as rebuild_index
from llmw.ingest import (
    SourceAlreadyIngestedError,
    SourceNotFoundError,
    SourceNotInRawError,
    UnsupportedSourceTypeError,
    ingest_source,
)
from llmw.lint import run_lint
from llmw.locks import LockedError
from llmw.patching import PatchApplyError
from llmw.paths import ProjectNotFoundError, resolve_paths
from llmw.queries import IndexNotBuiltError, backlinks as query_backlinks, find_page_row, open_ro
from llmw.queries import outgoing_links as query_outgoing_links
from llmw.read import PageNotFoundError, read_page
from llmw.related import DEFAULT_CATEGORIES, PageNotIndexedError, related as related_pages
from llmw.safety import PathNotAllowedError, ReasonRequiredError
from llmw.search import search as search_pages
from llmw.status import build_status
from llmw.writer import (
    FileExistsConflictError,
    FileNotFoundForPatchError,
    OldStringNotFoundError,
    OldStringNotUniqueError,
    SupersedeTargetError,
    edit_page as do_edit,
    patch_page as do_patch,
    write_page as do_write,
)

app = typer.Typer(
    name="llmw",
    help="Headless Obsidian-like LLM Wiki CLI for AI agents.",
    no_args_is_help=True,
)
# markup=False/highlight=False everywhere: wiki content (titles, summaries,
# link targets, error messages) is arbitrary user text and must never be
# parsed as rich markup — a page containing e.g. "[LEA-3004]" next to
# anything bracket-slash-shaped can otherwise raise rich.errors.MarkupError
# and crash the whole command, or silently swallow "[bold]...[/bold]"-shaped
# substrings. See git log for the bug this fixed.
# Force UTF-8 on stdout/stderr: on Windows, a piped/redirected stream (Git
# Bash, `> file`, CI logs) falls back to the locale encoding (cp949 etc),
# mangling non-ASCII wiki content and raising UnicodeEncodeError on
# characters outside that codepage. No-op where the stream is already UTF-8
# (PowerShell console, WSL, Linux/macOS).
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8")

console = Console(markup=False, highlight=False)
err_console = Console(stderr=True, markup=False, highlight=False)


def _err(message: object) -> None:
    err_console.print(f"ERROR: {message}", style="bold red")


def _notice(message: str) -> None:
    """Writer notices go to stderr: stdout is the machine-readable half
    of every command here, and `read --full` in particular is snapshotted
    verbatim before a series of `llmw edit --old` calls."""
    err_console.print(f"note: {message}", style="dim", markup=False)


def _warn(message: object) -> None:
    err_console.print(f"WARN: {message}", style="yellow")


def _print_json(payload) -> None:
    # Deliberately bypass rich here, not just its markup parsing: Console
    # also soft-wraps long lines at terminal width by default, which would
    # inject a hard newline into the middle of a JSON string value and
    # break `json.loads` on the other end. Plain stdlib print has neither
    # failure mode.
    print(jsonlib.dumps(payload, indent=2))


def _version_callback(value: bool) -> None:
    if value:
        console.print(__version__)
        raise typer.Exit()


# Set by the `--root`/`LLMW_ROOT` global option in `main()` before any
# command body runs. `None` means "walk up from cwd looking for `.llmw`
# or `ai-wiki/.llmw`" (the default, auto-detecting behavior).
_root_override: Optional[Path] = None


def _require_paths():
    try:
        return resolve_paths(root_override=_root_override)
    except ProjectNotFoundError as exc:
        _err(exc)
        raise typer.Exit(code=1) from exc


@app.callback()
def main(
    version: Optional[bool] = typer.Option(
        None, "--version", callback=_version_callback, is_eager=True
    ),
    root: Optional[Path] = typer.Option(
        None,
        "--root",
        envvar="LLMW_ROOT",
        help=(
            "Project root to use instead of auto-detecting it from the "
            "current directory. Still auto-detects raw/wiki/.llmw directly "
            "in this path vs. nested under 'ai-wiki/'."
        ),
    ),
) -> None:
    """llmw: headless Obsidian-like LLM Wiki CLI."""
    global _root_override
    _root_override = root


@app.command()
def init(
    path: Path = typer.Argument(Path("."), help="Project root to initialize."),
    force: bool = typer.Option(False, "--force", help="Reinitialize an existing project."),
    claude_plugin: bool = typer.Option(
        True,
        "--claude-plugin/--no-claude-plugin",
        help=(
            "Scaffold a project-local .claude/skills/llm-wiki/ and "
            ".claude-plugin/plugin.json. Use --no-claude-plugin if the "
            "llm-wiki Claude Code plugin is already installed from the "
            "marketplace, to avoid a redundant local copy of the same skill."
        ),
    ),
    layout: str = typer.Option(
        "classic",
        "--layout",
        help=(
            "'classic' puts raw/, wiki/, .llmw/ directly in <path>. "
            "'ai-wiki' nests them under <path>/ai-wiki/ instead, keeping "
            "<path> itself uncluttered."
        ),
    ),
    adopt: bool = typer.Option(
        False,
        "--adopt",
        help=(
            "Adopt a directory that already has real wiki content under its "
            "own conventions: create .llmw/ + config only, and never write "
            "the default content files (raw/README.md, wiki/index.md, "
            "wiki/overview.md, wiki/log.md) or default taxonomy subfolders — "
            "not even with --force."
        ),
    ),
) -> None:
    """Scaffold raw/, wiki/, .llmw/, and (by default) the Claude Code skill/plugin."""
    try:
        paths = init_project(
            path, force=force, claude_plugin=claude_plugin, layout=layout, adopt=adopt
        )
    except ProjectAlreadyExistsError as exc:
        _err(exc)
        raise typer.Exit(code=1) from exc
    except UnknownLayoutError as exc:
        _err(exc)
        raise typer.Exit(code=1) from exc
    if paths.root == paths.project_root:
        console.print(f"Initialized llmw project at {paths.root}", style="bold")
    else:
        console.print(
            f"Initialized llmw project at {paths.project_root} "
            f"(wiki data under {paths.root})",
            style="bold",
        )
    if adopt:
        # `init` builds no index, which is right for an empty project and
        # wrong to leave silent here: the user just pointed llmw at a wiki
        # that already has content, and the next command they run —
        # `llmw search`, per the skill — would fail with "Index not built
        # yet" and no idea that adopting was not the last step.
        console.print("Next: run `llmw rebuild` to index the pages already here.")


@app.command()
def status(
    brief: bool = typer.Option(True, "--brief/--no-brief"),
    json: bool = typer.Option(False, "--json"),
) -> None:
    """Show a quick summary of the wiki and index state."""
    paths = _require_paths()
    report = build_status(paths)

    if json:
        _print_json({**report.as_dict(), "open_claim_reviews": _open_review_count(paths)})
        return

    console.print(f"wiki pages:     {report.wiki_page_count}")
    console.print(f"raw sources:    {report.raw_source_count}")
    if not report.index_exists:
        console.print("index:          not built yet — run `llmw rebuild`")
        return
    console.print(f"indexed pages:  {report.indexed_page_count}")
    console.print(f"broken links:   {report.broken_links_count}")
    console.print(f"orphan pages:   {report.orphan_pages_count}")
    console.print(f"dirty pages:    {report.dirty_pages_count}")
    console.print(f"last indexed:   {report.last_indexed}")
    open_reviews = _open_review_count(paths)
    if open_reviews:
        console.print(f"claim reviews:  {open_reviews} open (`llmw review`)", markup=False)


def _report_sync(label: str, stats, json: bool) -> None:
    if json:
        console.print(
            jsonlib.dumps(
                {
                    "files_scanned": stats.files_scanned,
                    "pages_indexed": stats.pages_indexed,
                    "pages_removed": stats.pages_removed,
                    "errors": stats.errors,
                },
                indent=2,
            )
        )
        return
    console.print(
        f"{label}: scanned {stats.files_scanned}, indexed {stats.pages_indexed}, "
        f"removed {stats.pages_removed}"
    )
    for path, message in stats.errors:
        _warn(f"{path}: {message}")


@app.command()
def rebuild(json: bool = typer.Option(False, "--json")) -> None:
    """Fully re-index wiki/**/*.md from scratch."""
    paths = _require_paths()
    try:
        stats = rebuild_index(paths)
    except ConfigError as exc:
        _err(exc)
        raise typer.Exit(code=1) from exc
    _report_sync("rebuild", stats, json)


@app.command()
def index(
    changed: bool = typer.Option(
        True, "--changed/--all", help="Only reindex files whose mtime and hash changed."
    ),
    json: bool = typer.Option(False, "--json"),
) -> None:
    """Incrementally re-index wiki/**/*.md (hash/mtime based)."""
    paths = _require_paths()
    try:
        stats = rebuild_index(paths) if not changed else index_changed(paths)
    except ConfigError as exc:
        _err(exc)
        raise typer.Exit(code=1) from exc
    _report_sync("index", stats, json)


@app.command()
def search(
    query: str = typer.Argument(...),
    limit: int = typer.Option(5, "--limit"),
    type: Optional[str] = typer.Option(None, "--type"),
    strict: bool = typer.Option(False, "--strict", help="Disable relaxed/any fallback tiers."),
    json: bool = typer.Option(False, "--json"),
) -> None:
    """Full-text search over wiki page title/summary/body.

    Runs strict AND matching first; if that finds nothing, relaxes to drop
    query terms that can't match any page, then finally falls back to OR
    matching across all terms. Pass --strict to disable the fallback tiers.
    """
    paths = _require_paths()
    try:
        response = search_pages(paths, query, limit=limit, type_filter=type, strict=strict)
    except IndexNotBuiltError as exc:
        _err(exc)
        raise typer.Exit(code=1) from exc

    mark_searched_for_env_session(paths)

    if json:
        _print_json(response.as_dict())
        return

    if not response.results:
        console.print(f'No results for "{query}".')
        return
    if response.mode != "strict":
        note = f"note: no exact match — {response.mode} search"
        if response.dropped_tokens:
            note += f" (ignored: {', '.join(response.dropped_tokens)})"
        console.print(note, style="dim")
    for i, r in enumerate(response.results, start=1):
        # A non-`active` status rides on the path line, not a line of its
        # own: the agent cannot read the path it is about to act on
        # without reading the flag. `active` is the overwhelming majority
        # and printing it would only train the reader to skip the field.
        flag = f" [{r.status}]" if r.status and r.status != "active" else ""
        # The pointer decides the word, not `status`. `--supersedes` always
        # writes both, but a hand-edited page can carry `superseded_by`
        # with `status` still `active`, which rendered as
        # `[active -> other.md]`. A contradiction like that is a content
        # problem for `llmw lint`, not something to spell out here.
        if r.superseded_by:
            flag = f" [superseded -> {r.superseded_by}]"
        console.print(f"{i}. {r.path}{flag}")
        # Pages stamp their era in the title by convention — "(v0.1.18)" —
        # and this surface used to drop it on the floor.
        if r.title:
            console.print(f"   title: {r.title}")
        console.print(f"   score: {r.score}")
        freshness = describe_freshness(r.updated, r.body_changed_at)
        if freshness:
            console.print(f"   updated: {freshness}")
        if r.summary:
            console.print(f"   summary: {r.summary}")
        if r.links:
            console.print(f"   links: {', '.join(f'[[{t}]]' for t in r.links[:5])}")


@app.command()
def read(
    target: str = typer.Argument(..., help="Path, title, or alias."),
    full: bool = typer.Option(False, "--full/--brief"),
    json: bool = typer.Option(False, "--json"),
) -> None:
    """Read a wiki page by path, title, alias, or filename/slug (brief by default)."""
    paths = _require_paths()
    try:
        result = read_page(paths, target, full=full)
    except PageNotFoundError as exc:
        _err(exc)
        raise typer.Exit(code=1) from exc

    if json:
        _print_json(result.as_dict())
        return

    if full:
        # Plain print, not console.print: rich soft-wraps long lines at
        # terminal width (falling back to 80 columns when piped), which
        # would inject newlines into the middle of the page's actual
        # content — corrupting any round-trip through `llmw edit --old`
        # or `llmw write --force`. Same reasoning as `_print_json`.
        print(result.full_text)
        return

    if result.frontmatter_error:
        _err(
            f"{result.path}: frontmatter does not parse ({result.frontmatter_error}). "
            f"Showing the body; run `llmw lint` for the full report."
        )
    console.print(f"title:     {result.title}")
    console.print(f"type:      {result.type}")
    console.print(f"status:    {result.status}")
    freshness = describe_freshness(result.updated, result.body_changed_at)
    if freshness:
        console.print(f"updated:   {freshness}")
    console.print(f"summary:   {result.summary}")
    if result.key_points:
        console.print("key points:")
        for kp in result.key_points:
            console.print(f"  - {kp}")
    if result.links:
        broken = sum(1 for l in result.links if l["broken"])
        console.print(f"links:     {len(result.links)} ({broken} broken)")
    if result.indexed:
        console.print(f"backlinks: {result.backlinks_count}")
    else:
        console.print("backlinks: unknown (run `llmw rebuild`)")
    if result.body_chars:
        # Without this the brief view looks like the whole page, and a
        # page whose frontmatter carries no summary reads as empty. Say
        # the body exists and how to get it, or the reader goes hunting
        # for the file on disk instead of asking llmw again.
        console.print(
            f"body:      {result.body_chars} chars not shown — "
            f'run `llmw read --full "{target}"`'
        )


@app.command()
def related(
    target: str = typer.Argument(...),
    limit: int = typer.Option(10, "--limit"),
    by: str = typer.Option(
        ",".join(DEFAULT_CATEGORIES), "--by", help="Comma-separated: links,tags,terms"
    ),
    json: bool = typer.Option(False, "--json"),
) -> None:
    """Deterministic related-page candidates (links/tags/terms), no model calls."""
    paths = _require_paths()
    categories = tuple(c.strip() for c in by.split(",") if c.strip())
    try:
        results = related_pages(paths, target, limit=limit, by=categories)
    except (IndexNotBuiltError, PageNotIndexedError) as exc:
        _err(exc)
        raise typer.Exit(code=1) from exc

    if json:
        _print_json([r.as_dict() for r in results])
        return

    if not results:
        console.print("No related pages found.")
        return
    for i, r in enumerate(results, start=1):
        console.print(f"{i}. {r.path}")
        console.print(f"   relation: {', '.join(r.reasons)}")
        console.print(f"   score: {r.score}")


def _resolve_or_exit(conn, target: str):
    row = find_page_row(conn, target)
    if row is None:
        _err(f'Page not found: "{target}"\nHint: Run `llmw search "{target}" --limit 5`.')
        raise typer.Exit(code=1)
    return row


@app.command()
def links(target: str = typer.Argument(...), json: bool = typer.Option(False, "--json")) -> None:
    """Outgoing links from a page, with broken status."""
    paths = _require_paths()
    conn = open_ro(paths)
    if conn is None:
        _err("Index not built yet. Run `llmw rebuild` first.")
        raise typer.Exit(code=1)
    try:
        row = _resolve_or_exit(conn, target)
        rows = query_outgoing_links(conn, row["id"])
        items = [
            {
                "target": r["target_title"] or r["target_raw"],
                "kind": r["kind"],
                "broken": not bool(r["exists_flag"]),
            }
            for r in rows
        ]
    finally:
        conn.close()

    if json:
        _print_json(items)
        return
    if not items:
        console.print("No outgoing links.")
        return
    for item in items:
        flag = " (broken)" if item["broken"] else ""
        console.print(f"[[{item['target']}]] ({item['kind']}){flag}")


@app.command()
def backlinks(
    target: str = typer.Argument(...), json: bool = typer.Option(False, "--json")
) -> None:
    """Incoming links to a page."""
    paths = _require_paths()
    conn = open_ro(paths)
    if conn is None:
        _err("Index not built yet. Run `llmw rebuild` first.")
        raise typer.Exit(code=1)
    try:
        row = _resolve_or_exit(conn, target)
        rows = query_backlinks(conn, row["id"])
        items = [{"source": r["source_path"], "title": r["source_title"]} for r in rows]
    finally:
        conn.close()

    if json:
        _print_json(items)
        return
    if not items:
        console.print("No backlinks.")
        return
    for item in items:
        console.print(f"{item['source']}  ({item['title']})")


def _open_review_count(paths) -> int:
    """Advisory count for lint/status; never fails the command."""
    try:
        from llmw.claims import open_findings

        return len(open_findings(paths))
    except Exception:  # noqa: BLE001
        return 0


@app.command()
def lint(
    brief: bool = typer.Option(False, "--brief"),
    json: bool = typer.Option(False, "--json"),
) -> None:
    """Report broken links, orphans, duplicate titles/aliases, missing
    frontmatter, and other deterministic wiki issues. Never auto-fixes."""
    paths = _require_paths()
    try:
        report = run_lint(paths)
    except (IndexNotBuiltError, ConfigError) as exc:
        _err(exc)
        raise typer.Exit(code=1) from exc

    if json:
        _print_json({**report.as_dict(), "open_claim_reviews": _open_review_count(paths)})
        raise typer.Exit(code=0 if report.is_clean() else 1)

    counts = report.counts()
    open_reviews = _open_review_count(paths)
    if brief:
        for name, count in counts.items():
            console.print(f"{name}: {count}")
        console.print(f"open_claim_reviews (advisory): {open_reviews}")
        raise typer.Exit(code=0 if report.is_clean() else 1)

    if open_reviews:
        console.print(f"open_claim_reviews (advisory) ({open_reviews}): `llmw review`", markup=False)

    for name, count in counts.items():
        if count == 0:
            continue
        label = f"{name} (advisory)" if name == "pages_without_summary" else name
        console.print(f"{label} ({count})", style="bold")
        items = getattr(report, name)
        entries = items.items() if isinstance(items, dict) else enumerate(items)
        for _, value in list(entries)[:10]:
            console.print(f"  - {value}")
    if report.is_clean():
        console.print("No blocking issues found." if report.pages_without_summary else "No issues found.")
    raise typer.Exit(code=0 if report.is_clean() else 1)


@app.command()
def health(brief: bool = typer.Option(False, "--brief")) -> None:
    """System-level checks: config, index db, schema version, directories, locks."""
    paths = _require_paths()
    report = check_health(paths)

    if brief:
        console.print("healthy" if report.is_healthy() else "unhealthy")
        raise typer.Exit(code=0 if report.is_healthy() else 1)

    for name, ok in report.checks.items():
        mark = "OK" if ok else "FAIL"
        detail = f" — {report.details[name]}" if name in report.details else ""
        console.print(f"[{mark}] {name}{detail}")
    raise typer.Exit(code=0 if report.is_healthy() else 1)


graph_app = typer.Typer(help="Build/export the wiki link graph.")
app.add_typer(graph_app, name="graph")


@graph_app.command("build")
def graph_build(json: bool = typer.Option(False, "--json")) -> None:
    """Regenerate .llmw/graph.json."""
    paths = _require_paths()
    try:
        graph = write_graph_json(paths)
    except IndexNotBuiltError as exc:
        _err(exc)
        raise typer.Exit(code=1) from exc
    if json:
        _print_json(graph)
    else:
        console.print(
            f"graph: {len(graph['nodes'])} nodes, {len(graph['edges'])} edges "
            f"-> {paths.graph_json}"
        )


@graph_app.command("export")
def graph_export(
    format: str = typer.Option("json", "--format", help="json | html | both"),
) -> None:
    """Write graph.json and/or graph.html."""
    paths = _require_paths()
    try:
        graph = build_graph(paths)
    except IndexNotBuiltError as exc:
        _err(exc)
        raise typer.Exit(code=1) from exc

    if format in ("json", "both"):
        write_graph_json(paths, graph)
        console.print(f"wrote {paths.graph_json}")
    if format in ("html", "both"):
        write_graph_html(paths, graph)
        console.print(f"wrote {paths.graph_html}")
    if format not in ("json", "html", "both"):
        _err(f"unknown --format {format!r}")
        raise typer.Exit(code=1)


WRITE_EXAMPLE = 'cat file.md | llmw write --reason "save page" --stdin "wiki/my-page.md"'


class WriteCommand(TyperCommand):
    def parse_args(self, ctx, args):
        try:
            return super().parse_args(ctx, args)
        except UsageError:
            err_console.print(f"Example: {WRITE_EXAMPLE}", soft_wrap=True)
            raise


def _read_stdin_content(stdin: bool, *, auto: bool = False) -> str:
    if not stdin and not (auto and not sys.stdin.isatty()):
        _err("Provide content via `--stdin` (pipe it in).")
        if auto:
            err_console.print(f"Example: {WRITE_EXAMPLE}", soft_wrap=True)
        raise typer.Exit(code=1)
    return sys.stdin.read()


@app.command(cls=WriteCommand)
def write(
    path: str = typer.Argument(...),
    reason: str = typer.Option(..., "--reason"),
    stdin: bool = typer.Option(False, "--stdin", help="Read page content from stdin (pipes are detected automatically)."),
    force: bool = typer.Option(False, "--force", help="Overwrite an existing page."),
    supersedes: Optional[str] = typer.Option(
        None,
        "--supersedes",
        help="Path of an earlier page this one replaces: marks it superseded in the same write.",
    ),
) -> None:
    """Create a new wiki page from stdin, or fully replace one with --force.
    Pipes are detected automatically. Extensionless paths gain .md.
    Missing title/type/status and new-page created are filled; updated is
    stamped today on every write.
    For an existing page, prefer `edit` (small exact-text change) or
    `patch` (structural diff) over --force unless most of the page is
    actually changing.

    Pass --supersedes when this page overturns an earlier decision: the
    replaced page is marked `status: superseded` with a pointer here, in
    the same write, so search stops returning it as current."""
    paths = _require_paths()
    content = _read_stdin_content(stdin, auto=True)
    try:
        fs_path = do_write(
            paths,
            path,
            content,
            reason=reason,
            force=force,
            supersedes=supersedes,
            on_notice=_notice,
        )
    except (
        ReasonRequiredError,
        PathNotAllowedError,
        FileExistsConflictError,
        InvalidFrontmatterError,
        SupersedeTargetError,
        ConfigError,
        LockedError,
    ) as exc:
        _err(exc)
        err_console.print(f"Example: {WRITE_EXAMPLE}", soft_wrap=True)
        raise typer.Exit(code=1) from exc
    clear_dirty_for_env_session(paths)
    console.print(f"wrote {paths.rel(fs_path)}")
    if supersedes:
        console.print(f"superseded {supersedes}")


@app.command()
def patch(
    path: str = typer.Argument(...),
    reason: str = typer.Option(..., "--reason"),
    stdin: bool = typer.Option(False, "--stdin", help="Read a unified diff from stdin."),
) -> None:
    """Apply a unified diff to an existing wiki page. Backs up first; rolls
    back (leaves the original untouched) if the patch fails to apply."""
    paths = _require_paths()
    diff_text = _read_stdin_content(stdin)
    try:
        fs_path = do_patch(paths, path, diff_text, reason=reason, on_notice=_notice)
    except (
        ReasonRequiredError,
        PathNotAllowedError,
        FileNotFoundForPatchError,
        PatchApplyError,
        InvalidFrontmatterError,
        ConfigError,
        LockedError,
    ) as exc:
        _err(exc)
        raise typer.Exit(code=1) from exc
    clear_dirty_for_env_session(paths)
    console.print(f"patched {paths.rel(fs_path)}")


@app.command()
def edit(
    path: str = typer.Argument(...),
    old: str = typer.Option(..., "--old", help="Exact existing text to replace."),
    new: str = typer.Option(..., "--new", help="Replacement text."),
    reason: str = typer.Option(..., "--reason"),
    all: bool = typer.Option(
        False, "--all", help="Replace every occurrence instead of requiring a unique match."
    ),
) -> None:
    """Exact-string replace in an existing wiki page — the same old/new
    semantics as a native Edit tool, but through llmw's safety gate
    (reason log, frontmatter validation, backup)."""
    paths = _require_paths()
    try:
        fs_path = do_edit(
            paths, path, old, new, reason=reason, replace_all=all, on_notice=_notice
        )
    except (
        ReasonRequiredError,
        PathNotAllowedError,
        FileNotFoundForPatchError,
        OldStringNotFoundError,
        OldStringNotUniqueError,
        InvalidFrontmatterError,
        ConfigError,
        LockedError,
    ) as exc:
        _err(exc)
        raise typer.Exit(code=1) from exc
    clear_dirty_for_env_session(paths)
    console.print(f"edited {paths.rel(fs_path)}")


@app.command()
def archive(
    path: str = typer.Argument(...),
    reason: str = typer.Option(..., "--reason"),
    tombstone: Optional[bool] = typer.Option(
        None, "--tombstone/--no-tombstone", help="Leave a stub at the original path (default: off; configurable)."
    ),
) -> None:
    """Move a page to wiki/archived/YYYY/MM/, stamp archive frontmatter, log the change."""
    paths = _require_paths()
    try:
        dest = do_archive(paths, path, reason=reason, tombstone=tombstone)
    except (
        ReasonRequiredError,
        PathNotAllowedError,
        PageNotFoundForArchiveError,
        LockedError,
        ConfigError,
    ) as exc:
        _err(exc)
        raise typer.Exit(code=1) from exc
    clear_dirty_for_env_session(paths)
    console.print(f"archived to {paths.rel(dest)}")


@app.command()
def ingest(source: str = typer.Argument(..., help="Path under raw/ to register.")) -> None:
    """Register a raw/ source as a wiki/sources/<slug>.md draft (.md/.txt only in MVP)."""
    paths = _require_paths()
    try:
        dest = ingest_source(paths, source)
    except (
        SourceNotFoundError,
        SourceNotInRawError,
        UnsupportedSourceTypeError,
        SourceAlreadyIngestedError,
        InvalidFrontmatterError,
        LockedError,
    ) as exc:
        _err(exc)
        raise typer.Exit(code=1) from exc
    console.print(f"ingested -> {paths.rel(dest)}")


review_app = typer.Typer(
    help="Claim review: lines a write may have made stale or duplicated.",
    invoke_without_command=True,
)
app.add_typer(review_app, name="review")


@review_app.callback()
def review_list(
    ctx: typer.Context,
    json: bool = typer.Option(False, "--json"),
) -> None:
    """List open findings (closing any whose line is already gone)."""
    if ctx.invoked_subcommand is not None:
        return
    from dataclasses import asdict

    from llmw.claims import open_findings

    paths = _require_paths()
    findings = open_findings(paths)
    if json:
        _print_json([asdict(f) for f in findings])
        return
    if not findings:
        console.print("No open claim reviews.")
        return
    for f in findings:
        console.print(
            f"[{f.id[:8]}] {f.kind} {f.target}:{f.target_lineno} | {f.target_text}",
            markup=False,
            soft_wrap=True,
        )
    console.print(
        "Fix the line (closes itself), or "
        "`llmw review resolve <id> --action superseded|kept --note ...`.",
        markup=False,
    )


@review_app.command("resolve")
def review_resolve(
    finding_ids: list[str] = typer.Argument(..., help="One or more finding ids."),
    action: str = typer.Option(..., "--action", help="fixed | superseded | kept"),
    note: Optional[str] = typer.Option(None, "--note", help="Required for kept."),
) -> None:
    """Close findings. Code checks the evidence for each: fixed = the line
    is gone; superseded = a link to the new page and a marker near the line;
    kept = a reason in --note, one id per call (one reason stretched over
    several lines is how a real conflict gets waved through). fixed and
    superseded accept several ids, since each is checked on its own."""
    from llmw.claims import ResolveError, resolve

    if action == "kept" and len(finding_ids) > 1:
        _err("kept takes one id per call, each with its own --note")
        raise typer.Exit(code=1)
    paths = _require_paths()
    failed = False
    for finding_id in finding_ids:
        try:
            finding = resolve(paths, finding_id, action, note)
        except ResolveError as exc:
            _err(f"{finding_id}: {exc}")
            failed = True
            continue
        console.print(f"{finding.id} {finding.status}", markup=False)
    if failed:
        raise typer.Exit(code=1)


hook_app = typer.Typer(help="Internal hook entry points wired into plugin/hooks/hooks.json.")
app.add_typer(hook_app, name="hook", hidden=True)


@hook_app.command("pretooluse")
def hook_pretooluse() -> None:
    """PreToolUse hook: reads a tool-call payload from stdin, prints a
    hookSpecificOutput deny/ask decision to stdout if llmw has an opinion,
    otherwise prints nothing. Always exits 0 — a hook must never crash or
    block a tool call outside a real llmw project's wiki/raw."""
    run_event("pretooluse")


@hook_app.command("session-start")
def hook_session_start() -> None:
    """SessionStart hook: reads the session payload from stdin and prints a
    short plain-text note (added as context) — wiki status when cwd is
    inside an llmw project, otherwise a one-line hint to run `llmw init`."""
    run_event("session-start")


@hook_app.command("userpromptsubmit")
def hook_userpromptsubmit() -> None:
    """UserPromptSubmit hook: reads the prompt payload from stdin and, for
    any non-trivial prompt inside a real llmw project, prints a short
    reminder (added as context) to search the wiki before starting work.
    Does not keyword-match the prompt against wiki content; skips trivially
    short prompts and slash commands. Always exits 0."""
    run_event("userpromptsubmit")


@hook_app.command("stop")
def hook_stop() -> None:
    """Stop hook: reads the turn payload from stdin and, if source files
    changed this session without a corresponding `llmw write`/`edit`/
    `patch`/`archive` call since, prints a block decision reminding the
    agent to update the wiki (relies on Claude Code's `stop_hook_active`
    to fire at most once per turn). Always exits 0 — a hook must never
    crash a turn."""
    run_event("stop")


@hook_app.command("codex-pretooluse")
def hook_codex_pretooluse() -> None:
    """Codex PreToolUse hook: same idea as `pretooluse`, ported to Codex's
    tool surface (`apply_patch` for source edits, the `mcp__llm-wiki__
    llmw_search`/`llmw_write` MCP tools in place of a `llmw` CLI shelled
    out via Bash). Always exits 0 — a hook must never crash a tool call."""
    run_event("codex-pretooluse")


@hook_app.command("codex-stop")
def hook_codex_stop() -> None:
    """Codex Stop hook: same idea as `stop`, ported to Codex's payload
    shape (same `session_id`/`cwd`/`stop_hook_active` fields). Always
    exits 0 — a hook must never crash a turn."""
    run_event("codex-stop")


if __name__ == "__main__":
    app()
