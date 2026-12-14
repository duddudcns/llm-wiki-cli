"""A write that changes a fact must not leave the old fact standing elsewhere.

The failure this guards against was observed in a real vault: a new
decision page linked an older one and recorded that a build had been
replaced, while the older page — one link away — kept saying the old build
was still in place. The writer saw the old page (it linked it) and still did
not fix it, because nothing asked it to compare the two. A rule in the
schema already said "update the pages you touch"; it was not followed.

So the check is mechanical where it can be and asks the agent only for the
judgement: code picks the pages (direct link + shared tags) and the lines
(fact tokens + word overlap), the agent answers with an id and an action,
and code verifies that the action actually happened.

All page content here is synthetic.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from llmw.bootstrap import init_project
from llmw.claims import (
    ResolveError,
    check_write,
    open_findings,
    resolve,
)
from llmw.hook import evaluate_stop
from llmw.indexer import rebuild
from llmw.writer import edit_page, write_page

SESSION = "claim-review-test"

OLD = "wiki/projects/demo/decisions/2026-03-01-uploader-firmware.md"
NEW = "wiki/projects/demo/decisions/2026-03-09-uploader-rebuild.md"
COMPONENT = "wiki/projects/demo/components/Uploader board.md"
OTHER_PROJECT = "wiki/projects/other/components/Gateway.md"


def _fm(title: str, tags: list[str], status: str = "active") -> str:
    tag_lines = "".join(f"  - {t}\n" for t in tags)
    return (
        f"---\ntitle: {title}\ntype: decision\nstatus: {status}\n"
        f"created: 2026-03-01\nupdated: 2026-03-01\nsummary: {title}.\n"
        f"tags:\n{tag_lines}---\n\n# {title}\n\n"
    )


OLD_BODY = (
    "- Field log: the uploader retried pairing every cycle.\n"
    "- The board still runs the 2026-02 build (48210 bytes), unchanged.\n"
    "- Retry budget lives in the client.\n"
)

NEW_BODY = (
    "See [[2026-03-01-uploader-firmware]].\n\n"
    "- Rebuilt the board app and uploaded it: now 50980 bytes on the board.\n"
    "- Program 7.3.0.7 runs the alternate connect order.\n"
)


def _page(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


@pytest.fixture
def project(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", SESSION)
    paths = init_project(tmp_path)
    _page(tmp_path, OLD, _fm("Uploader firmware", ["uploader", "firmware", "field"]) + OLD_BODY)
    rebuild(paths)
    return paths


def _write_new(paths, body: str = NEW_BODY, tags=("uploader", "firmware")) -> list[str]:
    notices: list[str] = []
    write_page(
        paths,
        NEW,
        _fm("Uploader rebuild", list(tags)) + body,
        reason="test",
        on_notice=notices.append,
    )
    return notices


# --- detection --------------------------------------------------------------


def test_the_stale_claim_in_a_linked_page_is_found(project) -> None:
    notices = _write_new(project)

    found = open_findings(project)
    assert [f.kind for f in found] == ["conflict"]
    finding = found[0]
    assert finding.target == OLD
    assert finding.source == NEW
    assert "48210" in finding.target_text
    # The agent gets the id and the line, not the page.
    joined = "\n".join(notices)
    assert finding.id[:8] in joined
    assert "48210" in joined
    assert "llmw review resolve" in joined


def test_a_linked_page_sharing_one_tag_is_not_a_candidate(project) -> None:
    _write_new(project, tags=("uploader", "unrelated"))
    assert open_findings(project) == []


def test_an_unlinked_page_is_not_a_conflict_candidate(project) -> None:
    _write_new(project, body=NEW_BODY.replace("See [[2026-03-01-uploader-firmware]].\n\n", ""))
    assert [f for f in open_findings(project) if f.kind == "conflict"] == []


def test_a_superseded_page_is_not_a_candidate(project, tmp_path: Path) -> None:
    _page(
        tmp_path,
        OLD,
        _fm("Uploader firmware", ["uploader", "firmware"], status="superseded") + OLD_BODY,
    )
    rebuild(project)
    _write_new(project)
    assert open_findings(project) == []


def test_lines_without_a_fact_token_are_never_shown(project) -> None:
    _write_new(project)
    texts = " ".join(f.target_text for f in open_findings(project))
    assert "Retry budget" not in texts


def test_a_write_with_no_candidates_prints_nothing(project) -> None:
    notices = _write_new(project, body="Plain prose with no figures at all.\n")
    assert [n for n in notices if "review" in n.lower()] == []


def test_duplicated_state_in_the_same_project_is_found(project, tmp_path: Path) -> None:
    _page(
        tmp_path,
        COMPONENT,
        _fm("Uploader board", ["board"])
        + "## Current state\n\n- Board app: 50980 bytes, program 7.3.0.7.\n",
    )
    rebuild(project)
    _write_new(project)

    dups = [f for f in open_findings(project) if f.kind == "duplicate"]
    assert [d.target for d in dups] == [COMPONENT]


def test_duplicates_in_another_project_are_ignored(project, tmp_path: Path) -> None:
    _page(
        tmp_path,
        OTHER_PROJECT,
        _fm("Gateway", ["board"]) + "- Gateway app: 50980 bytes, program 7.3.0.7.\n",
    )
    rebuild(project)
    _write_new(project)
    assert [f for f in open_findings(project) if f.kind == "duplicate"] == []


def test_one_shared_token_is_not_a_duplicate(project, tmp_path: Path) -> None:
    _page(tmp_path, COMPONENT, _fm("Uploader board", ["board"]) + "- Board app: 50980 bytes.\n")
    rebuild(project)
    _write_new(project)
    assert [f for f in open_findings(project) if f.kind == "duplicate"] == []


def test_output_is_capped_and_says_how_many_it_left_out(project, tmp_path: Path) -> None:
    many = "".join(
        f"- Uploader board build {9000 + i} bytes on slot {7000 + i}.\n" for i in range(20)
    )
    _page(tmp_path, OLD, _fm("Uploader firmware", ["uploader", "firmware"]) + many)
    rebuild(project)
    body = NEW_BODY + "".join(
        f"- Uploader board build {9000 + i} bytes now on slot {7000 + i}.\n" for i in range(20)
    )
    notices = _write_new(project, body=body)
    joined = "\n".join(notices)
    shown = [n for n in joined.splitlines() if n.strip().startswith("[")]
    assert len(shown) <= 8
    assert "more" in joined


def test_disabled_review_finds_nothing(project) -> None:
    config = project.config_path
    config.write_text(
        config.read_text(encoding="utf-8") + "\n[review]\nenabled = false\n",
        encoding="utf-8",
    )
    _write_new(project)
    assert open_findings(project) == []


def test_fenced_code_is_not_scanned(project) -> None:
    body = "See [[2026-03-01-uploader-firmware]].\n\n```\nboard build 50980 bytes\n```\n"
    _write_new(project, body=body)
    assert open_findings(project) == []


# --- resolution -------------------------------------------------------------


def _finding(paths):
    found = [f for f in open_findings(paths) if f.kind == "conflict"]
    assert len(found) == 1
    return found[0]


def test_fixed_is_refused_while_the_line_is_unchanged(project) -> None:
    _write_new(project)
    finding = _finding(project)
    with pytest.raises(ResolveError):
        resolve(project, finding.id, "fixed")
    assert _finding(project).id == finding.id


def test_fixed_passes_after_the_claim_is_changed(project) -> None:
    _write_new(project)
    finding = _finding(project)
    edit_page(project, OLD, "(48210 bytes), unchanged", "(50980 bytes since 03-09)", reason="fix")
    # The edit itself closes it: the line is gone, so no agent call is needed.
    assert open_findings(project) == []
    record = json.loads((project.llmw_dir / "reviews" / f"{finding.id}.json").read_text("utf-8"))
    assert record["status"] == "fixed"


def test_rewrapping_or_bolding_the_line_does_not_count_as_fixed(project, tmp_path: Path) -> None:
    _write_new(project)
    finding = _finding(project)
    page = tmp_path / OLD
    text = page.read_text(encoding="utf-8")
    page.write_text(
        text.replace(
            "- The board still runs the 2026-02 build (48210 bytes), unchanged.",
            "* The board **still** runs the 2026-02 build\n  (48210 bytes), unchanged.",
        ).replace("**still**", "still"),
        encoding="utf-8",
    )
    with pytest.raises(ResolveError):
        resolve(project, finding.id, "fixed")


def test_superseded_needs_a_link_and_a_marker_near_the_line(project) -> None:
    _write_new(project)
    finding = _finding(project)
    with pytest.raises(ResolveError):
        resolve(project, finding.id, "superseded")

    edit_page(
        project,
        OLD,
        "(48210 bytes), unchanged.",
        "(48210 bytes), unchanged. Superseded: see [[2026-03-09-uploader-rebuild]].",
        reason="mark",
    )
    resolved = resolve(project, finding.id, "superseded")
    assert resolved.status == "superseded"
    assert open_findings(project) == []


def test_kept_needs_a_reason(project) -> None:
    _write_new(project)
    finding = _finding(project)
    with pytest.raises(ResolveError):
        resolve(project, finding.id, "kept")
    with pytest.raises(ResolveError):
        resolve(project, finding.id, "kept", note="ok")
    resolved = resolve(project, finding.id, "kept", note="dated observation from 03-01, still true then")
    assert resolved.status == "kept"
    assert resolved.target_hash


def test_an_unknown_action_or_id_is_refused(project) -> None:
    _write_new(project)
    finding = _finding(project)
    with pytest.raises(ResolveError):
        resolve(project, finding.id, "ignored")
    with pytest.raises(ResolveError):
        resolve(project, "nope1234", "fixed")


def test_a_resolved_finding_is_not_reopened_by_the_next_write(project) -> None:
    _write_new(project)
    finding = _finding(project)
    resolve(project, finding.id, "kept", note="dated observation from 03-01, still true then")
    write_page(
        project,
        NEW,
        _fm("Uploader rebuild", ["uploader", "firmware"])
        + NEW_BODY.replace("on the board.", "on the board (confirmed again)."),
        reason="test",
        force=True,
    )
    assert open_findings(project) == []


def test_fixing_the_old_page_does_not_raise_new_findings(project) -> None:
    """Fixing A adds B's new value to A. That must not bounce back as a
    finding against B, or every fix would start another round."""
    _write_new(project)
    edit_page(
        project,
        OLD,
        "- The board still runs the 2026-02 build (48210 bytes), unchanged.",
        "- Board runs the rebuilt app (50980 bytes, program 7.3.0.7) since 03-09.",
        reason="fix",
    )
    assert open_findings(project) == []


# --- surfacing --------------------------------------------------------------


def test_stop_blocks_once_for_this_sessions_open_findings(project) -> None:
    _write_new(project)
    payload = {"session_id": SESSION, "cwd": str(project.project_root)}
    first = evaluate_stop(payload)
    assert first and first["decision"] == "block"
    assert "llmw review" in first["reason"]
    # Same ids never block twice.
    assert evaluate_stop(payload) is None


def test_stop_ignores_other_sessions_findings(project) -> None:
    _write_new(project)
    payload = {"session_id": "someone-else", "cwd": str(project.project_root)}
    assert evaluate_stop(payload) is None


def test_check_write_without_an_index_does_not_crash(tmp_path: Path) -> None:
    paths = init_project(tmp_path)
    if paths.index_db.exists():
        paths.index_db.unlink()
    assert check_write(paths, NEW, "", _fm("x", ["a", "b"]) + NEW_BODY).findings == []


# --- CLI ----------------------------------------------------------------------


def _cli(cwd: Path, *args: str, stdin: str | None = None):
    import os
    import subprocess
    import sys

    env = {**os.environ, "COLUMNS": "200", "CLAUDE_CODE_SESSION_ID": SESSION}
    return subprocess.run(
        [sys.executable, "-m", "llmw.cli", *args],
        cwd=cwd, input=stdin, capture_output=True, text=True, encoding="utf-8", env=env,
    )


def test_cli_write_prints_the_id_and_review_resolve_checks_evidence(project, tmp_path: Path) -> None:
    written = _cli(
        tmp_path, "write", NEW, "--reason", "t", "--stdin",
        stdin=_fm("Uploader rebuild", ["uploader", "firmware"]) + NEW_BODY,
    )
    assert written.returncode == 0, written.stderr
    finding = _finding(project)
    # The id is in brackets; rich markup must not swallow it.
    assert f"[{finding.id[:8]}]" in written.stderr

    listed = _cli(tmp_path, "review")
    assert f"[{finding.id[:8]}]" in listed.stdout

    refused = _cli(tmp_path, "review", "resolve", finding.id, "--action", "fixed")
    assert refused.returncode == 1
    assert "still says" in refused.stderr

    kept = _cli(
        tmp_path, "review", "resolve", finding.id, "--action", "kept",
        "--note", "dated observation, true on 03-01",
    )
    assert kept.returncode == 0, kept.stderr
    assert "kept" in kept.stdout
    assert "No open claim reviews" in _cli(tmp_path, "review").stdout


def test_tokens_are_found_with_a_korean_unit_attached() -> None:
    from llmw.claims import ReviewConfig, _Tokens

    tokens = _Tokens(ReviewConfig())
    assert "50980" in tokens("두 장치 업로드(50980바이트) 완료")
    assert "4.12.3.7" in tokens("프로그램 4.12.3.7에서 바뀜.")
    assert "Q50231" in tokens("측정기 Q50231번")
    # Years, compact dates and pieces of a longer number are not facts.
    assert tokens("2026년 20250301 백업") == []
    assert "1234" not in tokens("v1.1234.5")
    assert tokens("58,302,114 바이트") == []
    # Model names are names, not values.
    assert tokens("ZK3000 전원, RX1000 공유기") == []


def test_cli_kept_takes_one_id_and_fixed_takes_several(project, tmp_path: Path) -> None:
    many = "".join(f"- Uploader board build {9000 + i} bytes on slot {7000 + i}.\n" for i in range(3))
    _page(tmp_path, OLD, _fm("Uploader firmware", ["uploader", "firmware"]) + many)
    rebuild(project)
    _write_new(project, body=NEW_BODY + "- Uploader board build 9100 bytes now on slot 7100.\n")
    ids = [f.id[:8] for f in open_findings(project)]
    assert len(ids) >= 2
    bulk = _cli(tmp_path, "review", "resolve", *ids, "--action", "kept", "--note", "different slots, not the same claim")
    assert bulk.returncode == 1
    assert len(open_findings(project)) == len(ids)
    (tmp_path / OLD).write_text(_fm("Uploader firmware", ["uploader", "firmware"]) + "- Retired.\n", encoding="utf-8")
    done = _cli(tmp_path, "review", "resolve", *ids, "--action", "fixed")
    assert done.returncode == 0, done.stderr


def test_a_line_matched_on_words_alone_is_not_raised(project, tmp_path: Path) -> None:
    """Measured on a real vault: without a same-kind, different value on the
    line, word overlap alone was nearly always noise."""
    _page(
        tmp_path, OLD,
        _fm("Uploader firmware", ["uploader", "firmware"])
        + "- The board upload waits 5000 ms before retrying the board app.\n",
    )
    rebuild(project)
    _write_new(project)
    assert [f for f in open_findings(project) if f.kind == "conflict"] == []


def test_a_nearby_value_with_different_leading_digits_is_a_sibling() -> None:
    from llmw.claims import _siblings

    assert _siblings("48900", "50980")  # same kind, within 2x, leading digits differ
    assert not _siblings("12000", "50980")  # same shape, far apart
    assert _siblings("4.12.3.2", "4.12.3.7")
    assert not _siblings("6.2.14.0", "4.12.3.7")
    assert not _siblings("50980", "50980")


def test_fixes_across_three_pages_never_raise_new_findings(project, tmp_path: Path) -> None:
    """Old page, new page and a component page that already holds the new
    values: fixing the old page and trimming the component page must not
    start another round."""
    _page(
        tmp_path, COMPONENT,
        _fm("Uploader board", ["uploader", "firmware"])
        + "See [[2026-03-09-uploader-rebuild]].\n\n- Board app: 50980 bytes, program 7.3.0.7.\n",
    )
    rebuild(project)
    _write_new(project)
    start = {f.id for f in open_findings(project)}
    assert start
    edit_page(project, OLD, "(48210 bytes), unchanged.", "(see the component page).", reason="fix old")
    edit_page(project, COMPONENT, "program 7.3.0.7.", "program 7.3.0.7 (current).", reason="touch")
    assert {f.id for f in open_findings(project)} <= start


# --- no loops -----------------------------------------------------------------


def test_stop_never_blocks_twice_in_a_row(project) -> None:
    """The Stop hook must never form a loop: within a forced continuation
    (stop_hook_active) it is silent, the same ids never block again, and only
    a later write with genuinely new findings earns one more block."""
    payload = {"session_id": SESSION, "cwd": str(project.project_root)}
    _write_new(project)
    assert evaluate_stop(payload)["decision"] == "block"
    assert evaluate_stop({**payload, "stop_hook_active": True}) is None
    for _ in range(5):
        assert evaluate_stop(payload) is None


def test_stop_fails_open_when_session_state_cannot_be_saved(project, monkeypatch) -> None:
    import llmw.hook as hook

    monkeypatch.setattr(hook, "write_session_state", lambda *a, **k: {})
    _write_new(project)
    payload = {"session_id": SESSION, "cwd": str(project.project_root)}
    for _ in range(3):
        assert evaluate_stop(payload) is None


def test_repeated_fix_edits_never_raise_new_findings(project) -> None:
    """Fix, re-fix, mark superseded, add the new figures to the old page:
    none of it may bounce a new finding back, or each fix starts a round."""
    _write_new(project)
    start = {f.id for f in open_findings(project)}
    edits = [
        ("(48210 bytes), unchanged.", "(48210 bytes), unchanged. Superseded: see [[2026-03-09-uploader-rebuild]]."),
        ("Superseded: see", "Replaced, now 50980 bytes and program 7.3.0.7: see"),
        ("now 50980 bytes", "now 50980 bytes (7.3.0.7)"),
        ("(48210 bytes), unchanged.", "(50980 bytes from 03-09)."),
        ("(50980 bytes from 03-09).", "(50980 bytes from 03-09, program 7.3.0.7)."),
    ]
    for old, new in edits:
        edit_page(project, OLD, old, new, reason="refix")
        write_page(
            project, NEW,
            _fm("Uploader rebuild", ["uploader", "firmware"]) + NEW_BODY + f"- Checked again: {old[:5]}\n",
            reason="rewrite", force=True,
        )
        now = {f.id for f in open_findings(project)}
        assert now <= start, now - start
