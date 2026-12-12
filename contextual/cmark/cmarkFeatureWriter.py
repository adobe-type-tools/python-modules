#!/usr/bin/env python3
"""
This tool interprets flat and contextual anchor points within a UFO or
designspace to write `makeotf`-compatible GPOS mark feature files
(`mark.fea`, `mkmk.fea`, `markclasses.fea`, `cmark-pre.fea`, and `cmark.fea`).

#### Default functionality:

-   runs `markFeatureWriter` with split mark classes (`-c`) and mark-to-mark
    output (`-m`) enabled
-   filters glyphs against an active GlyphOrderAndAliasDB (`--goadb`)
-   resolves contextual anchors through GSUB and emits `cmark-pre.fea` and
    `cmark.fea`

#### Optional functionality:

-   overriding output filenames (`--cmark_pre_file`, `--cmark_file`)
-   disabling helper consolidation (`--no-consolidate-mark-helpers`) or
    same-aggregate mark-stack enumeration (`--no-stack-enum`)
-   running a non-writing diagnostic pass (`--dry-run`)

#### Usage:
```zsh

    # write flat and contextual mark feature files for a static UFO
    cmarkFeatureWriter font.ufo --goadb GlyphOrderAndAliasDB -t -c -m

    # run a dry run without modifying generated FEA files
    cmarkFeatureWriter font.ufo --goadb GlyphOrderAndAliasDB --dry-run

    # show all contextual and base mark options
    cmarkFeatureWriter -h

```
"""
from __future__ import annotations
import argparse
import sys
from pathlib import Path
from ..io.fea_parse import fea_header
from .emit_cmark import EmitStats, _emit_ligature_contexts, _is_contextual_anchor_name, build_mark_pre_fea
from ..io.goadb_parser import GoadbFilteredMarkAdapter, load_shipping_glyphs

from markFeatureWriter import DesignSpaceDocument, DesignspaceMarkAdapter, MarkFeatureWriter, UFOMarkAdapter, build_parser as build_base_mark_parser, get_args
import re
from collections import defaultdict
from typing import Dict, List, Tuple
_DEFAULT_MARK_PRE = 'cmark-pre.fea'
_DEFAULT_MARK_CTX = 'cmark.fea'

def _package_version() -> str:
    from importlib.metadata import PackageNotFoundError, version
    try:
        return version('afdko-python-modules')
    except PackageNotFoundError:
        return 'unknown'

def _add_ctx_arguments(target) -> None:
    helpers = target.add_mutually_exclusive_group()
    helpers.add_argument('--consolidate-mark-helpers', action='store_true', default=True, help='consolidate compatible contextual mark-base helpers (default)')
    helpers.add_argument('--no-consolidate-mark-helpers', dest='consolidate_mark_helpers', action='store_false', help='emit separate contextual mark-base helpers for baseline diffs')
    target.add_argument('--cmark_pre_file', '--cmark-pre-file', dest='cmark_pre_file', metavar='NAME', default=None, help=f'output path for top-level contextual lookup tables (default: {_DEFAULT_MARK_PRE} beside the UFO)')
    target.add_argument('--cmark_file', '--cmark-file', dest='cmark_file', metavar='NAME', default=None, help=f'output path for feature-body contextual chain lookups (default: {_DEFAULT_MARK_CTX} beside the UFO)')
    target.add_argument('--goadb', metavar='PATH', default=None, help='GlyphOrderAndAliasDB path (default: auto-detect from UFO or repo root)')
    target.add_argument('--features', metavar='PATH', default=None, help='root features.fea path for GSUB and class resolution (default: auto-detect)')
    target.add_argument('--no-stack-enum', dest='enumerate_stacks', action='store_false', default=True, help='disable same-aggregate mark-stack enumeration')
    target.add_argument('--dry-run', dest='dry_run', action='store_true', help='report bucket counts and ligature-ordinal gaps without writing files')

def _build_help_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog='cmarkFeatureWriter',
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        '--version',
        action='version',
        version=f'%(prog)s {_package_version()}',
    )
    base = build_base_mark_parser()
    for action in base._actions:
        if action.option_strings:
            continue
        parser._add_action(action)
    ctx_group = parser.add_argument_group('contextual mark options')
    _add_ctx_arguments(ctx_group)
    base_group = parser.add_argument_group('base mark options (inherited from markFeatureWriter)')
    for action in base._actions:
        if not action.option_strings or '-h' in action.option_strings or '--goadb' in action.option_strings or '--version' in action.option_strings:
            continue
        base_group._add_action(action)
    return parser

def _parse_ctx_args(argv: list[str]) -> tuple[argparse.Namespace, list[str]]:
    if '-h' in argv or '--help' in argv:
        _build_help_parser().print_help()
        raise SystemExit(0)
    if '--version' in argv:
        print(f'cmarkFeatureWriter {_package_version()}')
        raise SystemExit(0)
    pre = argparse.ArgumentParser(add_help=False)
    _add_ctx_arguments(pre)
    ctx_args, remaining = pre.parse_known_args(argv)
    return (ctx_args, remaining)

def configure_flat_writer(flat_args):
    flat_args.write_mkmk = True
    flat_args.write_classes = True
    writer = MarkFeatureWriter()
    writer.mark_file = flat_args.mark_file
    writer.mkmk_file = flat_args.mkmk_file
    writer.mkclass_file = flat_args.mkclass_file
    writer.abvm_file = flat_args.abvm_file
    writer.blwm_file = flat_args.blwm_file
    writer.mkgrp_name = flat_args.mkgrp_name
    writer.trim_tags = flat_args.trim_tags
    writer.indic_format = flat_args.indic_format
    writer.write_mkmk = flat_args.write_mkmk
    writer.write_classes = flat_args.write_classes
    return writer

def write_flat_outputs(writer, adapter, *, dry_run: bool) -> None:
    ufo_path = adapter.path()
    flat_dir = ufo_path.parent
    _flat_notes = {writer.mkclass_file: None, writer.mark_file: f'mark classes are in {writer.mkclass_file} (-c split)', writer.mkmk_file: 'mark-to-mark (mkmk) positioning'}
    _pre_mtimes = {fname: (flat_dir / fname).stat().st_mtime if (flat_dir / fname).exists() else None for fname in _flat_notes}
    if dry_run:
        adapter.anchor_glyphs()
    else:
        writer.run(adapter)
        for fname, note in _flat_notes.items():
            fpath = flat_dir / fname
            if not fpath.exists():
                continue
            if _pre_mtimes[fname] is not None and fpath.stat().st_mtime == _pre_mtimes[fname]:
                continue
            body = fpath.read_text(encoding='utf-8')
            header = fea_header(fname, ufo_name=ufo_path.name, note=note)
            fpath.write_text(f'{header}\n\n{body}', encoding='utf-8')

def main(argv: list[str] | None=None, *, base_substitutions=(), oracle_factory=None, otf_path=None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    ctx_args, flat_argv = _parse_ctx_args(raw)
    try:
        flat_args = get_args(flat_argv)
        ufo_path = Path(flat_args.input_file)
        shipping_glyphs, resolved_goadb = load_shipping_glyphs(ufo_path, goadb_path=Path(ctx_args.goadb) if ctx_args.goadb else None, repo_root=None)
        source_adapter = DesignspaceMarkAdapter(DesignSpaceDocument.fromfile(ufo_path)) if ufo_path.is_file() else UFOMarkAdapter(ufo_path)
        ligature_adapter = LigatureOrdinalMarkAdapter(source_adapter)
        adapter = GoadbFilteredMarkAdapter(ligature_adapter, shipping_glyphs)
        print('Planning contextual mark helpers...', file=sys.stderr, flush=True)
        ligature_text, ligature_count = _emit_ligature_contexts(adapter)
        has_decoded_contexts = any((_is_contextual_anchor_name(anchor.name) for glyph in adapter.anchor_glyphs().values() for anchor in glyph.anchors))
        writer = configure_flat_writer(flat_args)
        write_flat_outputs(writer, adapter, dry_run=ctx_args.dry_run)
        flat_dir = adapter.path().parent
        if has_decoded_contexts:
            pre_text, ctx_text, stats = build_mark_pre_fea(ufo_path, goadb_path=resolved_goadb, repo_root=None, enumerate_stacks=ctx_args.enumerate_stacks, consolidate_mark_helpers=ctx_args.consolidate_mark_helpers, fea_path=Path(ctx_args.features) if ctx_args.features else None, adapter=adapter, base_substitutions=base_substitutions, oracle_factory=oracle_factory, otf_path=otf_path)
        else:
            pre_text = fea_header(_DEFAULT_MARK_PRE, ufo_name=ufo_path.name) + '\n'
            ctx_text = fea_header(_DEFAULT_MARK_CTX, ufo_name=ufo_path.name) + '\n'
            stats = EmitStats()
        if ligature_text:
            pre_text += '\n' + ligature_text
        pre_out = Path(ctx_args.cmark_pre_file) if ctx_args.cmark_pre_file else flat_dir / _DEFAULT_MARK_PRE
        ctx_out = Path(ctx_args.cmark_file) if ctx_args.cmark_file else flat_dir / _DEFAULT_MARK_CTX
        if not ctx_args.dry_run:
            pre_out.parent.mkdir(parents=True, exist_ok=True)
            ctx_out.parent.mkdir(parents=True, exist_ok=True)
            pre_out.write_text(pre_text, encoding='utf-8')
            ctx_out.write_text(ctx_text, encoding='utf-8')
        gap_lines, gap_count = format_ligature_gaps(ligature_adapter.gaps, shipping_glyphs)
        if gap_lines:
            print('Ligature-ordinal anchor gaps (mark rule skipped, not emitted):')
            print('\n'.join(gap_lines))
        verb = 'Would write' if ctx_args.dry_run else 'Wrote'
        print(f'{verb} {pre_out} ({len(pre_text.splitlines())} lines) + {ctx_out} ({len(ctx_text.splitlines())} lines) — live {stats.live}, defect {stats.defect}, suppressed {stats.suppressed}, skipped unparsed {stats.skipped_unparsed}, ligature gaps {gap_count}')
        if ctx_args.dry_run:
            print('(--dry-run: nothing written)')
        print(f'Mark-base helpers: {stats.mark_base_helpers_before} -> {stats.mark_base_helpers_after}')
        print(f'Contextual ligature helpers: {ligature_count}')
        return 0
    except (OSError, ValueError) as exc:
        print(f'error: {exc}', file=sys.stderr)
        return 1

_LIGATURE_ORDINAL_RE = re.compile('^([A-Za-z]+AR)([1-9])$')

def _ordinal_suffix(n: int) -> str:
    if n == 1:
        return '1ST'
    if n == 2:
        return '2ND'
    if n == 3:
        return '3RD'
    return f'{n}TH'

def translate_ligature_ordinal(anchor_name: str) -> str:
    """``bottomAR1`` -> ``bottomAR1ST``; anchor names without the AR<n>
    ligature-ordinal shape pass through unchanged (including mark anchors,
    which never carry this suffix)."""
    m = _LIGATURE_ORDINAL_RE.match(anchor_name)
    if not m:
        return anchor_name
    stem, digit = m.groups()
    return f'{stem}{_ordinal_suffix(int(digit))}'

def _gapped_stems(glyph_anchors) -> Dict[str, List[int]]:
    """Return ``{stem: sorted present indices}`` for stems missing a lower
    component index (e.g. has index 2 but not 1) -- these must not be
    translated, see module docstring."""
    by_stem: Dict[str, set] = defaultdict(set)
    for a in glyph_anchors:
        m = _LIGATURE_ORDINAL_RE.match(a.name)
        if m:
            by_stem[m.group(1)].add(int(m.group(2)))
    gapped = {}
    for stem, indices in by_stem.items():
        if set(range(1, max(indices) + 1)) - indices:
            gapped[stem] = sorted(indices)
    return gapped

class LigatureOrdinalMarkAdapter:
    """Wrap a MarkAdapter, translating AR<n> ligature-ordinal anchor names."""

    def __init__(self, inner):
        self._inner = inner
        self.gaps: List[Tuple[str, str, List[int]]] = []

    def anchor_glyphs(self):
        from markFeatureWriter import AnchorInfo, GlyphAnchorInfo
        self.gaps = []
        translated: Dict[str, GlyphAnchorInfo] = {}
        for name, glyph in self._inner.anchor_glyphs().items():
            gapped_stems = _gapped_stems(glyph.anchors)
            for stem, indices in gapped_stems.items():
                self.gaps.append((name, stem, indices))
                print(f'WARNING: {name} has {stem}{indices} but is missing an earlier component -- skipping ligature-ordinal translation for {stem} on this glyph (fix the anchor data; a gapped sequence produces invalid MarkToLigature FEA).')
            anchors = []
            for a in glyph.anchors:
                m = _LIGATURE_ORDINAL_RE.match(a.name)
                if m and m.group(1) in gapped_stems:
                    anchors.append(a)
                else:
                    anchors.append(AnchorInfo(translate_ligature_ordinal(a.name), a.position))
            translated[name] = GlyphAnchorInfo(glyph.name, glyph.width, anchors)
        return translated

    def glyph_order(self):
        return self._inner.glyph_order()

    def groups(self):
        return self._inner.groups()

    def path(self):
        return self._inner.path()

    def unique_name(self, prefix, position):
        return self._inner.unique_name(prefix, position)

    def anchor_position_string(self, position):
        return self._inner.anchor_position_string(position)

def format_ligature_gaps(gaps: List[Tuple[str, str, List[int]]], shipping_glyphs) -> Tuple[List[str], int]:
    """Filter gap records to shipping glyphs; return (itemized lines, count).

    ``gaps`` is populated in UFO glyph-iteration order, which is neither
    stable nor alphabetical, so the shipping subset is sorted by
    ``(glyph, stem)`` here to keep the printed warning deterministic run to
    run. Excludes non-shipping (GOADB-retired) glyphs -- a gapped anchor on
    a glyph that never ships is not a production concern.
    """
    shipping_gaps = sorted((g for g in gaps if g[0] in shipping_glyphs), key=lambda g: (g[0], g[1]))
    lines = [f'  {name}: {stem} missing component(s) {[i for i in range(1, max(indices) + 1) if i not in indices]} (has {indices})' for name, stem, indices in shipping_gaps]
    return (lines, len(shipping_gaps))


if __name__ == '__main__':
    raise SystemExit(main())
