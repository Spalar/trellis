"""JsPatternIndexer: non-ASCII sources, deep nesting, import bindings."""

from __future__ import annotations

import pytest

from src.trellis.js_pattern_indexer import JsPatternIndexer

SOURCE = "class A {\n  run() { this.helper(); const g = new Graphics(); }\n}\n"


def _targets(indexer, file_path):
    return {(e.relation, e.target_name) for e in indexer.edges if e.file_path == file_path}


@pytest.mark.parametrize("comment", ["// plain", "// 주석 é — 🎨"])
def test_extraction_is_not_shifted_by_non_ascii_text(tmp_path, comment):
    path = tmp_path / "a.js"
    path.write_text(f"{comment}\n{SOURCE}", encoding="utf-8")
    indexer = JsPatternIndexer(str(tmp_path)).index([path])
    assert _targets(indexer, "a.js") == {
        ("this_method_call", "A.helper"),
        ("instantiates", "Graphics"),
    }


def test_deeply_nested_expressions_are_indexed(tmp_path):
    deep = tmp_path / "deep.js"
    deep.write_text(
        "class D {\n  run() { return " + "+".join(["this.part()"] * 3000) + "; }\n}\n",
        encoding="utf-8",
    )
    indexer = JsPatternIndexer(str(tmp_path)).index([deep])
    assert len(indexer.edges) == 3000
    assert _targets(indexer, "deep.js") == {("this_method_call", "D.part")}


def test_file_that_fails_to_analyze_is_skipped(tmp_path, monkeypatch, caplog):
    for name in ("bad.js", "good.js"):
        (tmp_path / name).write_text(SOURCE, encoding="utf-8")
    original = JsPatternIndexer._index_file

    def index_file(self, path, registrations_only=False):
        if path.name == "bad.js":
            raise RecursionError("too deep")
        original(self, path, registrations_only)

    monkeypatch.setattr(JsPatternIndexer, "_index_file", index_file)
    indexer = JsPatternIndexer(str(tmp_path)).index([tmp_path / "bad.js", tmp_path / "good.js"])
    assert {e.file_path for e in indexer.edges} == {"good.js"}
    assert "bad.js" in caplog.text


def test_import_and_require_bindings(tmp_path):
    path = tmp_path / "a.js"
    path.write_text(
        "import Def, { Named, Orig as Alias } from './m';\n"
        "const Whole = require('./w');\n"
        "const { Part, Src: Local } = require('pkg');\n"
        "const other = compute('./x');\n",
        encoding="utf-8",
    )
    assert JsPatternIndexer(str(tmp_path)).index([path]).imports["a.js"] == {
        "Def": ("./m", "default"),
        "Named": ("./m", "Named"),
        "Alias": ("./m", "Orig"),
        "Whole": ("./w", "default"),
        "Part": ("pkg", "Part"),
        "Local": ("pkg", "Src"),
    }


def test_class_map_with_renamed_keys_instantiates_the_classes(tmp_path):
    path = tmp_path / "a.js"
    path.write_text(
        "const MENUS = { shape: ShapeMenu, Crop };\nfunction make(k) { return new MENUS[k](); }\n",
        encoding="utf-8",
    )
    indexer = JsPatternIndexer(str(tmp_path)).index([path])
    assert _targets(indexer, "a.js") == {("instantiates", "ShapeMenu"), ("instantiates", "Crop")}


@pytest.mark.parametrize(
    "key, expected",
    [("CROPPER", "Cropper"), ("IMAGE_LOADER", "ImageLoader"), ("freeDrawing", "FreeDrawing")],
)
def test_component_key_to_class(tmp_path, key, expected):
    assert JsPatternIndexer(str(tmp_path))._component_key_to_class(key) == expected
