"""Inspect raw GPOS lookup and extension-wrapper offsets."""
import json
import struct
import sys
from collections import Counter
from pathlib import Path
from fontTools.ttLib import TTFont
LIMIT = 65535
MINIMUM_OFFSET_HEADROOM = 16384

def u16(data, offset):
    return struct.unpack_from('>H', data, offset)[0]

def u32(data, offset):
    return struct.unpack_from('>I', data, offset)[0]

def inspect(font_path):
    with TTFont(font_path, lazy=True) as font:
        return inspect_data(font.getTableData('GPOS'))

def inspect_data(data):
    """Inspect serialized lookup headers without recompiling the table."""
    if len(data) < 10:
        raise ValueError('GPOS table is too short')
    lookup_list_offset = u16(data, 8)
    lookup_list_pos = lookup_list_offset
    lookup_count = u16(data, lookup_list_pos)
    results = []
    type_counts = Counter()
    for lookup_index in range(lookup_count):
        relative_lookup_offset = u16(data, lookup_list_pos + 2 + 2 * lookup_index)
        lookup_pos = lookup_list_pos + relative_lookup_offset
        lookup_type = u16(data, lookup_pos)
        lookup_flag = u16(data, lookup_pos + 2)
        subtable_count = u16(data, lookup_pos + 4)
        type_counts[lookup_type] += 1
        for sub_index in range(subtable_count):
            relative_offset = u16(data, lookup_pos + 6 + 2 * sub_index)
            subtable_pos = lookup_pos + relative_offset
            row = {'lookup': lookup_index, 'subtable': sub_index, 'lookup_type': lookup_type, 'lookup_flag': lookup_flag, 'mark_filtering_set': u16(data, lookup_pos + 6 + 2 * subtable_count) if lookup_flag & 16 else None, 'offset16': relative_offset, 'extension_type': None, 'extension_offset32': None}
            if lookup_type == 9:
                extension_format = u16(data, subtable_pos)
                if extension_format != 1:
                    raise ValueError(f'Unsupported ExtensionPos format {extension_format} in lookup {lookup_index}')
                row['extension_type'] = u16(data, subtable_pos + 2)
                row['extension_offset32'] = u32(data, subtable_pos + 4)
            results.append(row)
    return (data, lookup_count, type_counts, results)

def inspect_internal_offsets(font_path):
    """Measure serialized table offsets, including offsets inside GPOS subtables."""
    from fontTools.ttLib.tables.otBase import OTTableReader
    from fontTools.ttLib.tables.otTables import GPOS
    rows = []

    class OffsetReader(OTTableReader):

        def readValue(self, typecode, staticSize):
            position = self.pos
            value = super().readValue(typecode, staticSize)
            self.last_value = (position, staticSize, value, typecode)
            return value

        def getSubReader(self, offset):
            position, size, value, kind = self.last_value
            if value != offset or position + size != self.pos or kind not in ('H', 'I'):
                raise ValueError('Cannot identify a serialized GPOS offset field')
            rows.append({'base': self.offset, 'field': position, 'target': self.offset + offset, 'offset': offset, 'bits': size * 8})
            return super().getSubReader(offset)
    with TTFont(font_path, lazy=False) as font:
        data = font.getTableData('GPOS')
        table = GPOS()
        table.decompile(OffsetReader(data, tableTag='GPOS'), font)
    lookup_list = u16(data, 8)
    lookup_positions = {lookup_list + u16(data, lookup_list + 2 + 2 * index): index for index in range(u16(data, lookup_list))}
    parents = {}
    for row in rows:
        parents.setdefault(row['target'], set()).add(row['base'])
    known = {}

    def owners(position, seen=frozenset()):
        if position in lookup_positions:
            return {lookup_positions[position]}
        if position in known:
            return known[position]
        if position in seen:
            raise ValueError('Cyclic serialized GPOS offsets')
        known[position] = set().union(*(owners(parent, seen | {position}) for parent in parents.get(position, ())))
        return known[position]
    for row in rows:
        row['lookups'] = sorted(owners(row['base']))
        row['kind'] = 'lookup_to_subtable' if row['base'] in lookup_positions else 'internal' if row['lookups'] else 'table'
    return rows

def check_built_font(font_path: Path, ufo_path: Path, *, verbose: bool=False, minimum_headroom: int=MINIMUM_OFFSET_HEADROOM) -> dict:
    """Measure serialized offsets, not a subtable-count estimate."""
    import json
    import defcon
    from fontTools.feaLib import ast
    from fontTools.feaLib.parser import Parser
    from fontTools.ttLib import TTFont
    if not 0 <= minimum_headroom <= 65535:
        raise ValueError('Minimum headroom must be between zero and 65535')
    with TTFont(font_path) as font:
        data = font.reader['GPOS']
        table = font['GPOS'].table
        _data, _count, _types, measured = inspect_data(data)
        internal = [row for row in inspect_internal_offsets(font_path) if row['kind'] == 'internal' and row['bits'] == 16]
        largest_internal = max(internal, key=lambda row: row['offset'], default=None)
        source = Parser(ufo_path / 'features.fea', glyphNames=defcon.Font(str(ufo_path)).keys()).parse()
        roots_by_tag, counts = ({}, {'bare': 0, 'contextual': 0})
        position_types = {ast.PairPosStatement: 2, ast.SinglePosStatement: 1, ast.ChainContextPosStatement: 8, ast.MarkBasePosStatement: 4, ast.MarkLigPosStatement: 5, ast.MarkMarkPosStatement: 6, ast.CursivePosStatement: 3}

        def collect(nodes):
            for node in nodes:
                if isinstance(node, ast.FeatureBlock):
                    roots = roots_by_tag.setdefault(node.name, {})
                    for item in node.statements:
                        lookup = item.lookup if isinstance(item, ast.LookupReferenceStatement) else item
                        if isinstance(lookup, ast.LookupBlock) and any((type(rule) in position_types for rule in lookup.statements)):
                            roots.setdefault(lookup.name, lookup)
                if isinstance(node, (ast.FeatureBlock, ast.LookupBlock)):
                    collect(node.statements)
                elif isinstance(node, (ast.PairPosStatement, ast.SinglePosStatement, ast.ChainContextPosStatement)):
                    filename = Path(node.location.file).name
                    if filename == 'kern.fea':
                        counts['bare'] += 1
                    elif filename in ('ckern.fea', 'ckern-pre.fea'):
                        counts['contextual'] += 1
        collect(source.statements)
        from collections import defaultdict
        from ..io.goadb_parser import parse_goadb_entries
        goadb = ufo_path.parent / 'GlyphOrderAndAliasDB'
        aliases = {entry.production_name: entry.glyph_name for entry in parse_goadb_entries(goadb) if not entry.is_commented} if goadb.exists() else {}

        def glyph_set(expression):
            return frozenset((aliases.get(name, name) for name in expression.glyphSet()))

        def source_signature(lookup):
            if sum((isinstance(rule, ast.LookupFlagStatement) for rule in lookup.statements)) > 1:
                return ('multiple lookupflags', lookup.name)
            kinds = set()
            flags, attachment, filtering = (0, frozenset(), frozenset())
            for rule in lookup.statements:
                if isinstance(rule, ast.LookupFlagStatement):
                    flags = rule.value
                    attachment = glyph_set(rule.markAttachment) if rule.markAttachment else frozenset()
                    filtering = glyph_set(rule.markFilteringSet) if rule.markFilteringSet else frozenset()
                    if rule.markFilteringSet is not None:
                        flags |= 16
                elif type(rule) in position_types:
                    kind = position_types[type(rule)]
                    if isinstance(rule, ast.SinglePosStatement) and (rule.prefix or rule.suffix or rule.forceChain):
                        kind = 8
                    kinds.add(kind)
            return (tuple(sorted(kinds)), flags, attachment, filtering)

        def compiled_signature(index):
            lookup = table.LookupList.Lookup[index]
            kinds = tuple(sorted({subtable.ExtensionLookupType if lookup.LookupType == 9 else lookup.LookupType for subtable in lookup.SubTable}))
            attachment, filtering = (frozenset(), frozenset())
            if lookup.LookupFlag & 65280:
                classes = font['GDEF'].table.MarkAttachClassDef.classDefs
                attachment = frozenset((name for name, value in classes.items() if value == lookup.LookupFlag >> 8))
            if lookup.LookupFlag & 16:
                filtering = frozenset(font['GDEF'].table.MarkGlyphSetsDef.Coverage[lookup.MarkFilteringSet].glyphs)
            return (kinds, lookup.LookupFlag & 255, attachment, filtering)
        names = {}
        compiled_by_tag = defaultdict(set)
        for feature in table.FeatureList.FeatureRecord:
            compiled_by_tag[feature.FeatureTag].update(feature.Feature.LookupListIndex)
        for tag, indices in compiled_by_tag.items():
            source_groups, compiled_groups = (defaultdict(list), defaultdict(list))
            for name, lookup in roots_by_tag.get(tag, {}).items():
                source_groups[source_signature(lookup)].append(name)
            for index in sorted(indices):
                compiled_groups[compiled_signature(index)].append(index)
            for signature, source_names in source_groups.items():
                matches = compiled_groups.get(signature, ())
                if len(source_names) == len(matches) == 1:
                    names.setdefault(matches[0], set()).add(source_names[0])
        unattributed = sorted(set().union(*compiled_by_tag.values()) - names.keys())
        links = {}

        def targets(value, seen):
            if id(value) in seen:
                return set()
            seen.add(id(value))
            result = set()
            if hasattr(value, 'LookupListIndex'):
                result.add(value.LookupListIndex)
            if isinstance(value, (list, tuple)):
                children = value
            elif hasattr(value, '__dict__'):
                children = vars(value).values()
            else:
                children = ()
            for child in children:
                result.update(targets(child, seen))
            return result
        for index, lookup in enumerate(table.LookupList.Lookup):
            links[index] = targets(lookup, set())
        incoming = {}
        for parent, children in links.items():
            for child in children:
                incoming.setdefault(child, set()).add(parent)

        def owners(index, seen):
            if index in seen:
                return set()
            seen = seen | {index}
            result = set(names.get(index, ()))
            for parent in incoming.get(index, ()):
                result.update(owners(parent, seen))
            return result

        def depth(index, ancestors=()):
            if index in ancestors:
                raise ValueError(f'Cyclic compiled GPOS lookup references: {(*ancestors, index)}')
            return 1 + max((depth(child, (*ancestors, index)) for child in links[index]), default=0)
        largest = {}
        for row in measured:
            largest[row['lookup']] = max(largest.get(row['lookup'], 0), row['offset16'])
        rows = [(largest.get(index, 0), index, len(lookup.SubTable)) for index, lookup in enumerate(table.LookupList.Lookup)]
        maximum, index, _ = max(rows, default=(0, 0, 0))
        owner_names = sorted(owners(index, set()))

        def label(lookup_index):
            return ', '.join(sorted(owners(lookup_index, set()))) or f'compiled lookup {lookup_index}'
        from collections import Counter
        lookup_rows = []
        for offset, lookup_index, subtable_count in rows:
            lookup = table.LookupList.Lookup[lookup_index]
            types, formats = (Counter(), Counter())
            for subtable in lookup.SubTable:
                kind = lookup.LookupType
                if kind == 9:
                    kind, subtable = (subtable.ExtensionLookupType, subtable.ExtSubTable)
                types[kind] += 1
                formats[f"{kind}:{getattr(subtable, 'Format', 0)}"] += 1
            lookup_rows.append({'index': lookup_index, 'owners': sorted(owners(lookup_index, set())), 'label': label(lookup_index), 'subtables': subtable_count, 'maximum_offset': offset, 'types': dict(types), 'formats': dict(formats)})
        report = {'lookups': lookup_rows, 'attribution': 'partial' if unattributed else 'complete', 'unattributed_lookups': unattributed, 'maximum_offset': maximum, 'lookup_index': index, 'owner': owner_names, 'owner_label': label(index), 'subtables': sum((count for _, _, count in rows)), 'GPOS_bytes': len(data), 'depth': max(map(depth, links), default=0), 'emitted_bare_rules': counts['bare'], 'emitted_contextual_rules': counts['contextual'], 'headroom': 65535 - maximum, 'minimum_headroom': minimum_headroom}
    report['maximum_internal_offset16'] = largest_internal['offset'] if largest_internal else 0
    report['internal_headroom'] = 65535 - report['maximum_internal_offset16']
    if verbose:
        print(json.dumps(report, sort_keys=True))
    else:
        print(f"GPOS: {report['GPOS_bytes']:,} bytes; {len(report['lookups']):,} lookups; {report['emitted_bare_rules']:,} bare and {report['emitted_contextual_rules']:,} contextual rules; maximum offset {maximum:,}; depth {report['depth']}.")
    rounding_path = ufo_path.parent / 'ckern-rounding.json'
    rounding = json.loads(rounding_path.read_text(encoding='utf-8'))
    from ..ckern.emit_ckern import _kern_rounding_fingerprints
    current = _kern_rounding_fingerprints(ufo_path)
    recorded = rounding.get('input_sha256', {})
    if any((recorded.get(name) != digest for name, digest in current.items())):
        raise ValueError('Rounding difference report is stale; regenerate the kerning artifacts')
    rounding_summary = {'rounding_step': rounding['step'], 'rounding_gap_outcomes': len(rounding['gaps']), 'rounding_report': str(rounding_path), 'unproved_rounding_pairs': rounding['unproved_pairs']}
    if verbose:
        print(json.dumps(rounding_summary, sort_keys=True))
    else:
        print(f"Rounding: step {rounding['step']}; {len(rounding['gaps']):,} gap outcomes; {len(rounding['unproved_pairs']):,} unproved pairs.")
    if maximum >= 65535:
        raise ValueError(f'GPOS offset {maximum} reaches 65535: {label(index)}')
    internal_owner_label = ', '.join(sorted({label(lookup) for lookup in largest_internal['lookups']})) or f"lookups {largest_internal['lookups']}" if largest_internal else ''
    if report['maximum_internal_offset16'] >= 65535:
        raise ValueError(f"GPOS internal offset {report['maximum_internal_offset16']} reaches 65535: " + internal_owner_label)
    if unattributed:
        print('warning: partial GPOS lookup attribution; ' + ', '.join((f'compiled lookup {lookup}' for lookup in unattributed)), file=sys.stderr)
    if report['headroom'] < minimum_headroom:
        print(f"warning: GPOS lookup-to-subtable headroom {report['headroom']} is below {minimum_headroom}: " + label(index), file=sys.stderr)
    if report['internal_headroom'] < minimum_headroom:
        print(f"warning: GPOS internal offset headroom {report['internal_headroom']} is below {minimum_headroom}: " + internal_owner_label, file=sys.stderr)
    if maximum >= 63000:
        print(f'warning: GPOS offset {maximum} reaches 63000: {label(index)}', file=sys.stderr)
    return report

def offset_report(font_path):
    """Report lookup headroom and the largest internal 16-bit offsets."""
    data, count, _types, subtables = inspect(font_path)
    offsets = inspect_internal_offsets(font_path)
    maximum = max((row['offset16'] for row in subtables), default=0)
    internal = [row for row in offsets if row['kind'] == 'internal' and row['bits'] == 16]
    internal_maximum = max((row['offset'] for row in internal), default=0)
    groups = {}
    for row in subtables:
        key = (row['lookup_flag'], row['mark_filtering_set'])
        group = groups.setdefault(key, {'lookup_flag': key[0], 'mark_filtering_set': key[1], 'lookups': set(), 'subtables': 0, 'maximum_lookup_to_subtable_offset': 0})
        group['lookups'].add(row['lookup'])
        group['subtables'] += 1
        group['maximum_lookup_to_subtable_offset'] = max(group['maximum_lookup_to_subtable_offset'], row['offset16'])
    for group in groups.values():
        group['lookups'] = sorted(group['lookups'])
    return {'gpos_bytes': len(data), 'lookups': count, 'subtables': len(subtables), 'maximum_lookup_to_subtable_offset': maximum, 'headroom': LIMIT - maximum, 'minimum_headroom': MINIMUM_OFFSET_HEADROOM, 'maximum_internal_offset16': internal_maximum, 'internal_headroom': LIMIT - internal_maximum, 'largest_internal_offsets': sorted(internal, key=lambda row: row['offset'], reverse=True)[:20], 'offset16_fields': sum((row['bits'] == 16 for row in offsets)), 'lookup_flag_groups': list(groups.values())}
