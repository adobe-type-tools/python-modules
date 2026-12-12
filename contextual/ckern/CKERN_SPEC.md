# Contextual kerning format and writer

## 1. Scope

This specification defines the `com.adobe.type.cKern` data in UFO `lib.plist` and its `ckernFeatureWriter` output.
It defines storage, matching, values, mark visibility, FEA integration, GOADB filtering, and CLI outputs.

## 2. Storage format (com.adobe.type.cKern)

Store a dictionary under `com.adobe.type.cKern`. Set `schemaVersion` to integer `1`. Store candidates in an ordered `candidates` array. If the key is absent, the writer treats it as an empty version 1 document.

Each candidate contains `slots`, `kern1Index`, `kern2Index`, and `value`. `slots` lists the complete input sequence in logical shaping order. The indices identify the pair roles. The pair path is derived from the tokens at those indices.

```json
{
  "schemaVersion": 1,
  "candidates": [{
    "slots": ["G1", "M1", "G2"],
    "kern1Index": 0,
    "kern2Index": 2,
    "value": {"xPlacement": 0, "yPlacement": 0, "xAdvance": -40, "yAdvance": 0}
  }]
}
```

A candidate needs at least three slots. Require `0 <= kern1Index < kern2Index < len(slots)`. Every slot strictly between the pair roles must name a mark. Other slots provide context.

The `value` record contains exactly four finite numbers: `xPlacement`, `yPlacement`, `xAdvance`, and `yAdvance`. A candidate may set `valueInvalid` to `true` and retain its original `value` payload. The validated writer adapter refuses that candidate.

A rule signature is the ordered `slots` and both pair-role indices. `value` is not part of the signature. Duplicate signatures are invalid for headless emission.

Do not store `pairPathIndex`, `beforeContext`, `afterContext`, `interiorContext`, `compensations`, `classes`, `markAbove`, or `markBelow`. Reject unsupported versions, legacy `com.contextualKerning`, and unknown fields. Readers do not migrate stored data.

## 3. Matching, specificity, and overlap

Resolve context tokens as literal glyph names, side-specific `public.kern1.*` or `public.kern2.*` groups, `EKERN_*` groups, then derived `CKERN_*` classes. A literal glyph name takes precedence over a group with the same name. Plain group names are not context tokens.

The pair-path rank is glyph/glyph, glyph/group, group/glyph, then group/group. A more-specific matching pair path owns the concrete glyph pair. A broader path applies only when no rule matches on a more-specific path.

Within one pair path and lookup bucket, longer context wins. Count all non-role slots, including interior slots. At equal length, an all-`EKERN_*` context ranks before other contexts. Canonical candidate order breaks remaining ties. Values, expanded class size, and emitted padding do not change this emission rank.

Within a bucket, the first matching rule wins. Different lookup buckets add their contributions. Unresolved overlaps that can match the same stream are rejected. This includes crossings, tied-rank nesting, and nesting where the broader path ranks first. Identical pair coverage is deterministic and is not rejected.

## 4. Values, rounding, and accumulation

The four `value` fields are positioning values. The emitter preserves each field, including explicit zero `xPlacement`. It writes integer values. Fractional values round to whole units using nearest-even rounding.

The optional `--round` switch rounds bare and contextual values to the nearest 10. Halfway values round away from zero. The emitter applies this rounding before precedence. A value rounded to zero keeps its rule and ownership.

A stored contextual value is a contribution, not a total. The emitter does not subtract a bare kern. GPOS adds the resolved bare value and one winning contribution from each matching bucket on the owning pair path.

For mark-bearing rules, derive `valueCarrierIndex` during emission. Use the nearest non-mark slot at or before `kern1Index`. If none exists, use the first non-mark slot in the sequence. Drop the rule if no slot can carry the value.

## 5. Mark visibility and filtering

A mark-bearing rule uses `lookupflag UseMarkFilteringSet @<filter>;`. The filter contains the sorted, expanded marks named by rules in that lookup. Every named mark must belong to readable `markClass` data. Otherwise, report and drop the rule.

Selected marks are visible and required. Other marks are ignored by the selected-mark lookup. The mark-blind lookup uses `IgnoreMarks`. Kerning lookups omit `RightToLeft`.

A repeated selected mark remains visible and can block a match. The emitter therefore adds padding over the filter members at every internal slot gap. Padding is generated in FEA and is not stored. A configured source-padding model may restrict the padding candidates.

## 6. FEA emission and integration contract

`ckernFeatureWriter` emits fragments, not a `feature kern` wrapper. Include `ckern-pre.fea` at top level before the wrapper. Include `kern.fea` and then `ckern.fea` inside the wrapper.

`ckern-pre.fea` declares classes and uniform-value helpers. The helpers inherit the flags and filtering set of their contextual root. `ckern.fea` defines the contextual roots and rules. The writer emits contextual roots and helpers with `useExtension`. It adds `useExtension` to lookups in the bare `kern.fea` output.

`LTR_kerning` applies under DFLT and latn, but not arab. `LTR_kerning_shared` holds Common-script pairs and applies under DFLT, latn, and arab. When `LTR_kerning` exists, other roots, including `RTL_kerning` and contextual roots, apply under all three scripts. When no LTR rules exist, add no script statements. `ckernFeatureWriter` refuses `compensations`, `valueInvalid` candidates, and unresolved pair-path overlaps. The writer drops and reports unresolved context tokens, non-shipping pair keys, missing `markClass` members, and over-budget candidates.

The context budget is at most 10 non-role tokens and 256 expanded context glyphs. Count both after GOADB filtering. Pair-path dispatch refuses nesting deeper than 64 lookups.

## 7. GOADB liveness filtering

The active GOADB production names define the shipping glyph set. Only non-commented GOADB rows are active. Trailing comment text does not change liveness.

Filter glyphs and group members through this set before emission. Drop a pair key or context token that has no live members. Do not re-key a dropped candidate onto another glyph or group. Report dropped candidates in the writer statistics.

## 8. CLI, options, and outputs

Run `ckernFeatureWriter INPUT` with a UFO or designspace. `--help` lists the built-in options and inherited `kernFeatureWriter` options.

| Option | Effect |
|---|---|
| `--goadb`, `-g PATH` | Select the GOADB file. Without this option, the writer searches the UFO directory and its parent directory. |
| `--context-corpus`, `-c JSON` | Requires an explicit JSON path and a configured corpus-filter callback. |
| `--context-words FILE...` | Add word lists to corpus filtering. Requires `--context-corpus`. |
| `--context-report JSON` | Write the contextual reach report to this path. |
| `--check-built-font OTF` | Inspect compiled GPOS offsets for the supplied UFO, then exit. |
| `--minimum-headroom INT` | Set the warning threshold in bytes. The default is 16,384. Values must be between 0 and 65,535. |
| `--split-lookup NAME` | May repeat. Split a named root into chunks of at most 1,000 rules. Each rule needs one marked glyph for splitting. An overlapping component above the limit is refused. |
| `--round` | Round emitted bare and contextual values to multiples of 10. |
| `--verbose`, `-v` | Print detailed generation and offset diagnostics. |
| `-h`, `--help` | Print the option list and exit. |
| `--version` | Print the writer version and exit. |

Inherited bare-writer options include `-o` / `--output_name`, `-l` / `--locations_name`, `-m` / `--min_value`, and `-s` / `--write_subtables`. They also include `--subtable_size`, `-t` / `--write_trimmed_pairs`, `--write_timestamp`, `--no_locations`, `-u` / `--user_values`, `--dissolve_single`, and `--ignore_suffix`.

UFO generation writes `kern.fea`, `ckern-pre.fea`, `ckern.fea`, and `ckern-rounding.json`. `--output_name` changes the bare FEA filename. `--context-report` writes its optional JSON report. Designspace generation does not support `--round`, `--context-corpus`, `--context-report`, or `--check-built-font`.

The built-font check measures serialized lookup and internal 16-bit offsets. It warns when either headroom is below the selected threshold. An offset of 65,535 or greater is an error. The check also refuses a missing or stale `ckern-rounding.json` report.
