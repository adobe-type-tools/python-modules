"""Source-derived typed marks, riders and per-letter visible-mark capacities."""
from __future__ import annotations
from collections import defaultdict
from itertools import product
import io
import re
from pathlib import Path

def substitution_facts(lookups):
    """Return substitutions and ligatures from source GSUB lookup data."""
    substitutions, ligatures = ([], [])
    for lookup in lookups:
        for subtable in lookup.SubTable:
            kind = lookup.LookupType
            if kind == 7:
                kind, subtable = (subtable.ExtensionLookupType, subtable.ExtSubTable)
            if kind == 1:
                substitutions.extend(((source, (out,)) for source, out in subtable.mapping.items()))
            elif kind == 2:
                substitutions.extend(((source, tuple(out)) for source, out in subtable.mapping.items()))
            elif kind == 3:
                substitutions.extend(((source, (out,)) for source, outputs in subtable.alternates.items() for out in outputs))
            elif kind == 4:
                ligatures.extend((((first, *definition.Component), definition.LigGlyph) for first, definitions in subtable.ligatures.items() for definition in definitions))
            elif kind == 8:
                substitutions.extend(((source, (out,)) for source, out in zip(subtable.Coverage.glyphs, subtable.Substitute)))
            elif kind not in (5, 6):
                raise ValueError(f'Unsupported source GSUB lookup type: {kind}')
    return (substitutions, ligatures)

class MarkStackCap:
    """One typed-mark allowance per plane plus source-produced marks per letter."""

    def __init__(self, marks, encoded, substitutions=(), ligatures=()):
        self.marks = frozenset(marks)
        substitutions, ligatures = (tuple(substitutions), tuple(ligatures))
        mark_edges = defaultdict(set)
        typed_multi_outputs = []
        base_produced_marks = {mark for src, outs in substitutions if src not in self.marks for mark in outs[1:]}
        for source, outputs in substitutions:
            if source in self.marks:
                if not outputs or any((out not in self.marks for out in outputs)):
                    raise ValueError('A source mark substitution does not produce marks')
                if len(outputs) != 1:
                    if source not in encoded or source in outputs or source in base_produced_marks:
                        raise ValueError('A source mark substitution does not produce exactly one mark')
                    typed_multi_outputs.append(outputs)
                mark_edges[source].update(outputs)
        typed = set(encoded) & self.marks
        changed = True
        while changed:
            previous = set(typed)
            for mark in tuple(typed):
                typed.update(mark_edges[mark])
            typed.update((out for inputs, out in ligatures if out in self.marks and set(inputs) <= typed))
            changed = typed != previous
        self.typed = frozenset(typed)
        if any((out in self.marks and (not set(inputs) <= self.typed) for inputs, out in ligatures)):
            raise ValueError('A source mark ligature is outside the typed-mark closure')
        self.riders = self.marks - self.typed
        mark_closure = {}
        for mark in self.marks:
            closure, pending = ({mark}, [mark])
            while pending:
                for out in mark_edges[pending.pop()] - closure:
                    closure.add(out)
                    pending.append(out)
            mark_closure[mark] = frozenset(closure)
        carriers = defaultdict(set)
        word_count = 0

        def add_words(glyph, words):
            nonlocal word_count
            changed = False
            for word in words:
                if len(word) > 16:
                    raise ValueError('Source mark-cap closure exceeds its proof budget')
                if word not in carriers[glyph]:
                    if word_count >= 20000:
                        raise ValueError('Source mark-cap closure exceeds its proof budget')
                    carriers[glyph].add(word)
                    word_count += 1
                    changed = True
            return changed
        rewrites = []
        produced = set()
        for source, outputs in substitutions:
            if source in self.marks:
                continue
            if not outputs or outputs[0] in self.marks:
                raise ValueError('A source substitution has no single leading base')
            non_mark_count = sum((out not in self.marks for out in outputs))
            if non_mark_count > 1:
                if non_mark_count != len(outputs):
                    raise ValueError('A source substitution has no single leading base')
                if outputs[-1] != source:
                    rewrites.append((source, outputs[-1], ()))
                continue
            out, marks_after = (outputs[0], tuple((mark_closure[mark] for mark in outputs[1:])))
            rewrites.append((source, out, marks_after))
            if marks_after:
                add_words(out, (marks_after,))
                produced.update((mark for possibilities in marks_after for mark in possibilities))
        self.produced = frozenset(produced)
        changed = True
        while changed:
            changed = False
            for source, out, prefix in rewrites:
                changed |= add_words(out, (prefix + word for word in tuple(carriers.get(source, ()))))
            for inputs, out in ligatures:
                if out in self.marks:
                    continue
                choices = [tuple(carriers.get(glyph, ())) + ((),) for glyph in inputs]
                combinations = 1
                for options in choices:
                    combinations *= len(options)
                    if combinations > 20000:
                        raise ValueError('Source mark-cap closure exceeds its proof budget')
                additions = (tuple((mark for word in words for mark in word)) for words in product(*choices) if any(words))
                changed |= add_words(out, additions)
        self.carriers = {glyph: frozenset(words) for glyph, words in carriers.items() if words}
        self.typed_expansions = tuple((tuple((mark_closure[out] for out in outputs)) for outputs in typed_multi_outputs))

    def cap(self, glyphs, visible):
        """Count typed mark expansion and the largest visible decomposition in one plane."""
        visible = frozenset(visible)
        typed_cap = max((sum((bool(possibilities & visible) for possibilities in exp)) for exp in self.typed_expansions), default=0)
        typed_cap = max(int(bool(self.typed & visible)), typed_cap)
        produced = max((sum((bool(possibilities & visible) for possibilities in word)) for glyph in glyphs for word in self.carriers.get(glyph, ())), default=0)
        return typed_cap + produced

_GPOS_FEATURES = frozenset({'abvm', 'blwm', 'cpsp', 'curs', 'dist', 'halt', 'kern', 'lfbd', 'mark', 'mkmk', 'opbd', 'palt', 'rtbd', 'size', 'valt', 'vhal', 'vkrn', 'vpal'})
_BLOCK_HEADER_RE = re.compile('\\b(feature|lookup|table)\\s+([A-Za-z_][A-Za-z0-9_./-]*)(?:\\s+useExtension)?\\s*\\{')
_GPOS_STMT_RE = re.compile('(?:^|[;\\n])\\s*(?:pos|position|enum)\\b')

def _blank_preserving_lines(text, start, end):
    return ''.join(('\n' if c == '\n' else ' ' for c in text[start:end]))

def _strip_comments_and_strings(text):
    out = []
    i, n = (0, len(text))
    while i < n:
        ch = text[i]
        if ch == '#':
            while i < n and text[i] != '\n':
                out.append(' ')
                i += 1
        elif ch == '"':
            out.append(' ')
            i += 1
            while i < n and text[i] != '"':
                out.append('\n' if text[i] == '\n' else ' ')
                i += 1
            if i < n:
                out.append(' ')
                i += 1
        else:
            out.append(ch)
            i += 1
    return ''.join(out)

def _strip_inline_gpos_blocks(text):
    """Blank out top-level GPOS blocks before lexing so AFDKO variable syntax never hits feaLib."""
    clean = _strip_comments_and_strings(text)
    n = len(clean)
    blocks = []
    depth = 0
    i = 0
    while i < n:
        ch = clean[i]
        if ch == '{':
            depth += 1
            i += 1
            continue
        if ch == '}':
            depth = max(0, depth - 1)
            i += 1
            continue
        if depth == 0:
            match = _BLOCK_HEADER_RE.match(clean, i)
            if match:
                kind, name = (match.group(1), match.group(2))
                body_start = match.end()
                block_depth = 1
                j = body_start
                while j < n and block_depth > 0:
                    if clean[j] == '{':
                        block_depth += 1
                    elif clean[j] == '}':
                        block_depth -= 1
                    j += 1
                body_end = j - 1
                close_match = re.match(f'\\s*{re.escape(name)}\\s*;', clean[j:])
                block_end = j + close_match.end() if close_match else j
                blocks.append((kind, name, match.start(), body_start, body_end, block_end))
                i = block_end
                continue
        i += 1
    stripped_lookups = set()
    spans = []
    for kind, name, start, body_start, body_end, end in blocks:
        body = clean[body_start:body_end]
        if kind == 'table' and name == 'GPOS':
            spans.append((start, end))
        elif kind == 'lookup' and _GPOS_STMT_RE.search(body):
            stripped_lookups.add(name)
            spans.append((start, end))
    for kind, name, start, body_start, body_end, end in blocks:
        if kind != 'feature':
            continue
        body = clean[body_start:body_end]
        refs_stripped = bool(stripped_lookups) and any((re.search(f'\\blookup\\s+{re.escape(lkp)}\\s*;', body) for lkp in stripped_lookups))
        if name in _GPOS_FEATURES or _GPOS_STMT_RE.search(body) or refs_stripped:
            spans.append((start, end))
    for start, end in sorted(spans, reverse=True):
        text = text[:start] + _blank_preserving_lines(text, start, end) + text[end:]
    return text

def _load_sanitized_fea(fea_path, include_dir, excluded, seen=None):
    """Load FEA text, stripping inline GPOS blocks and excluded includes recursively."""
    from fontTools.feaLib.error import FeatureLibError
    from fontTools.feaLib.lexer import Lexer
    fea_path = Path(fea_path)
    resolved = fea_path.resolve()
    seen = set() if seen is None else seen
    if resolved in seen:
        return ''
    seen = seen | {resolved}
    text = _strip_inline_gpos_blocks(fea_path.read_text(encoding='utf-8'))
    offsets = [0]
    for line in text.splitlines(keepends=True):
        offsets.append(offsets[-1] + len(line))
    tokens = iter(Lexer(text, str(fea_path)))
    replacements = []
    for kind, token, location in tokens:
        if kind == 'NAME' and token == 'include':
            filename_kind, filename, _ = next(tokens)
            end_kind, semicolon, end = next(tokens)
            if filename_kind != 'FILENAME' or end_kind != 'SYMBOL' or semicolon != ';':
                raise FeatureLibError('Expected include (filename);', location)
            start = offsets[location.line - 1] + location.column - 1
            stop = offsets[end.line - 1] + end.column
            if Path(filename).name in excluded:
                replacements.append((start, stop, _blank_preserving_lines(text, start, stop)))
            else:
                inc_path = Path(filename)
                if not inc_path.is_absolute():
                    inc_path = Path(include_dir) / inc_path
                if inc_path.exists():
                    inlined = _load_sanitized_fea(inc_path, include_dir, excluded, seen)
                    replacements.append((start, stop, inlined))
    for start, stop, repl in reversed(replacements):
        text = text[:start] + repl + text[stop:]
    return text

def compile_source_features(fea_path, shipping_glyphs, family_marks):
    """Compile source GSUB and GDEF without generated positioning inputs."""
    from fontTools.feaLib.builder import addOpenTypeFeaturesFromString
    from fontTools.feaLib.lexer import IncludingLexer
    from fontTools.ttLib import TTFont
    fea_path = Path(fea_path)
    family_marks = {'@' + name.lstrip('@'): members for name, members in family_marks.items()}
    excluded = {'markclasses.fea', 'mark.fea', 'mkmk.fea', 'cmark-pre.fea', 'cmark.fea', 'kern.fea', 'ckern-pre.fea', 'ckern.fea', 'curs.fea', 'locations.fea'}
    text = _load_sanitized_fea(fea_path, fea_path.parent, excluded)
    stream = io.StringIO(text)
    stream.name = str(fea_path)
    tokens = iter(IncludingLexer(stream, includeDir=str(fea_path.parent)))
    declared = set()
    for kind, token, _location in tokens:
        if kind == 'NAME' and token == 'markClass':
            last = None
            for next_kind, next_token, _ in tokens:
                if next_kind == 'SYMBOL' and next_token == ';':
                    break
                last = next_token
            if last is not None:
                declared.add('@' + str(last).lstrip('@'))
    classes = '\n'.join((f"markClass [ {' '.join(sorted(set(members) & shipping_glyphs))} ] <anchor 0 0> {name};" for name, members in sorted(family_marks.items()) if set(members) & shipping_glyphs and name not in declared))
    source = TTFont()
    source.setGlyphOrder(['.notdef', *sorted(shipping_glyphs - {'.notdef'})])
    addOpenTypeFeaturesFromString(source, classes + '\n' + text, filename=str(fea_path), tables=['GSUB', 'GDEF'])
    return source

def new_padding_counts():
    """Return zeroed padding statistics shared by the source padding models."""
    return {'variants_examined': 0, 'variants_omitted': 0, 'padding_positions_narrowed': 0}

class CappedSourcePadding:
    """Limit each letter's run while retaining optional source-alphabet evidence."""

    def __init__(self, cap_model, planes, source=None):
        self.cap_model, self.planes, self.source = (cap_model, tuple(planes), source)
        self.counts = new_padding_counts()

    def padding_constraints(self, slots, bucket):
        """Return independent gap groups and their shared remaining allowances."""
        visible = set(bucket)
        planes = [visible & plane for plane in self.planes]
        planes.append(visible - set().union(*self.planes))
        constraints = []
        letter, gaps, explicit = (None, [], 0)

        def finish():
            if letter is not None and gaps:
                cap = sum((self.cap_model.cap(letter, plane) for plane in planes if plane))
                constraints.append((tuple(gaps), max(explicit, cap) - explicit))
        for index, (_text, members) in enumerate(slots):
            if members <= self.cap_model.marks:
                explicit += 1
            else:
                finish()
                letter, gaps, explicit = (members, [], 0)
            if index < len(slots) - 1:
                gaps.append(index)
        finish()
        return tuple(constraints)

    def padding_alphabets(self, slots, bucket, padding):
        """Narrow one variant; the emitter has already applied ``padding_constraints``."""
        self.counts['variants_examined'] += 1
        result = self.source.padding_alphabets(slots, bucket, padding) if self.source is not None else tuple((tuple(bucket) for _ in range(sum(padding))))
        if result is None:
            self.counts['variants_omitted'] += 1
        else:
            self.counts['padding_positions_narrowed'] += sum((len(members) < len(bucket) for members in result))
        return result

class _MasterCaps:

    def __init__(self, models):
        self.models = tuple(models)
        self.marks = frozenset().union(*(model.marks for model in self.models))

    def cap(self, glyphs, visible):
        return max((model.cap(glyphs, visible) for model in self.models))

def designspace_source_padding(fonts, shipping, fea_path, goadb_path, *, base_substitution_factory=None):
    """Use every master's capacity, or return one explicit whole-designspace fallback."""
    from ..ckern.emit_ckern import load_contextual_document
    from fontTools.feaLib.error import FeatureLibError
    from ..io.goadb_parser import build_production_to_unicode
    from ..ckern.ckern_mark_kind import mark_side_for_stem
    from .mark_anchor_stem import mark_anchor_family
    models, marks, planes, families = ([], set(), {}, {})
    for font in fonts:
        path = Path(font.path)
        try:
            master_marks, master_families, master_sides = (set(), {}, {})
            for name in set(font.keys()) & shipping:
                for anchor in font[name].anchors:
                    if anchor.name and anchor.name.startswith('_'):
                        stem = mark_anchor_family(anchor.name)
                        master_marks.add(name)
                        master_families.setdefault('@MC_' + stem.lstrip('_'), set()).add(name)
                        master_sides.setdefault(name, set()).add(mark_side_for_stem(stem))
            selected = {name for candidate in load_contextual_document(path)['candidates'] for token in candidate['slots'] for name in (font.groups.get(token, ()) if token in font.groups else (token,))}
            for name, sides in master_sides.items():
                if None in sides or len(sides) != 1:
                    if name in selected:
                        raise ValueError(f'unproved mark plane for {name}: {sorted((str(side) for side in sides))}')
                    continue
                planes.setdefault(next(iter(sides)), set()).add(name)
            encoded = {name for name in shipping & set(font.keys()) if font[name].unicodes}
            encoded.update(set(build_production_to_unicode(goadb_path)) & shipping)
            source = compile_source_features(fea_path, shipping, master_families)
            substitutions, ligatures = substitution_facts(source['GSUB'].table.LookupList.Lookup) if 'GSUB' in source else ([], [])
            substitutions.extend(((before, (after,)) for before, after in (base_substitution_factory(font, shipping) if base_substitution_factory is not None else ())))
            models.append(MarkStackCap(master_marks, encoded, substitutions, ligatures))
            marks.update(master_marks)
            for name, members in master_families.items():
                families.setdefault(name, set()).update(members)
        except (OSError, ValueError, KeyError, FeatureLibError) as exc:
            return (None, set(), {}, f'master {path}; features {fea_path}: {exc}')
    if not models:
        return (None, set(), {}, f'features {fea_path}: no source masters')
    for font, model in zip(fonts, models):
        if model.marks != models[0].marks:
            return (None, set(), {}, f'master {font.path}; features {fea_path}: mark classification differs between masters')
    return (CappedSourcePadding(_MasterCaps(models), planes.values()), marks, families, '')
