# Multi-Script Support in `contextual` (Wave 3 Design Note)

Primary goal: replace the binary Arabic/Hebrew switch in `contextual` with a tag-keyed per-script configuration so Devanagari (`DV`) can be added without modifying resolver internals.

Status: Wave 3 implemented (`ScriptProfile` registry + `AR`/`HE` refactor + `abvm`/`blwm` routing readiness); Wave 4 Devanagari (`DV`) profile deferred to TODO below (Paul, 2026-12-12).

## Target fonts

- Arabic: Adobe Urdu Nastaliq, Source Arabic Sans.
- Hebrew: Source Hebrew Sans.
- Devanagari: Myriad Devanagari (planned).

## Implemented behavior and remaining scope

1. `contextual/gsub/compact_anchor_resolver.py` uses `ScriptProfile` lookups instead of binary Arabic/Hebrew switches.
2. `AnchorContextDecoder` and `PreviewGrammar` delegate element parsing to `_BodyParseEngine`.
3. `CTX_BASE_RE` and `STEM_DIRECTION` use registered script tags and profile stem mappings.
4. `AR` and `HE` retain `mark` and `mkmk` output. Feature-routing helpers support profile-selected `abvm` and `blwm` targets.
5. `NASTALIQ_DIALECT` supplies compound names, positional mappings, tooth-run glyphs, mark inventories, and follower padding. Letter-code tables remain in `letter_codes.py`.
6. `DV` is not registered. Its source audit, profile data, and contextual output-file integration remain deferred to Wave 4.

## Implemented structure (Wave 3)

Each registered script entry uses its anchor tag (`"AR"` or `"HE"`) as its key. Each entry supplies:

- `tag`: the anchor suffix tag.
- `rtl`: writing direction boolean.
- `has_joining`: whether positional joining applies (`True` for `AR`, `False` for `HE`).
- `allows_ligature_splitting`: whether generic ligature tokens can split into component seeds.
- `letter_to_code`, `code_to_glyph`, and `mark_literal_codes`: glyph-name mappings for the script.
- `anchor_bases` and `stem_direction`: the supported anchor bases and mark-stem directions.
- `direction_features`, `default_feature`, and `mkmk_feature`: the target OpenType features.
- `outside_contexts`: the boundary probe contexts (joining contexts for `AR`, neutral for `HE`).
- `dialect`: the optional dialect overlay. `AR` uses `NASTALIQ_DIALECT`; `HE` has no overlay.

## Exit criteria for Wave 3

1. Zero `self.hebrew` or `'HE' if ... else 'AR'` branches remain in `contextual/gsub/compact_anchor_resolver.py`.
2. `AR` and `HE` resolve identically before and after the refactor on all existing tests and RelationsAdjust mirrors.
3. `CTX_BASE_RE` and `STEM_DIRECTION` accept script tags from the registry without hardcoded `AR|HE` lists.
4. `contextual/cmark/emit_cmark.py` can route above-base and below-base stems to `abvm` and `blwm` when a script profile selects them.
5. RelationsAdjust bundle sync (`tools/sync_bundle_mirrors.py --check`) passes with no broken flat-import boundaries.

## Wave 4 TODO: Devanagari (`DV`) Profile for Myriad Devanagari

Deferred from Wave 3 so Wave 3 stays strictly behavior-preserving for `AR` and `HE` (Paul, 2026-12-12).

1. **Audit Myriad Devanagari sources** (`/Users/phunt/Git/ATLfonts/MyriadDevanagari`):
   - Inventory actual base and mark anchor stems (above-base vs below-base vs matra/nukta stems).
   - Inventory glyph-naming conventions (`dv*` prefixes, half forms, conjuncts, matras, reph/rakar).
   - Identify required Indic `outside_contexts` (matra/conjunct boundary probes) for `compact_anchor_resolver`.
2. **Register `DV_PROFILE` in `contextual/gsub/script_profiles.py`:**
   - `tag='DV'`, `rtl=False`, `has_joining=False`, `direction_features={'above': 'abvm', 'below': 'blwm'}`.
   - Populate `letter_to_code`, `code_to_glyph`, `anchor_bases`, `stem_direction`, `kern_mark_stem_sides`, and `outside_contexts` from the Myriad Devanagari audit.
3. **Wire `cmarkFeatureWriter.py` / `emit_cmark.py` multi-feature file emission** if Myriad Devanagari needs separate `abvmcxt.fea` / `blwmcxt.fea` companion files using `group_chain_lookups_by_feature`.
4. **Sync mirrors** into `/Users/phunt/Git/ATLtools/relations-adjust-rf-ext` via `tools/sync_bundle_mirrors.py` and add Myriad Devanagari regression tests.

### Pre-Wave 4 housekeeping

- Run full `pytest` in `/Users/phunt/Git/ATLtools/relations-adjust-rf-ext` to verify the post-review mirror updates.
- Push updated branches across all three repositories (`paul-branch`, `main`, `development`).
- Reinstall `RelationsAdjust.roboFontExt` in RoboFont only with explicit installation approval.


