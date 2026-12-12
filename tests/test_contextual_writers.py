import ast
import importlib
from pathlib import Path
import sys

import defcon
from fontTools.feaLib.builder import addOpenTypeFeaturesFromString
from fontTools.ttLib import TTFont
import pytest

import contextual
from contextual.ckern.ckernFeatureWriter import main as kern_main
from contextual.cmark.cmarkFeatureWriter import main as mark_main
from contextual.gsub import letter_codes
from contextual.gsub.letter_codes import load_default_joining_type_map


def _source(root):
    font = defcon.Font()
    for name in (".notdef", "A", "V", "T", "acutecomb"):
        glyph = font.newGlyph(name)
        glyph.width = 500
    font["A"].unicodes = [ord("A")]
    font["V"].unicodes = [ord("V")]
    font["T"].unicodes = [ord("T")]
    font["acutecomb"].unicodes = [0x301]
    font["A"].appendAnchor({"name": "top", "x": 250, "y": 700})
    font["acutecomb"].appendAnchor({"name": "_top", "x": 0, "y": 0})
    font.groups["COMBINING_MARKS"] = ["acutecomb"]
    font.kerning["A", "V"] = -40
    font.lib["com.adobe.type.cKern"] = {
        "schemaVersion": 1,
        "candidates": [{
            "slots": ["A", "V", "T"], "kern1Index": 0, "kern2Index": 1,
            "value": {"xPlacement": 0, "yPlacement": 0, "xAdvance": -20, "yAdvance": 0},
        }],
    }
    font.features.text = "languagesystem DFLT dflt;\n"
    path = root / "Test.ufo"
    font.save(path)
    goadb = root / "GlyphOrderAndAliasDB"
    goadb.write_text("".join(f"{name}\t{name}\n" for name in font.keys()))
    return path, goadb


def test_contextual_package_has_no_checkout_imports_or_path_mutation():
    before = list(sys.path)
    package = Path(contextual.__file__).parent
    for path in sorted(package.rglob("*.py")):
        rel = path.relative_to(package.parent).with_suffix("")
        mod_name = ".".join(rel.parts[:-1] if rel.name == "__init__" else rel.parts)
        importlib.import_module(mod_name)
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.ImportFrom) and not node.level:
                assert not (node.module or "").startswith(("scripts", "paths_config", "yb_width", "config"))
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                assert ast.unparse(node.func) not in {"sys.path.insert", "sys.path.append"}
    assert sys.path == before
    assert load_default_joining_type_map()[0x0628] == "D"


@pytest.mark.parametrize("flat_bundle", [False, True])
def test_joining_data_location(tmp_path, monkeypatch, flat_bundle):
    module_path = tmp_path / ("lib" if flat_bundle else "contextual/gsub") / "letter_codes.py"
    data_path = (
        module_path.parent / "DerivedJoiningType.txt"
        if flat_bundle
        else tmp_path / "contextual/io/DerivedJoiningType.txt"
    )
    data_path.parent.mkdir(parents=True)
    data_path.write_text("0628 ; D # ARABIC LETTER BEH\n", encoding="utf-8")
    monkeypatch.setattr(letter_codes, "__file__", str(module_path))
    assert letter_codes.default_derived_joining_type_path() == data_path


def test_contextual_clis_emit_compilable_kern_and_marks(tmp_path):
    path, goadb = _source(tmp_path)
    assert kern_main([str(path), "-g", str(goadb)]) == 0
    assert mark_main([str(path), "--goadb", str(goadb), "-t", "-c", "-m"]) == 0
    font = TTFont()
    font.setGlyphOrder([".notdef", "A", "V", "T", "acutecomb"])
    addOpenTypeFeaturesFromString(
        font,
        "languagesystem DFLT dflt;\n"
        "include (markclasses.fea);\ninclude (cmark-pre.fea);\n"
        "include (ckern-pre.fea);\n"
        "feature kern { include (kern.fea); include (ckern.fea); } kern;\n"
        "feature mark { include (mark.fea); include (cmark.fea); } mark;\n"
        "feature mkmk { include (mkmk.fea); } mkmk;\n",
        filename=str(tmp_path / "features.fea"),
    )
    assert font["GPOS"].compile(font)
    assert "A V" in (tmp_path / "kern.fea").read_text()
    assert "T" in (tmp_path / "ckern.fea").read_text()


def test_mark_dry_run_does_not_replace_outputs(tmp_path):
    path, goadb = _source(tmp_path)
    existing = {}
    for name in ("mark.fea", "markclasses.fea", "mkmk.fea", "cmark-pre.fea", "cmark.fea"):
        target = tmp_path / name
        target.write_text("existing output\n")
        existing[target] = (target.read_bytes(), target.stat().st_mtime_ns)
    assert mark_main([str(path), "--goadb", str(goadb), "--dry-run"]) == 0
    assert {target: (target.read_bytes(), target.stat().st_mtime_ns) for target in existing} == existing


def test_corpus_filter_requires_an_explicit_project_callback(tmp_path, capsys):
    path, goadb = _source(tmp_path)
    target = tmp_path / "kern.fea"
    target.write_text("existing output\n")
    assert kern_main([str(path), "-g", str(goadb), "-c", str(tmp_path / "corpus.json")]) == 1
    assert "callback" in capsys.readouterr().err
    assert target.read_text() == "existing output\n"


def test_fresh_trigger_oracle_requires_explicit_audit_callback(tmp_path):
    from contextual.cmark.anchor_trigger_oracle import TriggerOracle

    features = tmp_path / "features.fea"
    features.write_text("languagesystem DFLT dflt;\n")
    binary = tmp_path / "Test.otf"
    binary.write_bytes(b"freshness probe")
    import os
    newer = features.stat().st_mtime + 10
    os.utime(binary, (newer, newer))
    with pytest.raises(ValueError, match="oracle_factory"):
        TriggerOracle.build(otf_path=binary, fea_path=features, goadb_path=None)


def test_full_context_split_keeps_competing_rules_together():
    from contextual.ckern.emit_ckern import _emit_split_lookup

    rules = [
        "pos x a' <-30 0 -30 0> b;",
        "pos a' <-10 0 -10 0> b;",
        "pos a' <-20 0 -20 0> c;",
    ]
    text = "\n".join(_emit_split_lookup("CTX", "IgnoreMarks", rules, max_rules=2))
    first, second = text.split("\n\n")
    assert all(rule in first for rule in rules[:2])
    assert rules[2] in second
    assert "\n".join(_emit_split_lookup("CTX", "IgnoreMarks", rules)).count("lookupflag") == 1
    with pytest.raises(ValueError, match="overlapping rule component"):
        _emit_split_lookup("CTX", "IgnoreMarks", rules, max_rules=1)
    with pytest.raises(ValueError, match="exactly one marked glyph"):
        _emit_split_lookup("CTX", "IgnoreMarks", ["pos a' 10 b';", "pos c' 20 d';"], max_rules=1)


def test_designspace_source_padding_uses_the_canonical_mark_kind_module(tmp_path):
    from contextual.cmark.stack_cap import designspace_source_padding

    path, goadb = _source(tmp_path)
    font = defcon.Font(path)
    capacity, marks, _families, reason = designspace_source_padding(
        [font], set(font.keys()), path / "features.fea", goadb,
    )
    assert capacity is not None, reason
    assert marks == {"acutecomb"}


def test_designspace_generation_uses_project_padding_factory(tmp_path, capsys):
    from fontTools.designspaceLib import AxisDescriptor, DesignSpaceDocument, SourceDescriptor
    from contextual.ckern.ckernFeatureWriter import _parse_ctx_args, _run_designspace_writer
    from kernFeatureWriter import get_args

    path, goadb = _source(tmp_path)
    document = DesignSpaceDocument()
    axis = AxisDescriptor()
    axis.name, axis.tag = "weight", "wght"
    axis.minimum, axis.default, axis.maximum = 0, 0, 1000
    document.addAxis(axis)
    for weight in (0, 1000):
        source = SourceDescriptor()
        source.path, source.name = str(path), f"W{weight}"
        source.location = {"weight": weight}
        document.addSource(source)
    designspace = tmp_path / "Test.designspace"
    document.write(designspace)
    ctx_args, remaining = _parse_ctx_args([str(designspace), "-g", str(goadb)])
    calls = []

    def padding(fonts, shipping, features, order):
        calls.append((len(fonts), shipping, features, order))
        return None, set(), {}, "project capacity evidence"

    assert _run_designspace_writer(
        ctx_args, get_args(remaining), source_padding_factory=padding,
    ) == 0
    assert calls == [(2, set(defcon.Font(path).keys()), path / "features.fea", goadb)]
    assert "project capacity evidence" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("entry", "ctx_flag", "base_flag"),
    [
        (kern_main, "--check-built-font", "--min_value"),
        (mark_main, "--cmark_pre_file", "--trim_tags"),
    ],
)
def test_contextual_cli_help_is_unified(entry, ctx_flag, base_flag, capsys):
    with pytest.raises(SystemExit) as exc:
        entry(["--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert out.count("usage:") == 1
    assert ctx_flag in out
    assert base_flag in out


@pytest.mark.parametrize(
    ("entry", "prog"),
    [
        (kern_main, "ckernFeatureWriter"),
        (mark_main, "cmarkFeatureWriter"),
    ],
)
def test_contextual_cli_version(entry, prog, capsys):
    with pytest.raises(SystemExit) as exc:
        entry(["--version"])
    assert exc.value.code == 0
    assert capsys.readouterr().out.startswith(f"{prog} ")


def test_cmark_kebab_aliases_and_error_return(tmp_path, capsys):
    path, goadb = _source(tmp_path)
    pre_out = tmp_path / "custom-pre.fea"
    ctx_out = tmp_path / "custom-ctx.fea"
    assert mark_main([
        str(path), "--goadb", str(goadb),
        "--cmark-pre-file", str(pre_out),
        "--cmark-file", str(ctx_out),
    ]) == 0
    assert pre_out.exists() and ctx_out.exists()
    missing_goadb = tmp_path / "does-not-exist-goadb"
    assert mark_main([str(path), "--goadb", str(missing_goadb)]) == 1
    assert "error:" in capsys.readouterr().err
