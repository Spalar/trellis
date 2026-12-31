"""Trellis Knowledge Graph - Linkable docs note system.

Core concepts:
- Notes are markdown files in .trellis/notes/
- [[links]] create edges between notes
- @mentions link code symbols to notes
- Bidirectional: edit note → update graph → render
"""

from __future__ import annotations

import re
import shutil
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Container, Dict, List, Optional, Tuple
from datetime import datetime

from .graph_queries import path_matches, split_symbol
from .utils import get_notes_path, is_test_path, resolve_code_graph_db

# Note ids become "<id>.md" filenames under the notes dir. Anything that can
# act as a path separator or traverse directories must be rejected here, at
# the sink, so both MCP tools and HTTP routes are covered (on Windows, "\"
# and "%5C" are separators too, and pathlib discards the base for absolute
# operands — the regex rules all of that out).
_NOTE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

# Frontmatter: from a "---" first line to the next line that is only "---".
_FRONTMATTER_RE = re.compile(r"\A---[ \t]*\n(.*?)^---[ \t]*$", re.DOTALL | re.MULTILINE)


def code_node_id(file_path: str, qualified_name: str) -> str:
    """Graph node id of a function: "func:<file_path>:<qualified_name>".

    The part after "func:" is the 'path/file.py:Name' form the symbol lookups
    accept. Without a file path it is just the name.
    """
    return f"func:{file_path}:{qualified_name}" if file_path else f"func:{qualified_name}"


def _note_path(notes_dir: Path, note_id: str) -> Path:
    """Resolve a note id to its file, rejecting path traversal."""
    if not note_id or not _NOTE_ID_RE.match(note_id) or ".." in note_id:
        raise ValueError(f"Invalid note id: {note_id!r}")
    return notes_dir / f"{note_id}.md"


@dataclass
class Note:
    """A knowledge note with linkable references."""

    id: str
    title: str
    content: str
    path: str
    tags: List[str] = field(default_factory=list)
    created_at: str = ""
    updated_at: str = ""
    is_code_note: bool = False  # Auto-generated from code

    _MENTION_RE = re.compile(r"@([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)")
    # A plain word (@charge), not the domain of an email address
    _WORD_MENTION_RE = re.compile(r"(?<![\w.+-])@([A-Za-z_]\w*)\b(?![.-]\w)")
    _FILE_MENTION_RE = re.compile(r"@([A-Za-z0-9_./-]+\.[A-Za-z0-9]+)")
    # path/file.py:name or path/file.py:Class.method: one exact definition
    _PINNED_MENTION_RE = re.compile(
        r"(?<![\w.+-])@([A-Za-z0-9_./-]+\.[A-Za-z0-9]+:[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*)"
    )
    _LINK_RE = re.compile(r"\[\[([^\]]+)\]\]")

    @property
    def links(self) -> List[str]:
        """Extract [[links]] from content."""
        return self._LINK_RE.findall(self.content)

    @property
    def mentions(self) -> List[str]:
        """Extract @mentions from content.

        Filters out prose placeholders by requiring at least one code-like
        signal: dotted qualifier, underscore, file extension, CamelCase, or
        all-caps acronym. mentions_in() also accepts plain words that name
        an indexed symbol. `@path/file.py:name` is one mention, kept whole.
        """
        pinned, text = self._split_pinned()
        raw = set(self._MENTION_RE.findall(text))
        raw.update(self._FILE_MENTION_RE.findall(text), pinned)
        return [m for m in raw if self._is_code_like(m)]

    def _split_pinned(self) -> Tuple[List[str], str]:
        """The `path/file.py:name` mentions, and the content without them."""
        return (
            self._PINNED_MENTION_RE.findall(self.content),
            self._PINNED_MENTION_RE.sub(" ", self.content),
        )

    def mentions_in(self, symbols: Container[str]) -> List[str]:
        """`mentions` plus plain-word @mentions found in `symbols` (`@charge`)."""
        words = set(self._WORD_MENTION_RE.findall(self._split_pinned()[1]))
        known = self.mentions
        return known + sorted(w for w in words.difference(known) if w in symbols)

    @staticmethod
    def _is_code_like(text: str) -> bool:
        """Return True if text looks like a code reference."""
        if "." in text or "_" in text:
            return True
        if text.isupper() and len(text) > 1:
            return True
        upper_count = sum(1 for c in text if c.isupper())
        return upper_count >= 2

    @property
    def backlinks(self) -> List[str]:
        """Notes that link to this note."""
        # Computed by NoteGraph
        return []


@dataclass
class GraphEdge:
    """Edge in knowledge graph."""

    source: str
    target: str
    relation: str  # "links_to", "mentions", "implements", "depends_on"
    context: str = ""  # Surrounding text


class NoteGraph:
    """Knowledge graph manager for linked notes."""

    def __init__(self, project_path: str):
        self.project_path = Path(project_path).resolve()
        self.notes_dir = get_notes_path(self.project_path)
        self._maybe_migrate_legacy_notes()
        self.notes_dir.mkdir(parents=True, exist_ok=True)

        self.notes: Dict[str, Note] = {}
        self.edges: List[GraphEdge] = []
        self._aliases: Optional[Dict[str, str]] = None  # rebuilt after changes
        self._load_all_notes()

    def _normalize_link(self, text: str) -> str:
        """Normalize a link target to a slug comparable with note IDs."""
        return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")

    def _build_alias_index(self) -> Dict[str, str]:
        """Map common aliases (titles, slugs) to note IDs (cached until a note changes)."""
        if self._aliases is not None:
            return self._aliases
        aliases: Dict[str, str] = {}

        for note_id, note in self.notes.items():
            aliases[note_id] = note_id
            aliases[note_id.lower()] = note_id

            title = note.title.strip()
            if title:
                aliases[self._normalize_link(title)] = note_id
                aliases[title.lower()] = note_id

                # Strip common prefixes
                for prefix in ("feature:", "decision:", "note:", "func:"):
                    if title.lower().startswith(prefix):
                        rest = title[len(prefix) :].strip()
                        aliases[self._normalize_link(rest)] = note_id
                        aliases[rest.lower()] = note_id

        aliases.pop("", None)  # titles with no ASCII letters slug to ""
        self._aliases = aliases
        return aliases

    def _resolve_link(self, target: str) -> Optional[str]:
        """Resolve a [[link]] target to an existing note ID."""
        target_stripped = target.strip()
        if target_stripped in self.notes:
            return target_stripped

        aliases = self._build_alias_index()

        # Exact match
        if target_stripped in aliases:
            return aliases[target_stripped]

        # Case-insensitive exact
        lower = target_stripped.lower()
        if lower in aliases:
            return aliases[lower]

        # Slug match
        slug = self._normalize_link(target_stripped)
        if slug in aliases:
            return aliases[slug]

        # Partial slug match (last resort), on whole words only:
        # [[auth]] may mean "feature-auth" but not "oauth".
        if len(slug) >= 3:
            for alias, note_id in aliases.items():
                if len(alias) >= 3 and (
                    alias.endswith("-" + slug) or slug.endswith("-" + alias)
                ):
                    return note_id

        return None

    def _maybe_migrate_legacy_notes(self) -> None:
        """Move notes that were previously stored inside the project directory."""
        legacy_dir = self.project_path / ".trellis" / "notes"
        if not legacy_dir.exists() or legacy_dir == self.notes_dir:
            return

        self.notes_dir.mkdir(parents=True, exist_ok=True)
        for md_file in legacy_dir.glob("*.md"):
            try:
                target = self.notes_dir / md_file.name
                if target.exists():
                    continue
                shutil.move(str(md_file), str(target))
            except OSError:
                pass

        # Remove empty legacy directory
        try:
            legacy_dir.rmdir()
            (self.project_path / ".trellis").rmdir()
        except OSError:
            pass

    def _load_all_notes(self):
        """Load all markdown notes from .trellis/notes/."""
        if not self.notes_dir.exists():
            return

        for md_file in self.notes_dir.glob("*.md"):
            self._load_note(md_file)

    def _load_note(self, path: Path) -> Note:
        """Load single note from file."""
        content = path.read_text(encoding="utf-8")

        # Parse frontmatter if present
        title = path.stem
        tags = []
        created = ""
        updated = ""
        is_code = False

        block = _FRONTMATTER_RE.match(content)
        if block:
            content = content[block.end() :].strip()

            # Simple frontmatter parsing
            for line in block.group(1).strip().split("\n"):
                if ":" in line:
                    key, val = line.split(":", 1)
                    key = key.strip()
                    val = val.strip().strip('"').strip("'")
                    if key == "title":
                        title = val
                    elif key == "tags":
                        tags = [t.strip() for t in val.split(",") if t.strip()]
                    elif key == "created":
                        created = val
                    elif key == "updated":
                        updated = val
                    elif key == "is_code_note":
                        is_code = val.lower() == "true"

        note = Note(
            id=path.stem,
            title=title,
            content=content,
            path=str(path.relative_to(self.notes_dir.parent)),
            tags=tags,
            created_at=created or datetime.now().isoformat(),
            updated_at=updated or datetime.now().isoformat(),
            is_code_note=is_code,
        )

        self.notes[note.id] = note
        self._aliases = None
        return note

    def save_note(
        self, note_id: str, content: str, title: str = None, tags: List[str] = None
    ) -> Note:
        """Save or update a note.

        On update, a title or tags left as None keep their current values,
        and the created date is kept.
        """
        path = _note_path(self.notes_dir, note_id)

        now = datetime.now().isoformat()
        existing = self.get_note(note_id) if path.exists() else None
        if existing:
            title = title or existing.title
            tags = existing.tags if tags is None else tags

        # Strip newlines so injected title/tags cannot forge frontmatter keys.
        safe_title = (title or note_id).replace("\r", " ").replace("\n", " ")
        safe_tags = [t.replace("\r", " ").replace("\n", " ") for t in tags] if tags else None

        # Build frontmatter
        frontmatter = ["---"]
        frontmatter.append(f"title: {safe_title}")
        if safe_tags:
            frontmatter.append(f"tags: {', '.join(safe_tags)}")
        if existing and existing.created_at:
            frontmatter.append(f"created: {existing.created_at}")
        else:
            frontmatter.append(f"created: {now}")
        frontmatter.append(f"updated: {now}")
        frontmatter.append("---")
        frontmatter.append("")

        full_content = "\n".join(frontmatter) + content
        path.write_text(full_content, encoding="utf-8")

        # Reload
        return self._load_note(path)

    def get_note(self, note_id: str) -> Optional[Note]:
        """Get note by ID."""
        if note_id in self.notes:
            return self.notes[note_id]

        # Try loading from disk
        path = _note_path(self.notes_dir, note_id)
        if path.exists():
            return self._load_note(path)

        return None

    def delete_note(self, note_id: str) -> bool:
        """Delete a note."""
        path = _note_path(self.notes_dir, note_id)
        if path.exists():
            path.unlink()
            if note_id in self.notes:
                del self.notes[note_id]
            self._aliases = None
            return True
        return False

    def build_graph(self, include_code: bool = True) -> Dict:
        """Build graph data for visualization.

        A mention links to one code node: `@path/file.py:name` to that
        definition, a name shared by several to the one _code_targets picks.
        """
        nodes = []
        edges = []
        unresolved_links: List[Dict[str, str]] = []
        unresolved_mentions: List[Dict[str, str]] = []

        existing_symbols = self._get_existing_symbols() if include_code else set()

        # Add note nodes
        for note_id, note in self.notes.items():
            node_type = "code_note" if note.is_code_note else "note"
            if note.tags:
                if "feature" in note.tags:
                    node_type = "feature"
                elif "decision" in note.tags:
                    node_type = "decision"

            nodes.append(
                {
                    "id": f"note:{note_id}",
                    "type": node_type,
                    "label": note.title,
                    "name": note.title,
                    "content": note.content,
                    "tags": note.tags,
                    "is_code_note": note.is_code_note,
                }
            )

        # Add code nodes if requested
        code_nodes: List[Dict] = []
        code_targets: Dict[str, str] = {}
        if include_code:
            code_nodes = self._get_code_nodes(existing_symbols)
            nodes.extend(code_nodes)
            code_targets = self._code_targets(code_nodes)

        # Build edges from links and mentions
        for note_id, note in self.notes.items():
            # [[links]] - resolve aliases and link only to existing notes
            for link in note.links:
                resolved = self._resolve_link(link)
                if resolved:
                    edges.append(
                        {
                            "source": f"note:{note_id}",
                            "target": f"note:{resolved}",
                            "type": "links_to",
                        }
                    )
                else:
                    unresolved_links.append({"source": note_id, "target": link})

            # @mentions - only link to code nodes that are in this graph
            linked = set()
            for mention in note.mentions_in(existing_symbols):
                target = code_targets.get(mention) or self._pinned_target(mention, code_nodes)
                if not target:
                    unresolved_mentions.append({"source": note_id, "target": mention})
                elif target not in linked:
                    linked.add(target)
                    edges.append(
                        {
                            "source": f"note:{note_id}",
                            "target": target,
                            "type": "mentions",
                        }
                    )

        # Add code edges (functions belong to features)
        if include_code:
            edges.extend(self._get_code_edges(code_targets))

        return {
            "nodes": nodes,
            "edges": edges,
            "stats": {
                "total_notes": len(self.notes),
                "total_nodes": len(nodes),
                "total_edges": len(edges),
                "unresolved_links": unresolved_links,
                "unresolved_mentions": unresolved_mentions,
            },
        }

    def _get_existing_symbols(self) -> set[str]:
        """Return set of existing code symbol names and qualified names."""
        symbols: set[str] = set()
        db_path = resolve_code_graph_db(str(self.project_path))
        if not db_path.exists():
            return symbols

        try:
            with closing(sqlite3.connect(str(db_path))) as conn:
                rows = conn.execute(
                    """
                    SELECT n.name, n.qualified_name
                    FROM nodes n
                    WHERE n.type IN ('function', 'method', 'class')
                """
                ).fetchall()
            for name, qname in rows:
                if name:
                    symbols.add(name)
                if qname:
                    symbols.add(qname)
        except Exception:
            pass

        return symbols

    def _get_code_nodes(self, existing_symbols: set[str]) -> List[Dict]:
        """Get code function nodes from code-graph-mcp.

        Definitions sharing a file and qualified name (getter/setter pairs,
        redefinitions) are one node, at the first one's line.
        """
        db_path = resolve_code_graph_db(str(self.project_path))
        code_nodes = []

        if db_path.exists():
            with closing(sqlite3.connect(str(db_path))) as conn:
                rows = conn.execute("""
                    SELECT n.name, n.qualified_name, f.path, n.start_line, n.end_line, n.type
                    FROM nodes n
                    JOIN files f ON n.file_id = f.id
                    WHERE n.type IN ('function', 'method')
                    ORDER BY f.path, n.start_line
                """).fetchall()

            seen = set()
            for row in rows:
                name = row[0]
                qname = row[1] or name
                file_path = row[2]
                node_id = code_node_id(file_path, qname)
                if node_id in seen:
                    continue
                seen.add(node_id)

                code_nodes.append(
                    {
                        "id": node_id,
                        "type": "function",
                        "label": name,
                        "name": name,
                        "qualified_name": qname,
                        "file_path": file_path,
                        "line": row[3],
                    }
                )

        return code_nodes

    @staticmethod
    def _code_targets(code_nodes: List[Dict]) -> Dict[str, str]:
        """Name or qualified name -> id of the code node it refers to.

        A name shared by several nodes means the non-test one, then the first
        by file and line. An exact qualified name wins over a bare name.
        """
        ranked = sorted(
            code_nodes, key=lambda n: (is_test_path(n["file_path"]), n["file_path"], n["line"])
        )
        targets: Dict[str, str] = {}
        for key in ("qualified_name", "name"):
            for node in ranked:
                targets.setdefault(node[key], node["id"])
        return targets

    def _pinned_target(self, mention: str, code_nodes: List[Dict]) -> Optional[str]:
        """Id of the node a `path/file.py:name` mention pins, None if there is none.

        The path may be a suffix (`file.py:name`); an exact path wins. A colon
        that merely follows a plain mention (`@Billing.charge:note`) is ignored.
        """
        file_part, name = split_symbol(mention)
        if not file_part:
            return None
        in_file = [n for n in code_nodes if n["file_path"] == file_part] or [
            n for n in code_nodes if path_matches(n["file_path"], file_part)
        ]
        if not in_file:
            return self._code_targets(code_nodes).get(file_part)
        return self._code_targets(in_file).get(name)

    def _get_code_edges(self, code_targets: Dict[str, str]) -> List[Dict]:
        """Get edges between code and notes."""
        edges = []

        # Link code notes to their functions
        for note_id, note in self.notes.items():
            if note.is_code_note:
                # Extract function name from note ID (e.g., "func-CodeGraphBridge")
                func_name = note_id.replace("func-", "").replace("-", ".")
                if func_name in code_targets:
                    edges.append(
                        {
                            "source": f"note:{note_id}",
                            "target": code_targets[func_name],
                            "type": "documents",
                        }
                    )

        return edges

    def search_notes(self, query: str) -> List[Note]:
        """Search notes by content."""
        results = []
        query_lower = query.lower()

        for note in self.notes.values():
            if (
                query_lower in note.title.lower()
                or query_lower in note.content.lower()
                or any(query_lower in tag.lower() for tag in note.tags)
            ):
                results.append(note)

        return results

    def search_features(self, query: str) -> List[Note]:
        """Search feature-tagged notes by title or content."""
        query_lower = query.lower()
        results = []

        for note in self.notes.values():
            if "feature" not in note.tags:
                continue
            if (
                query_lower in note.title.lower()
                or query_lower in note.content.lower()
                or any(query_lower in tag.lower() for tag in note.tags)
            ):
                results.append(note)

        return results

    def get_backlinks(self, note_id: str) -> List[str]:
        """Get notes that link to this note (via ID or title aliases)."""
        backlinks = []

        for other_id, other in self.notes.items():
            if other_id == note_id:
                continue
            for link in other.links:
                resolved = self._resolve_link(link)
                if resolved == note_id:
                    backlinks.append(other_id)
                    break

        return backlinks

    def get_related_notes(self, note_id: str) -> List[Dict]:
        """Get related notes (linked + backlinks + mentions)."""
        note = self.notes.get(note_id)
        if not note:
            return []

        related = []
        seen = set()

        # Forward links
        for link in note.links:
            resolved = self._resolve_link(link)
            if resolved and resolved not in seen:
                seen.add(resolved)
                linked = self.notes.get(resolved)
                if linked:
                    related.append(
                        {
                            "id": resolved,
                            "title": linked.title,
                            "relation": "links_to",
                        }
                    )

        # Backlinks
        for backlink in self.get_backlinks(note_id):
            if backlink not in seen:
                seen.add(backlink)
                linked = self.notes.get(backlink)
                if linked:
                    related.append(
                        {
                            "id": backlink,
                            "title": linked.title,
                            "relation": "linked_from",
                        }
                    )

        return related
