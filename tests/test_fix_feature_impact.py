"""project.md parsing: plain list lines, constraint text and empty "must not"."""

from __future__ import annotations

import pytest

from src.trellis.feature_impact import FeatureImpactAnalyzer, ProjectContextParser
from src.trellis.impact_analyzer import ImpactAnalyzer


def _feature(tmp_path, body):
    (tmp_path / "project.md").write_text(f"## Feature: Auth\nLogin.\n{body}", encoding="utf-8")
    return ProjectContextParser(str(tmp_path)).features["Auth"]


def test_files_accept_plain_lines(tmp_path):
    feature = _feature(
        tmp_path,
        "### Files\nThese globs belong to it:\n```\nsrc/auth/**\n**/*.sql\n```\n\n"
        "`src/login.py`\n* src/star.py\n- src/bulleted/**\n<!-- note -->\n---\n",
    )
    assert feature.file_patterns == [
        "src/auth/**", "**/*.sql", "src/login.py", "src/star.py", "src/bulleted/**",
    ]
    assert feature.matches("src/auth/jwt.py")
    assert feature.description == "Login."


def test_dependencies_accept_plain_lines(tmp_path):
    feature = _feature(
        tmp_path, "### Dependencies\nFeature: User Management\nBilling\n- Feature: Mail\n"
    )
    assert feature.dependencies == ["User Management", "Billing", "Mail"]
    assert _feature(tmp_path, "### Dependencies\nNone\n").dependencies == []


def test_decision_mentioning_constraint_stays_a_decision(tmp_path):
    feature = _feature(
        tmp_path,
        "### Decisions\n- DEC-001: Use JWT (because: stateless)\n  - Constraint: expiry < 24h\n"
        "- DEC-002: Relax the old constraint: allow refresh tokens\n  - **Constraint:** rotate\n"
        "- DEC-003: Third\n",
    )
    assert [(d.decision_id, d.constraints) for d in feature.decisions] == [
        ("DEC-001", ["expiry < 24h"]),
        ("DEC-002", ["rotate"]),
        ("DEC-003", []),
    ]
    assert feature.decisions[1].description == "Relax the old constraint: allow refresh tokens"


@pytest.mark.parametrize("ending, flagged", [("", False), (".", False), (" call eval(", True)])
def test_must_not_needs_something_forbidden(tmp_path, ending, flagged):
    _feature(tmp_path, f"### Files\n- src/**\n### Constraints\n- Code must not{ending}\n")
    source = "def f():\n    return obj.x, 'call eval('"

    class Bridge:
        def get_ast_node(self, symbol):
            return {"file_path": "src/a.py", "source": source}

    found = FeatureImpactAnalyzer(Bridge(), str(tmp_path)).check_divergence("f")
    assert bool(found) is flagged
    node = {"qualified_name": "f", "file_path": "src/a.py", "source": source}
    assert bool(ImpactAnalyzer(Bridge(), str(tmp_path))._check_divergence(node)) is flagged
