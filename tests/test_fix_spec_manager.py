"""SpecManager: dot-only project ids and sections without their end heading."""

from __future__ import annotations

import pytest

from spec_manager import ProjectSpec, SpecManager


@pytest.mark.parametrize("project_id", [".", "..", "...", "_.._", "/../"])
def test_dot_only_ids_stay_out_of_parent_dirs(tmp_path, project_id):
    base = tmp_path / "data"
    base.mkdir()
    (tmp_path / "project.md").write_text("outside", encoding="utf-8")
    manager = SpecManager(str(base))
    with pytest.raises(ValueError):
        manager.save_spec(project_id, "x")
    assert manager.load_spec(project_id) is None
    assert (tmp_path / "project.md").read_text(encoding="utf-8") == "outside"
    assert list(base.iterdir()) == []


def test_section_stops_at_next_heading_without_end_heading(tmp_path):
    template = SpecManager(str(tmp_path)).create_template("p", "My purpose")
    assert ProjectSpec("p", template).overview == "My purpose"


def test_section_keeps_subheadings_and_fenced_comments():
    spec = ProjectSpec("p", "## Purpose\nA\n### Sub\n```sh\n# comment\n```\nB\n# Other\nC\n")
    assert spec.purpose == "A\n### Sub\n```sh\n# comment\n```\nB"


def test_section_still_runs_to_its_end_heading():
    spec = ProjectSpec("p", "## Overview\nA\n## Extra\nB\n## Purpose\nC\n")
    assert spec.overview == "A\n## Extra\nB"
    assert spec.purpose == "C"
