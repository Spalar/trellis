"""Feature note ids stay unique when slugs are empty or collide."""

from __future__ import annotations

from src.trellis.knowledge_graph import NoteGraph
from src.trellis.spec_note_sync import AUTO_MARKER, feature_note_id, sync_feature_notes


def _write(root, *names, deps=""):
    text = "".join(f"## Feature: {n}\n{n} description\n\n" for n in names)
    (root / "project.md").write_text(text + deps, encoding="utf-8")


def _notes(root):
    return {n.title.removeprefix("Feature: "): i for i, n in NoteGraph(str(root)).notes.items()}


def test_colliding_names_get_their_own_stable_notes(tmp_path):
    _write(tmp_path, "認証", "課金", "C++ Core", "C Core", "Mask",
           deps="### Dependencies\n- Feature: C Core\n- Feature: 認証\n")
    assert sync_feature_notes(str(tmp_path))["created"] == 5
    ids = _notes(tmp_path)
    assert len(ids) == 5
    assert ids["C++ Core"] == "feature-c-core"
    assert ids["C Core"].startswith("feature-c-core-")
    assert ids["Mask"] == "feature-mask"
    assert ids["認証"] == feature_note_id("認証") != "feature-"
    mask = NoteGraph(str(tmp_path)).get_note("feature-mask").content
    assert f"[[{ids['C Core']}]]" in mask and f"[[{ids['認証']}]]" in mask

    assert sync_feature_notes(str(tmp_path))["updated"] == 0
    _write(tmp_path, "C Core", "C++ Core")  # reordering does not swap ids
    sync_feature_notes(str(tmp_path))
    assert _notes(tmp_path) == ids
    _write(tmp_path, "C Core")  # nor does removing the plain id's owner
    sync_feature_notes(str(tmp_path))
    assert _notes(tmp_path) == ids


def test_existing_note_keeps_the_plain_id(tmp_path):
    """Before the fix the last colliding feature owned the shared note."""
    NoteGraph(str(tmp_path)).save_note(
        "feature-c-core", AUTO_MARKER, title="Feature: C Core", tags=["feature"]
    )
    _write(tmp_path, "C++ Core", "C Core")
    sync_feature_notes(str(tmp_path))
    ids = _notes(tmp_path)
    assert ids["C Core"] == "feature-c-core"
    assert ids["C++ Core"].startswith("feature-c-core-")
