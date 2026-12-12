# Contextual Mark Feature Specification

## 1. Scope

This specification defines contextual anchor names, the `ScriptProfile` registry, and `cmarkFeatureWriter` behavior.

`cmarkFeatureWriter` accepts a UFO or designspace file. It writes flat mark files and two contextual files.

The rules below describe the current implementation. They do not define unregistered script profiles.

## 2. Anchor model and naming grammar

An anchor belongs to the glyph that stores it. A contextual anchor gives that glyph an alternate mark position.

A contextual anchor has the form `<base>.<context>`. The base uses a registered script tag and a supported anchor stem. It may include a component index.

The component-index grammar accepts digits, an optional leading underscore, and an optional ordinal suffix. Examples include `topAR1`, `topAR_1`, and `aboveHE2ND`.

`cmarkFeatureWriter` converts only names matching `([A-Za-z]+AR)([1-9])` to ordinal suffixes. Thus, it converts `topAR1` to `topAR1ST`. It does not convert other tags, underscored indices, or multi-digit indices.

The writer leaves a gapped component sequence unchanged. It reports the gap and skips ordinal conversion for that stem on that glyph.

The glyph that owns the anchor is the host. The context names glyphs around the host. It does not change anchor ownership.

The context starts after the period. `*` marks the host position and separates preceding from following slots. `+` separates ordered slots.

A colon separates complete alternatives in one slot. `~Name` refers to a named class defined in `features.fea`. `|` separates whole-chain alternatives. The writer emits each alternative as a separate branch.

`v` and `^` identify below and above mark slots. `v-` and `^-` select narrower slots. `v2:3` names literal mark glyphs. A head mark slot can narrow the positioned-mark input. A literal there names its input glyphs. Later mark slots remain chain context. Abutted mark codes form separate chain slots.

The parser reads mark tokens from parsed slots. It does not search the raw anchor name for `v` or `^`. It canonicalizes equivalent abutted and explicit-plus spellings before grouping.

For example, `bottomAR.<slot>*<slot>` describes a contextual position on `glyphA`. The slots describe its chain context, not anchor ownership.

## 3. Contextual GPOS emission

`markClass` declarations remain in `markclasses.fea`. The contextual output uses two files.

`cmark-pre.fea` is included at top level before `feature mark`. It contains mark-filtering classes and named `MARK_BASE_*` lookup definitions. These lookups do not run directly.

`cmark.fea` is included inside `feature mark`, after the flat `mark.fea` include. It contains the contextual chain lookups that call the `MARK_BASE_*` lookups.

The chain lookups follow the flat defaults. A matching chain therefore applies after the flat mark lookup. The generated `MARK_BASE_*` and chain lookups use `useExtension`.

The default apostrophe input is `@MC_<family>`. For a directional family, a head `v-` or `^-` narrows that input. A head literal names its input glyphs. Backtrack and lookahead slots come from the parsed context.

The writer groups hosts with the same canonical anchor name. It shares a mark-base helper only when mark classes match and shared bases have identical emitted coordinates. Disjoint bases can keep different coordinates.

Helper consolidation is on by default. `--no-consolidate-mark-helpers` writes separate helpers.

## 4. Mark filtering and stacking

Each contextual chain lookup uses `UseMarkFilteringSet`. The default filter is the positioned mark's `@MC_<family>` class.

Single-direction mark signals widen the filter to `@MarksBelow` or `@MarksAbove`, including for a center family. With no direction signal, the filter stays at `@MC_<family>`.

`@TashkilBelow` and `@TashkilAbove` can narrow an input or chain slot. The filter remains the full direction aggregate. These classes are not filtering sets.

The filter must include the apostrophe input and every matched mark slot. The writer defects a rule when the filter would hide one of them.

The stack-cap model reads source GSUB and mark-class data. It counts a visible typed allowance and the maximum visible marks from source decompositions. It does not use a fixed stack allowance.

The writer enumerates permitted same-aggregate marks at eligible chain positions. It retains explicit slots. `--no-stack-enum` disables this enumeration.

A missing stack boundary or a capacity above the safety limit prevents live emission. The writer records the condition as a defect. A combined-product bound can defer backtrack enumeration.

## 5. Lossiness and defect handling

The resolver uses parsed context slots and GSUB resolution. It does not add preview-only follower glyphs to live chains.

The writer checks chain glyphs against the drawn glyph set and active GOADB names. It also checks class references, filter coverage, and host coordinates.

A valid plan produces live lookup and chain rules. A defective plan produces a `DEFECT` block with every FEA line commented out.

An unparsed anchor produces a `SKIPPED_UNPARSED` record. A suppressed plan produces a `SUPPRESSED` record. Neither record compiles as FEA.

The writer reports live, defect, suppressed, and unparsed counts. It also records trigger diagnostics in `cmark-pre.fea`.

## 6. Script profiles and dialect overlays

The `SCRIPT_PROFILES` registry maps anchor tags to `ScriptProfile` values. The current registry contains `AR` and `HE`. The `AR` profile uses a `DialectOverlay`; the `HE` profile does not.

A `ScriptProfile` defines writing direction, joining behavior, glyph mappings, mark literals, anchor bases, stem directions, feature routing, and context boundaries. It also defines ligature handling and default feature tags. `AR` joins. `HE` does not.

A `DialectOverlay` can supply script-specific names, positions, markers, tooth lookup data, mark inventories, and follower padding.

The registry builds `STEM_DIRECTION`, mark-base maps, and contextual-base regular expressions from registered profiles. Registering or removing a profile refreshes these derived maps. The built-in `AR` profile cannot be removed.

Feature-routing helpers can select profile-specific feature tags. The current `cmarkFeatureWriter` renderer emits only `mark` chains. It raises `NotImplementedError` for a clean plan that targets another feature.

## 7. Cross-master and variable font rules

A contextual anchor must exist in every designspace master. A missing anchor is an error, not a silent omission.

The resolver uses one anchor name and context across masters. Anchor coordinates can differ by master.

The designspace adapter emits master-specific coordinates when they differ. It rounds source anchor coordinates to integer values before emission.

## 8. CLI, options, and outputs

The positional argument is an input UFO or designspace file. `-h` and `--help` show options. `--version` prints the package version.

| Option | Behavior |
|---|---|
| `--consolidate-mark-helpers` | Consolidate compatible helpers. This is the default. |
| `--no-consolidate-mark-helpers` | Keep separate contextual helpers. |
| `--cmark_pre_file NAME`, `--cmark-pre-file NAME` | Set the `cmark-pre.fea` output path. |
| `--cmark_file NAME`, `--cmark-file NAME` | Set the `cmark.fea` output path. |
| `--goadb PATH` | Set the active GlyphOrderAndAliasDB. The writer can detect a default. |
| `--features PATH` | Set the root `features.fea` used for GSUB and class resolution. |
| `--no-stack-enum` | Disable same-aggregate stack enumeration. |
| `--dry-run` | Report counts and gaps without writing output files. |
| `-t`, `--trim_tags` | Trim casing tags from anchor names in flat output. |
| `-c`, `--write_classes` | Accepted base-writer option. The contextual writer always writes `markclasses.fea`. |
| `-m`, `--write_mkmk` | Accepted base-writer option. The contextual writer always writes `mkmk.fea`. |
| `-i`, `--indic_format` | Write `abvm.fea` and `blwm.fea`. |
| `--mark_file NAME` | Set the flat `mark.fea` path. |
| `--mkmk_file NAME` | Set the `mkmk.fea` path. |
| `--mkclass_file NAME` | Set the `markclasses.fea` path. |
| `--abvm_file NAME` | Set the `abvm.fea` path. |
| `--blwm_file NAME` | Set the `blwm.fea` path. |
| `--mkgrp_name NAME` | Set the group name for mark glyphs. |

The contextual output paths default to `cmark-pre.fea` and `cmark.fea` beside the input. The base output paths default to `markclasses.fea`, `mark.fea`, and `mkmk.fea` beside the input.

A normal run creates both contextual files. When no contextual anchors exist, each file contains its header. A dry run creates no files.

`-c` and `-m` do not disable their outputs. The contextual writer enables split mark classes and mark-to-mark output for every run.
