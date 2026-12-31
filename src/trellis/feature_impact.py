"""Feature Impact Analysis Layer.

Analyzes how code changes impact feature-level decisions and constraints.
Uses code-graph-mcp for technical analysis, adds feature context.

Key concept:
- Technical impact: "This function calls 5 other functions" (code-graph-mcp)
- Feature impact: "This change affects Feature X which requires Y constraint"
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

from .bridge import CodeGraphBridge


def glob_to_regex(pattern: str) -> "re.Pattern[str]":
    """Compile a project.md file pattern.

    `**` spans directories, `*` and `?` stay within one path segment. The
    pattern may match from any directory boundary, and a directory pattern
    (`src/auth`, `src/auth/`) also matches everything below it.
    """
    pattern = pattern.strip().replace("\\", "/")
    while pattern.startswith("./"):
        pattern = pattern[2:]
    pattern = pattern.strip("/")
    body, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            body.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            body.append(".*")
            i += 2
        elif pattern[i] == "*":
            body.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            body.append("[^/]")
            i += 1
        else:
            body.append(re.escape(pattern[i]))
            i += 1
    return re.compile("(?:^|/)" + "".join(body) + "(?:/.*)?$")


def _list_entry(line: str) -> str:
    """The entry on one line of a "### Files" / "### Dependencies" list.

    The bullet is optional. Returns "" for lines that are not entries: blank
    lines, rules, code fences, headings, comments and plain sentences.
    """
    if line.startswith(("```", "~~~", "#", "<!--")) or not line.strip("-"):
        return ""
    bullet = re.match(r"-\s*|[*+]\s+", line)
    entry = (line[bullet.end() :] if bullet else line).strip().strip("`")
    if not bullet and " " in entry and entry[-1] in ".:":
        return ""
    return entry


def violates_must_not(constraint: str, source: str) -> bool:
    """Does `source` contain the text a "... must not X" constraint forbids?"""
    _, found, forbidden = constraint.lower().rpartition("must not")
    forbidden = forbidden.strip()
    # Nothing (or only punctuation) after "must not" would match any source.
    return bool(found and re.search(r"\w", forbidden)) and forbidden in source.lower()


# spec path -> ((mtime_ns, size), features)
_spec_cache: Dict[str, Tuple[Tuple[int, int], Dict[str, "FeatureSpec"]]] = {}


@dataclass
class FeatureDecision:
    """A decision recorded for a feature."""

    decision_id: str
    description: str
    rationale: str = ""
    constraints: List[str] = field(default_factory=list)
    affected_files: List[str] = field(default_factory=list)


@dataclass
class FeatureSpec:
    """Feature specification from project.md."""

    feature_name: str
    description: str = ""
    decisions: List[FeatureDecision] = field(default_factory=list)
    constraints: List[str] = field(default_factory=list)
    file_patterns: List[str] = field(default_factory=list)
    dependencies: List[str] = field(default_factory=list)
    owner: str = ""  # Team or person responsible
    status: str = "active"  # active, deprecated, planned

    def matches(self, file_path: str) -> bool:
        """Does any of this feature's file patterns cover `file_path`?"""
        path = file_path.replace("\\", "/")
        return any(regex.search(path) for regex in self._regexes())

    def _regexes(self) -> List["re.Pattern[str]"]:
        key = tuple(self.file_patterns)
        cached = self.__dict__.get("_compiled")
        if not cached or cached[0] != key:
            cached = (key, [glob_to_regex(p) for p in self.file_patterns if p.strip()])
            self.__dict__["_compiled"] = cached
        return cached[1]


@dataclass
class FeatureImpact:
    """Result of feature impact analysis."""

    feature_name: str
    impacted_functions: List[Dict] = field(default_factory=list)
    affected_decisions: List[FeatureDecision] = field(default_factory=list)
    risk_flags: List[str] = field(default_factory=list)
    recommended_actions: List[str] = field(default_factory=list)
    divergence_warnings: List[str] = field(default_factory=list)


class ProjectContextParser:
    """Parse project.md to extract feature specifications."""

    def __init__(self, project_path: str) -> None:
        self.project_path = Path(project_path)
        self.spec_file = self.project_path / "project.md"
        self.features: Dict[str, FeatureSpec] = {}
        try:
            st = self.spec_file.stat()
            stamp = (st.st_mtime_ns, st.st_size)
        except OSError:
            return
        cached = _spec_cache.get(str(self.spec_file))
        if cached and cached[0] == stamp:
            self.features = cached[1]
            return
        self._parse()
        _spec_cache[str(self.spec_file)] = (stamp, self.features)

    def _parse(self) -> None:
        """Parse project.md and extract features.

        Tolerates free-form project documentation: any "## " heading that is not
        a feature heading ends the current feature, so sections like
        "## Overview" or "## How It Works" can hold general project info
        without polluting feature data. Feature fields can also be written as
        bullet props ("- **Files**: a, b") in addition to "### Files" sections,
        whose entries may be bulleted or plain lines.

        Canonical format:
        ## Feature: Authentication
        Description: Handles user authentication
        #
        # ### Decisions
        # - DEC-001: Use JWT tokens (because: stateless)
        #   - Constraint: Token expiry must be < 24h
        #
        # ### Files
        # - src/auth/**
        #
        # ### Dependencies
        # - Feature: User Management
        """
        if not self.spec_file.exists():
            return

        content = self.spec_file.read_text(encoding="utf-8")

        current_feature = None
        current_section = None
        current_decision = None
        gen_decision_counter = 0

        def add_decision_line(feature, line):
            """Parse a "- ..." decision line; synthesize an ID when missing."""
            nonlocal gen_decision_counter, current_decision
            match = re.match(
                r"-\s*(\w+-\d+):\s*(.+?)(?:\s*\(because:\s*(.+)\))?\s*$", line
            )
            if match:
                decision_id, description, rationale = (
                    match.group(1),
                    match.group(2),
                    match.group(3) or "",
                )
            else:
                gen_decision_counter += 1
                decision_id = f"GEN-{gen_decision_counter:03d}"
                body = re.sub(r"^-\s*", "", line).strip()
                because = re.search(r"\s*\(because:\s*(.+)\)\s*$", body)
                if because:
                    description = body[: because.start()].strip()
                    rationale = because.group(1)
                else:
                    description = body
                    rationale = ""
            current_decision = FeatureDecision(
                decision_id=decision_id,
                description=description,
                rationale=rationale,
            )
            feature.decisions.append(current_decision)

        def add_patterns_or_deps(feature, value, kind):
            """Split a comma/space-separated bullet-prop value into entries."""
            for item in re.split(r"[,;]", value):
                item = item.strip().strip("`")
                if not item:
                    continue
                if kind == "files":
                    feature.file_patterns.append(item)
                else:
                    if item.lower().startswith("feature:"):
                        item = item.split(":", 1)[1].strip()
                    if item.lower() not in ("none", "n/a", "-"):
                        feature.dependencies.append(item)

        for line in content.splitlines():
            line_stripped = line.strip()

            # Any level-2 heading starts a new block. Only feature headings
            # open a feature; everything else (Overview, How It Works, ...)
            # closes the current one so free-form content is ignored.
            if line_stripped.startswith("## "):
                heading = line_stripped[3:].strip().lower()
                if heading.startswith("feature:") or heading.startswith("feature "):
                    if ":" in line_stripped:
                        feature_name = line_stripped.split(":", 1)[1].strip()
                    else:
                        feature_name = line_stripped.replace("## Feature", "").strip()
                    feature_name = feature_name.strip("*` ")
                    current_feature = FeatureSpec(feature_name=feature_name)
                    self.features[feature_name] = current_feature
                else:
                    current_feature = None
                current_section = None
                current_decision = None
                continue

            # Skip anything outside a feature section (project overview, etc.)
            if not current_feature:
                continue

            # Section headers
            if line_stripped.startswith("### "):
                current_section = line_stripped.replace("###", "").strip().lower()
                current_decision = None
                continue

            # Bullet props: - **Description**: / - **Files**: / etc.
            prop = re.match(r"-\s*\*\*([A-Za-z ]+)\*\*:\s*(.*)$", line_stripped)
            if prop:
                key = prop.group(1).strip().lower()
                value = prop.group(2).strip()
                if key == "description" and value:
                    current_feature.description = (
                        current_feature.description + " " + value
                    ).strip()
                elif key in ("files", "file patterns"):
                    add_patterns_or_deps(current_feature, value, "files")
                elif key == "dependencies":
                    add_patterns_or_deps(current_feature, value, "deps")
                elif key == "decisions" and value:
                    add_decision_line(current_feature, f"- {value}")
                continue

            # Constraints under decisions: "- Constraint: ..." bullets only, so a
            # decision that merely mentions "constraint:" stays a decision.
            constraint = re.match(
                r"-\s*\**constraint:\**\s*(.*)$", line_stripped, re.IGNORECASE
            )
            if current_decision and constraint:
                current_decision.constraints.append(constraint.group(1))
                continue

            # Decisions
            if current_section == "decisions" and line_stripped.startswith("-"):
                add_decision_line(current_feature, line_stripped)
                continue

            # Constraints under feature
            if current_section == "constraints" and line_stripped.startswith("-"):
                constraint = line_stripped.replace("-", "", 1).strip()
                current_feature.constraints.append(constraint)
                continue

            # File patterns
            if current_section in ("files", "file patterns"):
                pattern = _list_entry(line_stripped)
                if pattern:
                    current_feature.file_patterns.append(pattern)
                continue

            # Dependencies
            if current_section == "dependencies":
                dep = _list_entry(line_stripped)
                if dep.startswith("Feature:"):
                    dep = dep.replace("Feature:", "").strip()
                bulleted = line_stripped.startswith("-")
                if dep and (bulleted or dep.lower() not in ("none", "n/a")):
                    current_feature.dependencies.append(dep)
                continue

            # Description (before any section, non-empty, not a list item)
            if (
                line_stripped
                and not current_section
                and not line_stripped.startswith("-")
                and not line_stripped.startswith("#")
            ):
                if not current_feature.description:
                    current_feature.description = line_stripped
                else:
                    current_feature.description += " " + line_stripped

    def get_feature_for_file(self, file_path: str) -> Optional[FeatureSpec]:
        """The first feature (in project.md order) whose patterns cover the file."""
        for feature in self.features.values():
            if feature.matches(file_path):
                return feature
        return None

    def files_for_feature(self, feature_name: str, paths: Iterable[str]) -> List[str]:
        """The subset of `paths` covered by the feature's file patterns."""
        feature = self.features.get(feature_name)
        return [p for p in paths if feature.matches(p)] if feature else []

    def get_all_features(self) -> Dict[str, FeatureSpec]:
        """Get all parsed features."""
        return self.features


def analyze_feature_risks(context: "ProjectContextParser", impact: FeatureImpact) -> None:
    """Fill a feature impact's affected decisions, risk flags and recommendations."""
    feature = context.features.get(impact.feature_name)
    if not feature:
        return

    # Decisions whose constraints touch sensitive areas
    keywords = ("auth", "security", "performance", "api", "contract")
    if impact.impacted_functions:
        impact.affected_decisions = [
            d
            for d in feature.decisions
            if any(k in c.lower() for c in d.constraints for k in keywords)
        ]

    # Check for feature-level risk flags
    root_funcs = [f for f in impact.impacted_functions if f.get("is_root")]
    if root_funcs:
        impact.risk_flags.append(
            f"Root function change affects {len(impact.impacted_functions)} functions"
        )

    # Check if feature is deprecated
    if feature.status == "deprecated":
        impact.risk_flags.append(
            "Feature is deprecated - changes may indicate migration needed"
        )

    # Generate recommendations
    if impact.affected_decisions:
        impact.recommended_actions.append(
            "Review affected decisions in project.md before committing changes"
        )

    if len(impact.impacted_functions) > 10:
        impact.recommended_actions.append(
            "Large blast radius - consider breaking into smaller changes"
        )

    if not feature.file_patterns:
        impact.recommended_actions.append(
            "Feature has no file patterns defined - add to project.md for better tracking"
        )


class FeatureImpactAnalyzer:
    """Analyzes feature-level impact of code changes.

    Uses code-graph-mcp for technical analysis,
    adds feature context from project.md.
    """

    def __init__(self, bridge: CodeGraphBridge, project_path: str) -> None:
        self.bridge = bridge
        self.project_path = Path(project_path)
        self.context = ProjectContextParser(project_path)

    def check_divergence(self, symbol: str) -> List[str]:
        """Check if a function diverges from its feature spec.

        Returns:
            List of divergence warnings
        """
        warnings = []

        # Get function details
        node = self.bridge.get_ast_node(symbol)
        if not node:
            return warnings

        file_path = node.get("file_path", "")
        feature = self.context.get_feature_for_file(file_path)

        if not feature:
            warnings.append(f"Function '{symbol}' is not mapped to any feature")
            return warnings

        # Check if function violates constraints
        source_code = node.get("source", "")
        for constraint in feature.constraints:
            # Simple constraint checking - can be extended
            if violates_must_not(constraint, source_code):
                warnings.append(
                    f"DIVERGENCE: Function may violate constraint: {constraint}"
                )

        # Check if feature is marked deprecated
        if feature.status == "deprecated":
            warnings.append(
                f"DIVERGENCE: Function in deprecated feature '{feature.feature_name}'"
            )

        return warnings

    def get_feature_context(self, symbol: str) -> Optional[Dict]:
        """Get feature context for a function.

        Returns:
            Dict with feature details, decisions, constraints
        """
        node = self.bridge.get_ast_node(symbol)
        if not node:
            return None

        file_path = node.get("file_path", "")
        feature = self.context.get_feature_for_file(file_path)

        if not feature:
            return None

        return {
            "feature_name": feature.feature_name,
            "description": feature.description,
            "status": feature.status,
            "owner": feature.owner,
            "decisions": [
                {
                    "id": d.decision_id,
                    "description": d.description,
                    "rationale": d.rationale,
                    "constraints": d.constraints,
                }
                for d in feature.decisions
            ],
            "constraints": feature.constraints,
            "dependencies": feature.dependencies,
            "file_patterns": feature.file_patterns,
        }

    def get_development_pointers(self, symbol: str) -> List[str]:
        """Get development pointers for a function.

        These are actionable insights for the coding agent.

        Returns:
            List of development pointers
        """
        pointers = []

        # Get feature context
        context = self.get_feature_context(symbol)
        if not context:
            pointers.append("No feature context found - consider adding to project.md")
            return pointers

        # Add feature description
        pointers.append(
            f"Feature: {context['feature_name']} - {context['description']}"
        )

        # Add constraints
        for constraint in context["constraints"]:
            pointers.append(f"Constraint: {constraint}")

        # Add decisions
        for decision in context["decisions"]:
            pointers.append(f"Decision {decision['id']}: {decision['description']}")
            if decision["rationale"]:
                pointers.append(f"  Why: {decision['rationale']}")
            for constraint in decision["constraints"]:
                pointers.append(f"  Must maintain: {constraint}")

        # Add dependencies
        if context["dependencies"]:
            pointers.append(f"Dependencies: {', '.join(context['dependencies'])}")

        # Check status
        if context["status"] == "deprecated":
            pointers.append(
                "WARNING: Feature is deprecated - changes should be for migration only"
            )
        elif context["status"] == "planned":
            pointers.append(
                "INFO: Feature is planned - ensure changes align with roadmap"
            )

        return pointers
