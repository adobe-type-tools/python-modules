#!/usr/bin/env python3
"""
This tool exports bare and contextual kerning from a UFO or designspace to
`makeotf`-compatible GPOS kern feature files (`kern.fea`, `ckern-pre.fea`,
and `ckern.fea`).

#### Default functionality:

-   runs `kernFeatureWriter` to write bare kerning (`kern.fea`)
-   filters glyphs against an active GlyphOrderAndAliasDB (`--goadb`)
-   emits contextual and elevation-band kerning (`ckern-pre.fea`, `ckern.fea`)

#### Optional functionality:

-   rounding emitted contextual kern values to multiples of 10 (`--round`)
-   checking compiled GPOS lookup offset headroom (`--check-built-font`)
-   splitting a named single-marked lookup root (`--split-lookup`)
-   optional project callbacks for corpus filtering and source padding

#### Usage:
```zsh

    # write bare and contextual kern feature files for a static UFO
    ckernFeatureWriter font.ufo --goadb GlyphOrderAndAliasDB

    # write bare and contextual kern feature files for a designspace
    ckernFeatureWriter font.designspace --goadb GlyphOrderAndAliasDB

    # inspect compiled GPOS offset headroom on a built font
    ckernFeatureWriter font.ufo --check-built-font font.otf

    # show all contextual and base kern options
    ckernFeatureWriter -h

```
"""

from __future__ import annotations

import argparse
import json
import plistlib
import re
import sys
import time
from pathlib import Path
from typing import Callable, Dict, List, Mapping, Sequence, Set, Tuple

import defcon
from kernFeatureWriter import UFOKernAdapter, build_parser as build_base_kern_parser, get_args, is_kerning_group, run

from . import emit_ckern
from ..io.inspect_gpos_offsets import MINIMUM_OFFSET_HEADROOM, check_built_font
from .ckern_model import (
    CONTEXTUAL_KERN_CANDIDATES_KEY,
    CONTEXTUAL_KERN_LIB_KEY,
    CONTEXTUAL_KERN_SCHEMA_VERSION,
    is_ckern_schema_version,
    validate_ckern_document,
)
from .emit_ckern import (
    CKernStats,
    FILTER_CLASS_NAME,
    OUTPUT_NAME,
    PRELUDE_NAME,
    _add_bare_rounding_differences,
    _compact_contextual_lookups,
    _fea_marks_and_classes,
    _kern_rounding_fingerprints,
    _ufo_mark_kind_inventory,
    contextual_emission_diagnostics,
    emit_designspace_ckern_fea,
    emit_ckern_fea,
    emitted_kern_value,
    format_stats,
    load_contextual_document,
)
from ..io.goadb_parser import load_shipping_glyphs
from ..cmark.stack_cap import designspace_source_padding

def tqdm_or_none():
    """The ``tqdm`` class, or None when it is not installed."""
    try:
        from tqdm import tqdm
    except ImportError:
        return None
    return tqdm
_SPEC_DOC_REPO = 'https://github.com/adobe-type-tools/python-modules'


def _spec_url(anchor: str = '') -> str:
    suffix = f'#{anchor}' if anchor else ''
    return f'{_SPEC_DOC_REPO}/blob/main/contextual/ckern/CKERN_SPEC.md{suffix}'

def _word_progress(words):
    tqdm = tqdm_or_none()
    if tqdm is None:
        print(f'Measuring writer words: {len(words)}', file=sys.stderr)
        return words
    return tqdm(words, desc='Measuring writer words', unit='word', file=sys.stderr, disable=not sys.stderr.isatty())

def _retired_referenced(inner, shipping: set[str]) -> list[str]:
    """Names the kerning source references but GOADB has retired.

    Reported so the ``KERN_FEATURE_WRITER_SPEC.md`` §7 step-3 attribution of a regenerated ``kern.fea`` has the
    filter's own account of what it removed, rather than inferring it from the
    diff.

    *Kerning source* means pair keys plus kerning-group members, which is what
    ``KERN_FEATURE_WRITER_SPEC.md`` §1.1 counted. Reference (non-kerning) groups are filtered too, but counting
    their members here would inflate the number well past the one the spec
    states — 79 rather than 20 on ``AdobeUrdu-Regular.ufo``.
    """
    referenced: set[str] = set()
    for left, right in inner.kerning().keys():
        referenced.update((left, right))
    for name, members in inner.groups().items():
        if is_kerning_group(name):
            referenced.update(members)
    live_glyphs = inner.all_glyphs()
    return sorted((name for name in referenced if name in live_glyphs and name not in shipping))

def _groups_emptied_by_filter(inner, shipping: set[str]) -> set[str]:
    """Groups the filter empties out: members in the source, none of them ship.

    The filter drops non-shipping *members*, not whole groups (see
    ``GoadbFilteredKernAdapter.groups``), so such a group
    reaches the writer empty and every pair on it is unemittable. Handed to
    ``run`` so ``KerningSanitizer`` counts those pairs instead of reporting them
    as invalid data -- Paul's ruling, 2026-09-19: ignore stranded kerning keys,
    just make the emitter not emit them. Computed from the *unfiltered* adapter,
    which is the only place the distinction exists: an absent or misspelled
    group name is not in here and still warns.

    A member has to be a glyph the UFO actually has, for the same reason
    ``_retired_referenced`` checks: a group naming a glyph that does not exist
    is malformed data, which the sanitizer reports as an extraneous glyph, and
    it is non-shipping too -- so without this it would empty out under the
    filter and be excused as unshippable.
    """
    live_glyphs = inner.all_glyphs()
    return {name for name, members in inner.groups().items() if members and all((g in live_glyphs for g in members)) and (not any((g in shipping for g in members)))}
_LOOKUP_OPEN = re.compile('^lookup (\\w+) \\{$', re.MULTILINE)

def _common_script_glyphs(font) -> set[str]:
    """Glyphs whose code points, or whose base glyph's code points, are all Common script."""
    from fontTools import unicodedata
    common = set()
    for name in font.keys():
        unicodes = font[name].unicodes
        base = name.split('.', 1)[0]
        if not unicodes and base != name and (base in font):
            unicodes = font[base].unicodes
        if unicodes and all((unicodedata.script(chr(code)) == 'Zyyy' for code in unicodes)):
            common.add(name)
    return common

def _split_ltr_shared(path: Path, glyph_names, common: set[str]) -> bool:
    """Move LTR_kerning pairs whose glyphs are all Common script into LTR_kerning_shared."""
    import io
    from fontTools.feaLib import ast
    from fontTools.feaLib.parser import Parser
    text = path.read_text(encoding='utf-8')
    source = Parser(io.StringIO('feature kern {\n' + text + '\n} kern;\n'), glyphNames=glyph_names).parse().statements[0]
    lookup = next((node for node in source.statements if isinstance(node, ast.LookupBlock) and node.name == 'LTR_kerning'), None)
    if lookup is None:
        return False
    kept, shared, mixed = ([], [], 0)
    for rule in lookup.statements:
        if isinstance(rule, ast.PairPosStatement):
            sides = [set(rule.glyphs1.glyphSet()), set(rule.glyphs2.glyphSet())]
            if all((side <= common for side in sides)):
                shared.append(rule.asFea())
                continue
            mixed += any((side & common and side - common for side in sides))
        kept.append(rule.asFea())
    if mixed:
        print(f'warning: {mixed} LTR pair(s) have a class that mixes Common-script glyphs with letters; they are not applied in Arabic text.', file=sys.stderr)
    if not shared:
        return False
    extension = ' useExtension' if lookup.use_extension else ''
    start = text.index(f'lookup LTR_kerning{extension} {{')
    end = text.index('} LTR_kerning;', start) + len('} LTR_kerning;')
    path.write_text(text[:start] + f'lookup LTR_kerning{extension} {{\n' + '\n'.join(kept) + f'\n}} LTR_kerning;\n\n# Pairs between Common-script glyphs, registered for DFLT, latn and arab.\nlookup LTR_kerning_shared{extension} {{\nlookupflag IgnoreMarks;\n' + '\n'.join(shared) + '\n} LTR_kerning_shared;' + text[end:], encoding='utf-8')
    return True

def _declared_languages(ufo_path: Path) -> dict[str, set[str]]:
    """Map each script in the UFO feature include closure to its language tags."""
    from ..io.fea_parse import _LANGUAGESYSTEM_RE, _read_fea_with_includes
    languages = {}
    for _, line, _ in _read_fea_with_includes(ufo_path / 'features.fea', resolve_includes=True):
        if (match := _LANGUAGESYSTEM_RE.match(line)):
            languages.setdefault(match.group(1), set()).add(match.group(2))
    return languages

def _register_ltr_scripts(bare: str, contextual: str, prelude: str, glyph_names, *, languages=None) -> tuple[str, str]:
    """Register LTR_kerning for DFLT and latn, retaining other roots everywhere.

    ``languages`` maps each declared script to its language tags.
    """
    import io
    from fontTools.feaLib import ast
    from fontTools.feaLib.parser import Parser
    source = Parser(io.StringIO(prelude + '\nfeature kern {\n' + bare + contextual + '\n} kern;\n'), glyphNames=glyph_names).parse()
    feature = source.statements[-1]
    roots = {}
    for node in feature.statements:
        lookup = node.lookup if isinstance(node, ast.LookupReferenceStatement) else node
        if isinstance(lookup, ast.LookupBlock) and any((not isinstance(rule, (ast.Comment, ast.LookupFlagStatement, ast.SubtableStatement)) for rule in lookup.statements)):
            roots.setdefault(lookup.name, lookup)
    if 'LTR_kerning' not in roots:
        return (bare, contextual)
    languages = languages or {}

    def language_lines(script):
        return ''.join((f'language {language} include_dflt;\n' for language in sorted(set(languages.get(script, ())) - {'dflt'})))
    latin = '\n'.join((f'lookup {name};' for name in roots))
    arabic = '\n'.join((f'lookup {name};' for name in roots if name != 'LTR_kerning'))
    return ('script DFLT;\n' + bare, contextual + '\n' + language_lines('DFLT') + '# LTR_kerning is registered only for DFLT and latn.\nscript latn;\n' + latin + '\n' + language_lines('latn') + 'script arab;\n' + arabic + '\n' + language_lines('arab'))

def _add_use_extension(path: Path, glyph_names=()) -> list[str]:
    """Give every lookup the vendored writer emitted an extension offset.

    ``kern.fea``'s bare kern lookup does not fit in GPOS's 16-bit subtable
    offset once ``ckern.fea`` is included as well: the build fails with
    ``FATAL: In feature 'kern' positioning rules cause an offset overflow
    (0x1000a) to a lookup subtable`` (measured 2026-08-26). ``useExtension``
    moves the lookup behind a 32-bit offset, which is the same fix ``KERN_FEATURE_WRITER_SPEC.md`` §8 applied to
    the contextual mark lookups.

    The basic writer emits extension lookups directly.
    This helper also accepts legacy output without extension offsets.

    Returns the lookup names patched; idempotent, and loud if the vendored
    writer's output shape changes out from under the regex.
    """
    text = path.read_text(encoding='utf-8')
    names = _LOOKUP_OPEN.findall(text)
    if not names:
        if 'useExtension {' in text:
            return []
        import io
        from fontTools.feaLib import ast
        from fontTools.feaLib.parser import Parser
        source = Parser(io.StringIO(text), glyphNames=glyph_names).parse()
        if all((isinstance(node, (ast.Comment, ast.GlyphClassDefinition)) for node in source.statements)):
            return []
        raise SystemExit(f"{path}: no `lookup NAME {{` line to add useExtension to — the vendored writer's output shape changed; see {_spec_url('6-fea-emission-and-integration-contract')}")
    path.write_text(_LOOKUP_OPEN.sub('lookup \\1 useExtension {', text), encoding='utf-8')
    return names

def _run_designspace_writer(ctx_args, pair_args, *, source_padding_factory=None) -> int:
    from fontTools.designspaceLib import DesignSpaceDocument
    from kernFeatureWriter import DesignspaceKernAdapter
    unsupported = ctx_args.round or ctx_args.context_corpus is not None or ctx_args.context_report is not None or ctx_args.pairlists or ctx_args.yb or ctx_args.proof or ctx_args.exact or (ctx_args.check_built_font is not None)
    if unsupported:
        raise ValueError('Designspace generation does not support writer supplements, rounding or compiled-font checking')
    path = Path(pair_args.input_file).resolve()
    document = DesignSpaceDocument.fromfile(path)
    if document.findDefault() is None:
        raise ValueError(f'{path}: no source at the default location')
    if any((source.layerName or source.muteKerning for source in document.sources)):
        raise ValueError(f'{path}: contextual generation requires full, unmuted UFO sources')
    adapter = DesignspaceKernAdapter(document)
    if not adapter.has_data():
        return 1
    default_path = Path(adapter.fonts[0].path)
    shipping, goadb = load_shipping_glyphs(default_path, goadb_path=Path(ctx_args.goadb) if ctx_args.goadb else None, repo_root=None)
    marks, mark_sets = _fea_marks_and_classes(default_path)
    kinds, stems = _ufo_mark_kind_inventory(default_path, mark_sets)
    if source_padding_factory is None:
        source_padding_factory = designspace_source_padding
    capacity, master_marks, master_families, reason = source_padding_factory(adapter.fonts, shipping, default_path / 'features.fea', goadb)
    if capacity is not None:
        marks.update(master_marks)
        for name, members in master_families.items():
            mark_sets.setdefault(name, set()).update(members)
        for font in adapter.fonts[1:]:
            master_kinds, master_stems = _ufo_mark_kind_inventory(Path(font.path), master_families)
            for name, members in master_kinds.items():
                kinds.setdefault(name, set()).update(members)
            for name, families in master_stems.items():
                stems.setdefault(name, set()).update(families)
    prelude = []
    text, stats = emit_designspace_ckern_fea(adapter, shipping, mark_glyphs=marks, mark_class_members=mark_sets, mark_kind_classes=kinds, mark_stems=stems, standalone=False, prelude=prelude, regeneration_flags=['-g', str(goadb), *(argument for name in ctx_args.split_lookup for argument in ('--split-lookup', name))], split_lookups=ctx_args.split_lookup, source_padding=capacity)
    stats.source_padding = {'enabled': True, **capacity.counts} if capacity is not None else {'enabled': False, 'reason': reason}
    output = Path(pair_args.output_name)
    output = output if output.is_dir() else path.parent / output
    directory = output if output.is_dir() else output.parent
    run(GoadbFilteredKernAdapter(adapter, shipping), pair_args, verbose=ctx_args.verbose)
    (directory / PRELUDE_NAME).write_text('\n'.join(prelude) + '\n', encoding='utf-8')
    (directory / OUTPUT_NAME).write_text(text, encoding='utf-8')
    for line in format_stats(stats, verbose=ctx_args.verbose):
        print(line, file=sys.stderr)
    return 0

def run_ufo_generation(ctx_args, pair_args, ufo_path: Path) -> int:
    shipping, resolved_goadb = load_shipping_glyphs(ufo_path, goadb_path=Path(ctx_args.goadb) if ctx_args.goadb else None, repo_root=None)
    context_filter = None
    if ctx_args.context_corpus is not None:
        if sys.stderr.isatty():
            print('Filtering contextual kerning against corpus words...', file=sys.stderr)
        try:
            if ctx_args.supplements is None:
                raise ValueError('Corpus filtering requires a project context-filter callback')
            context_filter = ctx_args.supplements.build_context_filter(ufo_path, resolved_goadb, ctx_args)
        except (OSError, ValueError) as exc:
            print(f'error: {exc}', file=sys.stderr)
            return 1
    writer_options = ctx_args.supplements.writer_supplement_regeneration_flags(ctx_args) if ctx_args.supplements is not None else ['--round'] if ctx_args.round else []
    for name in ctx_args.split_lookup:
        writer_options.extend(['--split-lookup', name])
    regeneration_flags = []
    if context_filter is not None:
        context_filter.document['writer_options'] = writer_options
        context_filter.document['supplemental_words'] = [str(path.resolve()) for path in ctx_args.context_words]
        evidence = context_filter.document
        regeneration_flags.extend(['-c', evidence['corpus'], '-g', evidence['shaping']['goadb']])
    else:
        regeneration_flags.extend(['-g', str(resolved_goadb)])
    regeneration_flags.extend(writer_options)
    if ctx_args.context_words:
        regeneration_flags.extend(['--context-words', *(str(path.resolve()) for path in ctx_args.context_words)])
    if context_filter is not None and context_filter.document['unshapable_words']:
        print(f"warning: {len(context_filter.document['unshapable_words'])} corpus words could not be shaped by the UFO; details are available in --context-report", file=sys.stderr)
    inner = UFOKernAdapter(defcon.Font(str(ufo_path)))
    if not inner.has_data():
        return 1
    retired = _retired_referenced(inner, shipping)
    adapter = GoadbFilteredKernAdapter(inner, shipping)
    try:
        document = load_contextual_document(ufo_path)
        if 'compensations' in document:
            raise ValueError(f"{ufo_path / 'lib.plist'}: {CONTEXTUAL_KERN_LIB_KEY} contains 'compensations'; stored automatic corrections are unsupported.")
        if sys.stderr.isatty():
            print('Rendering contextual kerning and writer supplements...', file=sys.stderr)
        prepared = prepare_ckern_fea(ufo_path, adapter.groups(), shipping, **ctx_args.supplements.writer_supplement_options(ctx_args) if ctx_args.supplements is not None else {}, **ctx_args.supplements.contextual_callbacks() if ctx_args.supplements is not None else {}, context_filter=context_filter, goadb_path=resolved_goadb, regeneration_flags=regeneration_flags, split_lookups=ctx_args.split_lookup, progress=_word_progress)
    except (OSError, ValueError) as exc:
        print(f'error: {exc}', file=sys.stderr)
        return 1
    if sys.stderr.isatty():
        print('Writing bare kerning...', file=sys.stderr)
    run(adapter, pair_args, groups_emptied_by_filter=_groups_emptied_by_filter(inner, shipping), verbose=ctx_args.verbose, retired_glyphs=retired)
    output_path = adapter.path().parent / pair_args.output_name
    if ctx_args.verbose:
        print(f'GOADB: {resolved_goadb} ({len(shipping)} active production names)')
        if retired:
            print(f"Filtered {len(retired)} retired glyph(s) referenced by kerning source: {', '.join(retired)}")
        else:
            print('No retired glyphs are referenced by the kerning source.')
    _split_ltr_shared(output_path, adapter.all_glyphs(), _common_script_glyphs(inner.f))
    patched = _add_use_extension(output_path, adapter.all_glyphs())
    if patched and ctx_args.verbose:
        print(f"useExtension added to lookup(s): {', '.join(patched)}")
    target, text, alef_text, proof_text, stats, prelude_text = prepared
    bare = output_path.read_text(encoding='utf-8')
    bare, text = _register_ltr_scripts(bare, text, prelude_text, adapter.all_glyphs(), languages=_declared_languages(ufo_path))
    output_path.write_text(bare, encoding='utf-8')
    prepared = (target, text, alef_text, proof_text, stats, prelude_text)
    ctx_path, ctx_stats = write_ckern_fea(ufo_path, adapter.groups(), shipping, prepared=prepared)
    print(json.dumps({'generation_seconds': ctx_stats.generation_seconds, 'compaction_merged': ctx_stats.compaction_merged, 'compaction_duplicates': ctx_stats.compaction_duplicates, 'redundant_authored_rules': len(ctx_stats.redundant_rules)}, sort_keys=True))
    for line in format_stats(ctx_stats, verbose=ctx_args.verbose):
        print(line, file=sys.stdout if ctx_args.verbose else sys.stderr)
    if ctx_args.context_report is not None:
        report = {'corpus': ctx_stats.context_filter_source, 'retained_families': ctx_stats.context_filter_kept, 'omitted_families': ctx_stats.context_filter_dropped, 'padding_rules_avoided': ctx_stats.context_filter_padding_avoided, 'compaction_merged': ctx_stats.compaction_merged, 'compaction_duplicates': ctx_stats.compaction_duplicates, 'compaction_counts': ctx_stats.compaction_counts, 'emission': ctx_stats.emission_diagnostics}
        ctx_args.context_report.write_text(json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2) + '\n', encoding='utf-8')
    if context_filter is not None:
        print(f'Context filter: retained {len(ctx_stats.context_filter_kept)} families; omitted {len(ctx_stats.context_filter_dropped)}; avoided {ctx_stats.context_filter_padding_avoided} padding candidates')
    outputs = [output_path, ctx_path]
    if ctx_args.proof:
        outputs.append(ctx_path.parent / 'ckern-proof.txt')
    print('Wrote ' + ', '.join((str(path) for path in outputs)))
    return 0

class CtxKernAdapterError(ValueError):
    """The supplied document cannot enter the contextual-kern emission boundary."""
_SCHEMA_VERSION_KEY = 'schemaVersion'
_CANDIDATES_KEY = CONTEXTUAL_KERN_CANDIDATES_KEY

def emit_ckern_document_fea(document: Mapping[str, object], groups: Dict[str, Sequence[str]], shipping: Set[str], *, ufo_name: str, mark_glyphs: Set[str]=frozenset(), mark_class_members: Dict[str, Set[str]] | None=None, mark_kind_classes: Mapping[str, Set[str]] | None=None, mark_stems: Mapping[str, Set[str]] | None=None, context_class_members: Mapping[str, Sequence[str]] | None=None, authoring_groups: Dict[str, Sequence[str]] | None=None, length_first: bool | None=None, pair_path_first: bool | None=None, standalone: bool=True, prelude: list[str] | None=None, context_filter=None, source_padding=None, autokern: bool=False, autokern_optimizer: Callable[..., Tuple[str, dict]] | None=None, reference: bool=False, regeneration_flags: Sequence[str] | None=None, split_lookups: Sequence[str]=(), variable_records: Mapping[int, Tuple[str, str, str, str]] | None=None) -> Tuple[str, CKernStats]:
    """Validate and emit a contextual slot document without a Schema 2 conversion.

    The model enforces the ``CONTEXTUAL_KERNING_SLOTS.md`` storage invariants. The mark set supplies
    the interior-slot predicate required for non-adjacent pair roles. A
    ``valueInvalid`` candidate remains preserved data, not an emittable rule.

    **No token resolver is supplied here, deliberately.** An unresolvable
    context token is a per-rule fact, and this is the emission boundary, where
    ``KERN_FEATURE_WRITER_SPEC.md`` §10.2.2's policy holds: a build input that
    grew one bad row loses that row loudly — on ``CKernStats.dropped_token`` —
    rather than failing to produce a file. ``validator.py`` is the reader that
    resolves tokens and reports them as errors
    (``validator.py:367``), and the authoring and conversion writers are the
    ones that refuse.
    """
    if not isinstance(document, Mapping) or not is_ckern_schema_version(document.get(_SCHEMA_VERSION_KEY)):
        raise CtxKernAdapterError(f'{CONTEXTUAL_KERN_LIB_KEY} source document must declare schemaVersion: {CONTEXTUAL_KERN_SCHEMA_VERSION}')
    candidates = document.get(_CANDIDATES_KEY)
    if not isinstance(candidates, list):
        raise CtxKernAdapterError(f'{CONTEXTUAL_KERN_LIB_KEY} document {_CANDIDATES_KEY!r} must be a list')
    validate_ckern_document(document, is_mark_token=lambda token: token in mark_glyphs or (mark_kind_classes is not None and token in mark_kind_classes and bool(mark_kind_classes[token]) and (set(mark_kind_classes[token]) <= mark_glyphs)))
    for ordinal, candidate in enumerate(candidates):
        if isinstance(candidate, Mapping) and candidate.get('valueInvalid'):
            raise CtxKernAdapterError(f'Contextual-kern rule {ordinal} has valueInvalid and cannot be emitted')
    return emit_ckern_fea(dict(document), groups, shipping, ufo_name=ufo_name, mark_glyphs=mark_glyphs, mark_class_members=mark_class_members, mark_kind_classes=mark_kind_classes, mark_stems=mark_stems, context_class_members=context_class_members, authoring_groups=authoring_groups, length_first=length_first, pair_path_first=pair_path_first, standalone=standalone, prelude=prelude, context_filter=context_filter, source_padding=source_padding, autokern=autokern, autokern_optimizer=autokern_optimizer, reference=reference, regeneration_flags=regeneration_flags, split_lookups=split_lookups, variable_records=variable_records)

def prepare_ckern_fea(ufo_path: Path, groups: Dict[str, Sequence[str]], shipping: Set[str], out_path: Path | None=None, *, pairlists: Sequence[Path]=(), yb: bool=False, proof: bool=False, yb_raise: bool=False, proof_uncovered: bool=False, yb_exact: bool=False, context_filter=None, goadb_path: Path | None=None, reference: bool=False, regeneration_flags: Sequence[str] | None=None, split_lookups: Sequence[str]=(), progress=None, source_padding_factory=None, pack_lookups=None, extra_artifacts=None, preserve_lookups=None) -> Tuple[Path, str, str | None, str | None, CKernStats, str]:
    """Validate and render every contextual artifact without publishing files."""
    started = time.perf_counter()
    if (yb or proof) and (not pairlists):
        raise ValueError('--yb and --proof require --pairlists FILE [FILE ...]')
    if yb_raise and (not yb):
        raise ValueError('--yb-raise requires --yb')
    if proof_uncovered and (not proof):
        raise ValueError('--proof-uncovered requires --proof')
    doc = load_contextual_document(ufo_path)
    marks, mark_sets = _fea_marks_and_classes(ufo_path)
    kind_classes, mark_stems = _ufo_mark_kind_inventory(ufo_path, mark_sets)
    groups_path = ufo_path / 'groups.plist'
    authoring_groups = plistlib.loads(groups_path.read_bytes()) if groups_path.exists() else {}
    if not isinstance(authoring_groups, dict):
        raise ValueError(f'{groups_path}: groups must be a dictionary')
    prelude: List[str] = []
    source_padding, padding_reason = source_padding_factory(ufo_path, shipping, doc, authoring_groups, marks, kind_classes, goadb_path, yb_raise=yb_raise) if source_padding_factory is not None else (None, '')
    text, stats = emit_ckern_document_fea(doc, groups, shipping, ufo_name=ufo_path.name, mark_glyphs=marks, mark_class_members=mark_sets, mark_kind_classes=kind_classes, mark_stems=mark_stems, authoring_groups=authoring_groups, standalone=False, prelude=prelude, context_filter=context_filter, source_padding=source_padding, reference=reference, regeneration_flags=regeneration_flags, split_lookups=split_lookups)
    stats.source_padding = {'enabled': True, **source_padding.counts} if source_padding is not None else {'enabled': False, 'reason': padding_reason}
    _add_bare_rounding_differences(ufo_path, groups, shipping, stats)
    prelude_text = '\n'.join(prelude) + '\n'
    expected_declarations = int(bool(set(groups.get(FILTER_CLASS_NAME, ())) & shipping))
    if prelude_text.count(f'@{FILTER_CLASS_NAME} = [') != expected_declarations:
        raise ValueError('contextual kern writer did not declare the mark admission vocabulary')
    target = out_path or ufo_path.parent / OUTPUT_NAME
    alef_text = None
    proof_text = None
    if yb or proof:
        if extra_artifacts is None:
            raise ValueError('Yeh Barree and proof output require project callbacks')
        yb_text, alef_text, proof_text = extra_artifacts(ufo_path, shipping, doc, stats, pairlists, yb=yb, proof=proof, yb_raise=yb_raise, proof_uncovered=proof_uncovered, yb_exact=yb_exact, progress=progress)
        if yb:
            text += '\n' + yb_text
    if not yb and preserve_lookups is not None:
        preserved = preserve_lookups(target)
        if preserved:
            text += '\n' + preserved
    prelude_lines = prelude_text.count('\n')
    compacted = (prelude_text + text if reference else _compact_contextual_lookups(prelude_text + text, shipping, stats, allow_nonadjacent=context_filter is not None)).splitlines(keepends=True)
    prelude_text, text = (''.join(compacted[:prelude_lines]), ''.join(compacted[prelude_lines:]))
    packing = None
    if not reference and pack_lookups is not None:
        prelude_text, text, packing = pack_lookups(prelude_text, text, shipping)
    stats.emission_diagnostics = contextual_emission_diagnostics(prelude_text + text, shipping)
    if packing is not None:
        stats.emission_diagnostics['authored_packing'] = packing
    stats.generation_seconds = time.perf_counter() - started
    return (target, text, alef_text, proof_text, stats, prelude_text)

def write_ckern_fea(ufo_path: Path, groups: Dict[str, Sequence[str]], shipping: Set[str], out_path: Path | None=None, *, prepared: Tuple[Path, str, str | None, str | None, CKernStats, str] | None=None, pairlists: Sequence[Path]=(), yb: bool=False, proof: bool=False, yb_raise: bool=False, proof_uncovered: bool=False, yb_exact: bool=False, context_filter=None, goadb_path: Path | None=None) -> Tuple[Path, CKernStats]:
    if prepared is not None:
        load_contextual_document(ufo_path)
    target, text, alef_text, proof_text, stats, prelude_text = prepare_ckern_fea(ufo_path, groups, shipping, out_path, pairlists=pairlists, yb=yb, proof=proof, yb_raise=yb_raise, proof_uncovered=proof_uncovered, yb_exact=yb_exact, context_filter=context_filter, goadb_path=goadb_path) if prepared is None else prepared
    (target.parent / PRELUDE_NAME).write_text(prelude_text, encoding='utf-8')
    if alef_text is not None:
        (target.parent / 'alef-ef-ctx.fea').write_text(alef_text, encoding='utf-8')
    if proof_text is not None:
        (target.parent / 'ckern-proof.txt').write_text(proof_text, encoding='utf-8')
    target.write_text(text, encoding='utf-8')
    (target.parent / 'ckern-rounding.json').write_text(json.dumps({'step': stats.rounding_step, 'basis': 'joint winner outcomes; authored-to-effective difference in FEA field order', 'gaps': stats.rounding_gap_differences, 'unproved_pairs': stats.rounding_proof_limits, 'input_sha256': _kern_rounding_fingerprints(ufo_path)}, indent=2, ensure_ascii=True) + '\n', encoding='utf-8')
    return (target, stats)

class GoadbFilteredKernAdapter:
    """Wrap a ``KernAdapter`` so only active GOADB production names are visible.

    Glyph/group data is filtered; scalar value formatting uses the shared
    emission rounding policy. ``KerningSanitizer`` handles invalid pairs:

    * ``all_glyphs`` / ``glyph_order`` — a retired glyph disappears from the
      glyph set, so every pair naming it directly lands in the sanitizer's
      ``invalid_pairs`` and is dropped *and* printed. No pair filtering here.
    * ``groups`` — dead **members** are dropped, not whole groups. The
      sanitizer also drops only the bad member since vendored delta (9)
      (``docs/upstream/README.md`` row 12). A group that empties out is
      passed through as-is: the sanitizer reports ``group X is empty`` and
      drops it along with its pairs, which is the diagnostic we want.

    Non-kerning (reference) groups are filtered on the same rule, but nothing
    in v1 observes it: the writer reads ``reference_groups`` only to decide
    whether a pair takes RTL value syntax (``kernFeatureWriter.py:815``), never
    to emit a class. Filtering them anyway is what makes the adapter present one
    consistent view of liveness, and it is what ``KERN_FEATURE_WRITER_SPEC.md`` §10 (v2) needs — there the
    ``EKERN_*`` reference groups *are* emitted, into ``ckern.fea``.
    """

    def __init__(self, inner, shipping_glyphs: Set[str]):
        self._inner = inner
        self._shipping = shipping_glyphs

    def all_glyphs(self) -> Set[str]:
        return {name for name in self._inner.all_glyphs() if name in self._shipping}

    def glyph_order(self) -> Dict[str, int]:
        return {name: order for name, order in self._inner.glyph_order().items() if name in self._shipping}

    def groups(self) -> Dict[str, List[str]]:
        return {name: [g for g in members if g in self._shipping] for name, members in self._inner.groups().items()}

    def kerning(self):
        return self._inner.kerning()

    def has_data(self) -> bool:
        return self._inner.has_data()

    def has_locations(self) -> bool:
        return self._inner.has_locations()

    def get_locations(self, userUnits=False):
        return self._inner.get_locations(userUnits)

    def postscript_font_name(self):
        return self._inner.postscript_font_name()

    def path(self) -> Path:
        return self._inner.path()

    def merge_values(self, v_fallback, v_exception):
        return self._inner.merge_values(v_fallback, v_exception)

    def value_string(self, value, rtl=False) -> str:
        if self.has_locations():
            return self._inner.value_string([None if master is None else emitted_kern_value(master) for master in value], rtl=rtl)
        return self._inner.value_string(emitted_kern_value(value), rtl=rtl)

    def below_minimum(self, value, minimum) -> bool:
        return self._inner.below_minimum(value, minimum)

    def value_is_zero(self, value) -> bool:
        return self._inner.value_is_zero(value)


def _add_ctx_arguments(target, supplements=None):
    if supplements is not None:
        supplements.add_writer_supplement_arguments(target)
    target.add_argument(
        "--goadb", "-g", metavar="PATH",
        help="GlyphOrderAndAliasDB path for active glyph filtering",
    )
    target.add_argument(
        "--context-corpus", "-c", type=Path, metavar="JSON",
        help="corpus JSON path for contextual reach filtering (requires supplement callback)",
    )
    target.add_argument(
        "--context-words", type=Path, nargs="+", default=(), metavar="FILE",
        help="word-list files used with --context-corpus",
    )
    target.add_argument(
        "--context-report", type=Path, metavar="JSON",
        help="output path for the contextual reach report JSON",
    )
    target.add_argument(
        "--check-built-font", type=Path, metavar="OTF",
        help="inspect GPOS lookup offset headroom in a compiled font and exit",
    )
    target.add_argument(
        "--minimum-headroom", type=int, default=MINIMUM_OFFSET_HEADROOM, metavar="INT",
        help=f"minimum GPOS 16-bit offset headroom in bytes (default: {MINIMUM_OFFSET_HEADROOM})",
    )
    target.add_argument(
        "--split-lookup", action="append", default=[], metavar="NAME",
        help="split a named single-marked root into chunks of at most 1,000 rules",
    )
    target.add_argument(
        "--round", action="store_true",
        help="round emitted contextual kern values to multiples of 10",
    )
    target.add_argument(
        "--verbose", "-v", action="store_true",
        help="print detailed GPOS offset and generation diagnostics",
    )


def _package_version() -> str:
    from importlib.metadata import PackageNotFoundError, version
    try:
        return version("afdko-python-modules")
    except PackageNotFoundError:
        return "unknown"


def _build_help_parser(supplements=None):
    parser = argparse.ArgumentParser(
        prog="ckernFeatureWriter",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {_package_version()}",
    )
    base = build_base_kern_parser()
    for action in base._actions:
        if action.option_strings:
            continue
        parser._add_action(action)
    ctx_group = parser.add_argument_group("contextual kern options")
    _add_ctx_arguments(ctx_group, supplements=supplements)
    base_group = parser.add_argument_group("base kern options (inherited from kernFeatureWriter)")
    for action in base._actions:
        if not action.option_strings or "-h" in action.option_strings or "--version" in action.option_strings:
            continue
        base_group._add_action(action)
    return parser


def _parse_ctx_args(argv, supplements=None):
    if "-h" in argv or "--help" in argv:
        _build_help_parser(supplements=supplements).print_help()
        raise SystemExit(0)
    if "--version" in argv:
        print(f"ckernFeatureWriter {_package_version()}")
        raise SystemExit(0)
    parser = argparse.ArgumentParser(add_help=False)
    parser.set_defaults(
        pairlists=(), yb=False, proof=False, yb_raise=False,
        proof_uncovered=False, exact=False, keep_yb=False, supplements=supplements,
    )
    _add_ctx_arguments(parser, supplements=supplements)
    options, remaining = parser.parse_known_args(argv)
    if not 0 <= options.minimum_headroom <= 65535:
        parser.error("--minimum-headroom must be between zero and 65535")
    if options.context_corpus is not None and options.check_built_font:
        parser.error("corpus filtering is a feature-generation operation")
    if options.context_corpus is None and options.context_words:
        parser.error("context shaping options require --context-corpus")
    if supplements is not None:
        supplements.validate_writer_supplement_arguments(
            parser, options, help_requested=False,
        )
    return options, remaining


def main(argv=None, *, supplements=None):
    """Run the writer; project callbacks are explicit and optional."""
    raw = list(sys.argv[1:] if argv is None else argv)
    options, remaining = _parse_ctx_args(raw, supplements)
    previous = emit_ckern.KERN_VALUES_ROUND
    emit_ckern.KERN_VALUES_ROUND = options.round
    try:
        pair_args = get_args(remaining)
        path = Path(pair_args.input_file)
        if options.check_built_font is not None:
            check_built_font(
                options.check_built_font, path, verbose=options.verbose,
                minimum_headroom=options.minimum_headroom,
            )
            return 0
        if path.suffix.lower() == ".designspace":
            return _run_designspace_writer(options, pair_args)
        return run_ufo_generation(options, pair_args, path)
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        emit_ckern.KERN_VALUES_ROUND = previous


if __name__ == "__main__":
    raise SystemExit(main())
