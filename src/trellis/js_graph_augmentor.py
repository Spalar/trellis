"""Augment a code-graph SQLite database with synthetic JS dynamic-dispatch edges."""

import os
import posixpath
import sqlite3
from pathlib import Path
from typing import Dict, List, NamedTuple, Optional, Tuple

from .graph_queries import confident_filter
from .js_pattern_indexer import CommandRegistration, JsPatternIndexer
from .utils import has_column, is_test_path


def _specifier_matches(spec: str, caller_path: str, target_path: str) -> bool:
    """Is `target_path` the file import specifier `spec` names from `caller_path`?

    Relative specifiers ('./x', '../x') resolve exactly; others (aliases
    like '@/ui/shape', or bare paths) match by path suffix.
    """
    stem = target_path.rsplit(".", 1)[0]
    if spec.endswith((".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx")):
        spec = spec.rsplit(".", 1)[0]
    if spec.startswith("."):
        base = posixpath.normpath(posixpath.join(posixpath.dirname(caller_path), spec))
        return stem in (base, base + "/index")
    if spec.startswith("@") and "/" in spec:
        spec = spec.split("/", 1)[1]  # alias root: '@/ui/shape' -> 'ui/shape'
    return any(
        stem == s or stem.endswith("/" + s) for s in (spec, spec + "/index")
    )


def _is_package(spec: str) -> bool:
    """Does import specifier `spec` look like an external package, not a project file?"""
    return not spec.startswith((".", "/", "@/", "~", "#"))


def _normalize_path(path: str) -> str:
    """Return a POSIX-style relative path regardless of host OS."""
    return path.replace(os.sep, "/")


# Marks edges this augmentor owns, so each run can replace its previous ones.
OWNED_META = '{"trellis":"js"}'

# Files whose classes JS code can instantiate.
_JS_EXTENSIONS = (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts", ".vue", ".svelte")

# Runtime constructors: `new Map()` means a project class only when the file
# declares or imports that name.
_JS_GLOBALS = frozenset(
    """
    AggregateError Array ArrayBuffer BigInt64Array BigUint64Array Boolean DataView Date Error
    EvalError FinalizationRegistry Float32Array Float64Array Function Int8Array Int16Array
    Int32Array Map Number Object Promise Proxy RangeError ReferenceError RegExp Set
    SharedArrayBuffer String SyntaxError TypeError URIError Uint8Array Uint8ClampedArray
    Uint16Array Uint32Array WeakMap WeakRef WeakSet
    AbortController Audio AudioContext Blob BroadcastChannel Buffer CustomEvent DOMException
    DOMParser DOMRect Event EventSource EventTarget File FileReader FormData Headers Image
    ImageData IntersectionObserver KeyboardEvent MediaRecorder MediaStream MessageChannel
    MouseEvent MutationObserver Notification OffscreenCanvas Option Path2D PerformanceObserver
    PointerEvent ReadableStream Request ResizeObserver Response SharedWorker TextDecoder
    TextEncoder TransformStream URL URLSearchParams WebSocket Worker WritableStream
    XMLHttpRequest XMLSerializer
    """.split()
)


class _Symbol(NamedTuple):
    """A function, method or class node of the index."""

    node_id: int
    name: str
    qualified_name: str
    path: str
    start: int
    end: int


class JSGraphAugmentor:
    """Write JsPatternIndexer discoveries into code-graph's SQLite graph."""

    def __init__(self, project_path: str, db_path: str) -> None:
        self.project_path = Path(project_path).resolve()
        self.db_path = Path(db_path)
        self.indexer = JsPatternIndexer(str(self.project_path))

    def augment(self) -> Dict[str, int]:
        """Run pattern indexing and insert synthetic edges.

        Returns the number of edges added per kind (repeated call sites and
        edges code-graph already has are not counted), plus "legacy_removed".
        """
        conn = sqlite3.connect(str(self.db_path), timeout=30)
        try:
            # Scan only the .js files code-graph indexed: walking the repo
            # also descends into envs, worktrees and build output.
            indexed = [
                self.project_path / row[0]
                for row in conn.execute("SELECT path FROM files WHERE path LIKE '%.js'")
            ]
            self.indexer.index(indexed)
            # Recompute from scratch: drop what the previous run inserted.
            conn.execute("DELETE FROM edges WHERE metadata = ?", (OWNED_META,))
            legacy_removed = self._remove_legacy_edges(conn)
            self._confident = confident_filter(conn, alias="")
            self._load_lookups(conn)

            inserted = {
                "command_calls": self._add_command_call_edges(conn),
                "instantiation_uses": self._add_instantiation_edges(conn),
                "component_uses": self._add_component_edges(conn),
                "property_calls": self._add_method_call_edges(conn, "property_call"),
                "this_method_calls": self._add_method_call_edges(conn, "this_method_call"),
            }
            inserted["legacy_removed"] = legacy_removed
            return inserted
        finally:
            conn.close()

    @staticmethod
    def _remove_legacy_edges(conn: sqlite3.Connection) -> int:
        """Delete edges written by augmentor versions that did not mark them.

        Those rows have NULL metadata. Upstream's classification pass labels
        every cross-file call 'inferred' or 'ambiguous', so a cross-file call
        from a .js file still at the default 'extracted' with no metadata can
        only be a leftover from an older augmentor. Same-file leftovers are
        kept: they bound this.method() to the class in the calling file, which
        is correct. Indexes without edges.confidence can't be told apart and
        are left alone (a full `trellis sync` rebuild clears them).
        """
        if not has_column(conn, "edges", "confidence"):
            return 0
        cur = conn.execute(
            """
            DELETE FROM edges WHERE id IN (
                SELECT e.id
                FROM edges e
                JOIN nodes s ON e.source_id = s.id
                JOIN nodes t ON e.target_id = t.id
                JOIN files sf ON s.file_id = sf.id
                WHERE e.relation = 'calls' AND e.metadata IS NULL
                  AND e.confidence = 'extracted'
                  AND s.file_id != t.file_id
                  AND sf.path LIKE '%.js'
            )
            """
        )
        return cur.rowcount

    def _load_lookups(self, conn: sqlite3.Connection) -> None:
        """Read the index's symbols once into the dicts the edge passes use."""
        self._functions_by_path: Dict[str, List[_Symbol]] = {}
        self._functions_named: Dict[Tuple[str, str], List[_Symbol]] = {}
        for fn in self._load_symbols(conn, "'function', 'method'"):
            self._functions_by_path.setdefault(fn.path, []).append(fn)
            self._functions_named.setdefault((fn.path, fn.name), []).append(fn)
        self._line_owners: Dict[str, Dict[int, int]] = {}
        self._modules_by_path: Dict[str, _Symbol] = {}
        for module in self._load_symbols(conn, "'module'"):
            self._modules_by_path.setdefault(module.path, module)
        self._classes_by_id: Dict[int, _Symbol] = {}
        self._classes_by_name: Dict[str, List[_Symbol]] = {}
        self._classes_by_path: Dict[str, List[_Symbol]] = {}
        for cls in self._load_symbols(conn, "'class'"):
            # .d.ts files only declare classes implemented elsewhere.
            if cls.path.endswith(_JS_EXTENSIONS) and not cls.path.endswith(".d.ts"):
                self._classes_by_id[cls.node_id] = cls
                self._classes_by_name.setdefault(cls.name, []).append(cls)
                self._classes_by_path.setdefault(cls.path, []).append(cls)
        self._default_classes: Dict[Tuple[str, str], Optional[_Symbol]] = {}
        self._imports = self._load_imports(conn)
        self._bases = self._load_same_file_bases(conn)
        # Files defining getComponent(): what a component key means is what they import.
        self._registry_paths = [
            path for path, name in self._functions_named if name == "getComponent"
        ]

    @staticmethod
    def _load_symbols(conn: sqlite3.Connection, types: str) -> List[_Symbol]:
        """All nodes of the given (SQL-quoted) types."""
        return [
            _Symbol(row[0], row[1], row[2] or "", _normalize_path(row[3]), row[4], row[5])
            for row in conn.execute(
                f"""
                SELECT n.id, n.name, n.qualified_name, f.path, n.start_line, n.end_line
                FROM nodes n
                JOIN files f ON f.id = n.file_id
                WHERE n.type IN ({types})
                ORDER BY n.id
                """
            )
        ]

    @staticmethod
    def _load_same_file_bases(conn: sqlite3.Connection) -> Dict[int, List[int]]:
        """Class id -> ids of the classes it extends within its own file."""
        bases: Dict[int, List[int]] = {}
        for class_id, base_id in conn.execute(
            """
            SELECT e.source_id, e.target_id
            FROM edges e
            JOIN nodes s ON e.source_id = s.id JOIN nodes t ON e.target_id = t.id
            WHERE e.relation = 'inherits' AND s.file_id = t.file_id
            """
        ):
            bases.setdefault(class_id, []).append(base_id)
        return bases

    def _enclosing_function(self, rel_path: str, line: int) -> Optional[int]:
        """Find the innermost function/method (or module fallback) containing the line."""
        owners = self._line_owners.get(rel_path)
        if owners is None:
            owners = self._line_owners[rel_path] = {}
            fns = sorted(self._functions_by_path.get(rel_path, ()), key=lambda fn: fn.end - fn.start)
            for fn in reversed(fns):  # longest first, so inner functions overwrite
                owners.update(dict.fromkeys(range(fn.start, fn.end + 1), fn.node_id))
        if line in owners:
            return owners[line]
        # Fallback to module node for top-level call sites
        module = self._modules_by_path.get(rel_path)
        if module and module.start <= line <= module.end:
            return module.node_id
        return None

    def _class_node(
        self, class_name: str, caller_path: str, derived: bool = False
    ) -> Optional[_Symbol]:
        """The project class `class_name` refers to in `caller_path`, or None.

        Names match exactly, case included. In order:
        1. a class declared in the caller's own file;
        2. the class in the file the caller's import/require of the name points
           to (`import X` may rename a file's only class; `{ Y as X }` means Y);
        3. the only such class in the files the caller imports (barrels, aliases);
        4. the only such class in the project (test classes count only for
           test callers).
        A runtime global (Map, Date, ...) stops after 1 unless the caller
        imports the name, and a name imported from an external package stops
        after 3. Several equally good candidates mean no link. `derived`
        marks a name computed from a component key, not written in the code,
        so it can't be a runtime global.
        """
        for cls in self._classes_by_path.get(caller_path, ()):
            if cls.name == class_name:
                return cls
        spec, exported = self.indexer.imports.get(caller_path, {}).get(class_name, ("", ""))
        if exported not in ("", "default"):
            class_name = exported
        matches = self._classes_by_name.get(class_name, [])
        if spec:
            for cls in matches:
                if _specifier_matches(spec, caller_path, cls.path):
                    return cls
            if exported == "default" and not _is_package(spec):
                only = self._only_class_in(spec, caller_path)
                if only:
                    return only
        elif class_name in _JS_GLOBALS and not derived:
            return None
        imported_paths = self._imports.get(caller_path, set())
        imported = [cls for cls in matches if cls.path in imported_paths]
        if imported:
            return imported[0] if len(imported) == 1 else None
        if spec and _is_package(spec):
            return None
        if not is_test_path(caller_path):
            matches = [cls for cls in matches if not is_test_path(cls.path)]
        return matches[0] if len(matches) == 1 else None

    def _only_class_in(self, spec: str, caller_path: str) -> Optional[_Symbol]:
        """The class of the file `spec` names, when it declares exactly one."""
        key = (spec, caller_path.rpartition("/")[0] if spec.startswith(".") else "")
        if key not in self._default_classes:
            files = [
                classes
                for path, classes in self._classes_by_path.items()
                if _specifier_matches(spec, caller_path, path)
            ]
            only = files[0] if len(files) == 1 else []
            self._default_classes[key] = only[0] if len(only) == 1 else None
        return self._default_classes[key]

    def _component_class(self, class_name: str, caller_path: str) -> Optional[_Symbol]:
        """The class getComponent() returns, resolved where getComponent is defined.

        Falls back to resolving the name from the calling file.
        """
        for path in self._registry_paths:
            if class_name in self.indexer.imports.get(path, {}):
                cls = self._class_node(class_name, path, derived=True)
                if cls:
                    return cls
        return self._class_node(class_name, caller_path, derived=True)

    def _method_id(self, cls: _Symbol, method_name: str) -> Optional[int]:
        """Node of `cls`'s own method, else one inherited from a base in the same file."""
        queue, seen = [cls], {cls.node_id}
        while queue:
            current = queue.pop(0)
            owners = ("", current.name, current.qualified_name)
            for fn in self._functions_named.get((current.path, method_name), ()):
                if (
                    current.start <= fn.start
                    and fn.end <= current.end
                    and fn.qualified_name.rpartition(".")[0] in owners
                ):
                    return fn.node_id
            for base_id in self._bases.get(current.node_id, ()):
                if base_id in self._classes_by_id and base_id not in seen:
                    seen.add(base_id)
                    queue.append(self._classes_by_id[base_id])
        return None

    def _load_imports(self, conn: sqlite3.Connection) -> Dict[str, set]:
        """Caller file -> files it imports (from code-graph's import edges)."""
        imports: Dict[str, set] = {}
        rows = conn.execute(
            """
            SELECT DISTINCT sf.path, tf.path
            FROM edges e
            JOIN nodes s ON e.source_id = s.id JOIN files sf ON s.file_id = sf.id
            JOIN nodes t ON e.target_id = t.id JOIN files tf ON t.file_id = tf.id
            WHERE e.relation = 'imports' AND sf.id != tf.id
            """
        )
        for source, target in rows:
            imports.setdefault(_normalize_path(source), set()).add(_normalize_path(target))
        return imports

    def _insert_edge(
        self, conn: sqlite3.Connection, source_id: int, target_id: int, relation: str
    ) -> bool:
        """Ensure an edge exists; True when this call added it.

        The code-graph indexer (>=0.156.0) extracts some dynamic-dispatch
        calls natively, so the edge may already exist.
        New edges are stamped OWNED_META so the next run can replace them.
        """
        try:
            # An upstream 'ambiguous' guess for the same pair doesn't count:
            # the pattern match confirms it, so add a confident edge.
            exists = conn.execute(
                "SELECT 1 FROM edges WHERE source_id = ? AND target_id = ? AND relation = ? "
                + self._confident,
                (source_id, target_id, relation),
            ).fetchone()
            if exists:
                return False
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO edges (source_id, target_id, relation, metadata)
                VALUES (?, ?, ?, ?)
                """,
                (source_id, target_id, relation, OWNED_META),
            )
            return cur.rowcount > 0
        except sqlite3.IntegrityError:
            return False

    def _add_command_call_edges(self, conn: sqlite3.Connection) -> int:
        """Insert calls edges from ImageEditor API methods to command execute methods."""
        count = 0
        for edge in self.indexer.edges:
            if edge.relation != "executes":
                continue
            registration = self.indexer.commands.get(edge.target_name)
            if registration is None:
                continue

            caller_id = self._enclosing_function(edge.file_path, edge.line)
            execute_id = self._command_method_node(registration, "execute")
            if caller_id and execute_id:
                if self._insert_edge(conn, caller_id, execute_id, "calls"):
                    count += 1
        conn.commit()
        return count

    def _command_method_node(
        self, registration: CommandRegistration, method_name: str
    ) -> Optional[int]:
        """The method inside the registered command object, else the file's only one."""
        named = self._functions_named.get((registration.file_path, method_name), [])
        for fn in named:
            if registration.start_line <= fn.start and fn.end <= registration.end_line:
                return fn.node_id
        return named[0].node_id if len(named) == 1 else None

    def _add_instantiation_edges(self, conn: sqlite3.Connection) -> int:
        """Insert calls edges from instantiating functions to classes/constructors."""
        count = 0
        for edge in self.indexer.edges:
            if edge.relation != "instantiates":
                continue
            caller_id = self._enclosing_function(edge.file_path, edge.line)
            cls = self._class_node(edge.target_name, edge.file_path)
            if caller_id is None or cls is None:
                continue

            for target_id in (cls.node_id, self._method_id(cls, "constructor")):
                if target_id and self._insert_edge(conn, caller_id, target_id, "calls"):
                    count += 1
        conn.commit()
        return count

    def _add_component_edges(self, conn: sqlite3.Connection) -> int:
        """Insert calls edges from getComponent call sites to component classes."""
        count = 0
        for mapping in self.indexer.component_calls:
            cls = self._component_class(mapping.class_name, mapping.file_path)
            caller_id = self._enclosing_function(mapping.file_path, mapping.line)
            if caller_id and cls:
                if self._insert_edge(conn, caller_id, cls.node_id, "calls"):
                    count += 1
        conn.commit()
        return count

    def _add_method_call_edges(self, conn: sqlite3.Connection, relation: str) -> int:
        """Insert calls edges for the indexer's "Class.method" call sites.

        `relation` is 'property_call' (this._prop.method() on a typed
        property) or 'this_method_call' (this._method() in the same class).
        """
        count = 0
        for edge in self.indexer.edges:
            if edge.relation != relation or "." not in edge.target_name:
                continue
            class_name, method_name = edge.target_name.split(".", 1)
            cls = self._class_node(class_name, edge.file_path)
            method_id = self._method_id(cls, method_name) if cls else None
            caller_id = self._enclosing_function(edge.file_path, edge.line)
            if caller_id and method_id:
                if self._insert_edge(conn, caller_id, method_id, "calls"):
                    count += 1
        conn.commit()
        return count
