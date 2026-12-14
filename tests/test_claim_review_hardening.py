"""Claim review must not be satisfiable without the comparison, and must not
close a finding on anything but evidence.

Each test here reproduces a hole found in review of the first version:
a read failure taken as "the line is gone", a duplicate judged by one line,
a new fact silenced by an old finding, a supersede marker pointing at the
wrong page, Codex never seeing the check, and records trusted blindly.
All page content is synthetic.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from llmw.bootstrap import init_project
from llmw.claims import (
    ResolveError,
    ReviewConfig,
    _body_lines,
    _Tokens,
    open_findings,
    resolve,
)
from llmw.codex_hook import evaluate_codex_pretooluse, evaluate_codex_stop
from llmw.hook import WIKI_MCP_MUTATE_TOOLS
from llmw.indexer import rebuild
from llmw.writer import edit_page, write_page

SESSION = "claim-hardening"
OLD = "wiki/projects/demo_x/decisions/old.md"
NEW = "wiki/projects/demo_x/decisions/new.md"
STATE = "wiki/projects/demo_x/components/board.md"
LOOKALIKE = "wiki/projects/demoXx/components/board.md"


def _fm(title: str, tags: list[str]) -> str:
    tag_lines = "".join(f"  - {t}\n" for t in tags)
    return (
        f"---\ntitle: {title}\ntype: decision\nstatus: active\n"
        f"created: 2026-03-01\nupdated: 2026-03-01\nsummary: {title}.\n"
        f"tags:\n{tag_lines}---\n\n# {title}\n\n"
    )


OLD_BODY = "- The board still runs the old build (48210 bytes), unchanged.\n"
NEW_BODY = "See [[old]].\n\n- Rebuilt the board app: now 50980 bytes on the board.\n"


def _page(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


@pytest.fixture
def project(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", SESSION)
    paths = init_project(tmp_path)
    _page(tmp_path, OLD, _fm("Old", ["board", "firmware"]) + OLD_BODY)
    rebuild(paths)
    return paths


def _write_new(paths, body: str = NEW_BODY) -> None:
    write_page(paths, NEW, _fm("New", ["board", "firmware"]) + body, reason="t")


def _conflict(paths):
    found = [f for f in open_findings(paths) if f.kind == "conflict"]
    assert len(found) == 1, found
    return found[0]


# --- H1: unreadable is not "fixed" --------------------------------------------


def test_an_unreadable_page_never_closes_a_finding(project, monkeypatch) -> None:
    _write_new(project)
    finding = _conflict(project)
    real = Path.read_text

    def locked(self, *a, **k):
        if self.name == "old.md":
            raise PermissionError("locked by another process")
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", locked)
    with pytest.raises(ResolveError, match="cannot read"):
        resolve(project, finding.id, "fixed")
    assert [f.id for f in open_findings(project)] == [finding.id]
    monkeypatch.setattr(Path, "read_text", real)
    record = json.loads((project.llmw_dir / "reviews" / f"{finding.id}.json").read_text("utf-8"))
    assert record["status"] == "open"


def test_a_page_removed_from_disk_and_index_closes_its_finding(project, tmp_path) -> None:
    _write_new(project)
    finding = _conflict(project)
    (tmp_path / OLD).unlink()
    rebuild(project)
    assert open_findings(project) == []
    record = json.loads((project.llmw_dir / "reviews" / f"{finding.id}.json").read_text("utf-8"))
    assert record["status"] == "fixed"


# --- H2: duplicates are judged on all shared facts -----------------------------


def test_a_duplicate_stays_open_until_too_few_shared_facts_remain(project, tmp_path) -> None:
    _page(
        tmp_path, STATE,
        _fm("Board", ["hw"]) + "- size 50980\n- program 7.3.0.7\n- serial 50123\n",
    )
    rebuild(project)
    _write_new(project, body="- now 50980 bytes, program 7.3.0.7, serial 50123\n")
    dup = [f for f in open_findings(project) if f.kind == "duplicate"]
    assert len(dup) == 1
    edit_page(project, STATE, "- size 50980\n", "", reason="move one")
    assert [f.id for f in open_findings(project) if f.kind == "duplicate"] == [dup[0].id]
    edit_page(project, STATE, "- program 7.3.0.7\n", "", reason="move two")
    assert [f for f in open_findings(project) if f.kind == "duplicate"] == []


def test_a_longer_number_containing_the_token_is_not_a_duplicate(project, tmp_path) -> None:
    _page(tmp_path, STATE, _fm("Board", ["hw"]) + "- X509800 and 17.3.0.71\n")
    rebuild(project)
    _write_new(project, body="- now 50980 bytes, program 7.3.0.7\n")
    assert [f for f in open_findings(project) if f.kind == "duplicate"] == []


def test_project_scope_is_an_exact_prefix(project, tmp_path) -> None:
    # `_` is a LIKE wildcard; "demo_x" must not reach "demoXx".
    _page(tmp_path, LOOKALIKE, _fm("Board", ["hw"]) + "- 50980 bytes, 7.3.0.7\n")
    rebuild(project)
    _write_new(project, body="- now 50980 bytes, program 7.3.0.7\n")
    assert [f for f in open_findings(project) if f.kind == "duplicate"] == []


# --- H3: a new fact is a new question ------------------------------------------


def test_a_later_different_value_raises_a_new_finding_after_kept(project) -> None:
    _write_new(project)
    first = _conflict(project)
    resolve(project, first.id, "kept", note="both values were true on their dates")
    write_page(
        project, NEW,
        _fm("New", ["board", "firmware"]) + NEW_BODY.replace("50980", "53990"),
        reason="t", force=True,
    )
    again = _conflict(project)
    assert again.id != first.id


# --- H4: evidence that does not prove the comparison is refused ------------------


@pytest.mark.parametrize(
    "addition",
    [
        " Superseded: see [[other]].",  # link to the wrong page
        " See [[new]].",  # link, no marker
        " Superseded.",  # marker, no link
    ],
)
def test_superseded_needs_the_right_link_and_a_marker(project, addition) -> None:
    _write_new(project)
    finding = _conflict(project)
    edit_page(project, OLD, "unchanged.", "unchanged." + addition, reason="mark")
    with pytest.raises(ResolveError):
        resolve(project, finding.id, "superseded")


def test_a_marker_and_link_inside_code_do_not_count(project) -> None:
    _write_new(project)
    finding = _conflict(project)
    edit_page(
        project, OLD, "unchanged.\n",
        "unchanged.\n\n```\nSuperseded: see [[new]]\n```\n", reason="code",
    )
    with pytest.raises(ResolveError):
        resolve(project, finding.id, "superseded")


def test_superseded_with_the_right_link_passes(project) -> None:
    _write_new(project)
    finding = _conflict(project)
    edit_page(project, OLD, "unchanged.", "unchanged. Superseded: see [[new]].", reason="mark")
    assert resolve(project, finding.id[:8], "superseded").status == "superseded"


def test_kept_refuses_a_note_with_no_words(project) -> None:
    _write_new(project)
    finding = _conflict(project)
    with pytest.raises(ResolveError):
        resolve(project, finding.id, "kept", note="..........")
    with pytest.raises(ResolveError):
        resolve(project, finding.id, "kept", note="aaaaaaaaaaaa")


def test_restyling_the_line_is_not_a_fix(project, tmp_path) -> None:
    _write_new(project)
    finding = _conflict(project)
    page = tmp_path / OLD
    page.write_text(
        page.read_text(encoding="utf-8").replace(
            "- The board still runs the old build (48210 bytes), unchanged.",
            "* The *board* still runs the old build\n  (48210 bytes), unchanged!",
        ),
        encoding="utf-8",
    )
    with pytest.raises(ResolveError, match="still says"):
        resolve(project, finding.id, "fixed")


# --- H5: Codex sees the check too ---------------------------------------------


def test_codex_stop_blocks_once_for_findings_from_its_mcp_writes(project, monkeypatch) -> None:
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")  # the MCP server process has none
    codex = "codex-session-1"
    tool = sorted(WIKI_MCP_MUTATE_TOOLS)[0]
    base = {"session_id": codex, "cwd": str(project.project_root)}
    evaluate_codex_pretooluse({**base, "tool_name": tool, "tool_input": {}})
    _write_new(project)
    first = evaluate_codex_stop(base)
    assert first and first["decision"] == "block" and "claim review" in first["reason"]
    assert evaluate_codex_stop(base) is None
    assert evaluate_codex_stop({**base, "stop_hook_active": True}) is None
    # Another session that never wrote is not blocked by these.
    assert evaluate_codex_stop({**base, "session_id": "codex-other"}) is None


# --- H6 / M1 / M8: records are validated --------------------------------------


def test_tampered_or_foreign_records_are_ignored(project) -> None:
    _write_new(project)
    folder = project.llmw_dir / "reviews"
    good = _conflict(project)
    record = json.loads((folder / f"{good.id}.json").read_text("utf-8"))
    bad = {**record, "id": "0123456789abcdef", "target": "../../outside.md"}
    (folder / "0123456789abcdef.json").write_text(json.dumps(bad), encoding="utf-8")
    (folder / f"{good.id} (conflicted copy).json").write_text(json.dumps(record), encoding="utf-8")
    (folder / "ffffffffffffffff.json").write_text("[1, 2]", encoding="utf-8")
    assert [f.id for f in open_findings(project)] == [good.id]
    assert len(good.id) == 16


# --- M3 / M4: tokens and fences ------------------------------------------------


def test_token_edges() -> None:
    tokens = _Tokens(ReviewConfig())
    assert tokens("50980, build") == ["50980"]
    assert tokens("50980, 48210") == ["50980", "48210"]
    assert tokens("Q50231A") == []
    assert tokens("58,302,114") == []


def test_a_tilde_fence_holding_backticks_hides_only_its_own_body() -> None:
    text = "---\ntitle: x\n---\nbefore 11111\n~~~~\n```\ninside 22222\n~~~~\nafter 33333\n"
    lines = [line for _, line in _body_lines(text)]
    assert any("11111" in l for l in lines)
    assert any("33333" in l for l in lines)
    assert not any("22222" in l for l in lines)


def test_a_custom_pattern_with_groups_still_works(project) -> None:
    config = project.config_path
    config.write_text(
        config.read_text(encoding="utf-8")
        + "\n[review]\ntoken_patterns = ['(\\d+)\\.(\\d+)\\.(\\d+)', '(?<![\\d.A-Za-z])\\d{4,}(?!\\d)']\n",
        encoding="utf-8",
    )
    _write_new(project)
    assert _conflict(project).target_token == "48210"


def test_only_old_fixed_records_are_pruned(project) -> None:
    _write_new(project)
    finding = _conflict(project)
    folder = project.llmw_dir / "reviews"
    old = json.loads((folder / f"{finding.id}.json").read_text("utf-8"))
    records = {
        "a" * 16: {"status": "fixed", "resolved": "2020-01-01"},  # pruned
        "c" * 16: {"status": "kept", "resolved": "2020-01-01"},  # stays: line still there
        "d" * 16: {"status": "superseded", "resolved": "2020-01-01"},
        "b" * 16: {"created": "2020-01-01"},  # open, never pruned
    }
    for rid, extra in records.items():
        (folder / f"{rid}.json").write_text(json.dumps({**old, "id": rid, **extra}), encoding="utf-8")
    write_page(project, NEW, _fm("New", ["board", "firmware"]) + NEW_BODY + "- 12345 more\n", reason="t", force=True)
    assert not (folder / f"{'a' * 16}.json").exists()
    for rid in ("b", "c", "d"):
        assert (folder / f"{rid * 16}.json").exists()


def test_two_siblings_in_one_window_are_two_findings(project, tmp_path) -> None:
    _page(tmp_path, OLD, _fm("Old", ["board", "firmware"])
          + "- The board app is 48210 bytes, build 7.3.0.2, unchanged.\n")
    rebuild(project)
    _write_new(project, "See [[old]].\n\n- Rebuilt the board app: 50980 bytes, build 7.3.0.7.\n")
    tokens = sorted(f.target_token for f in open_findings(project) if f.kind == "conflict")
    assert tokens == ["48210", "7.3.0.2"]


def test_gluing_the_unit_to_the_old_value_is_not_a_fix(project) -> None:
    _write_new(project)
    finding = _conflict(project)
    edit_page(project, OLD, "48210 bytes", "48210bytes", reason="restyle")
    assert [f.id for f in open_findings(project)] == [finding.id]


def test_a_marker_far_down_the_next_line_does_not_count(project) -> None:
    _write_new(project)
    finding = _conflict(project)
    filler = "unrelated words " * 20
    edit_page(project, OLD, "unchanged.\n", f"unchanged.\n{filler}Superseded: see [[new]].\n", reason="far")
    with pytest.raises(ResolveError):
        resolve(project, finding.id, "superseded")


def test_mcp_resolve_refuses_an_empty_id_list(project) -> None:
    from llmw.mcp_server import llmw_review_resolve

    out = llmw_review_resolve([], "kept", note="a real reason here", root=str(project.root))
    assert out["results"] == [] and "at least one" in out["error"]
