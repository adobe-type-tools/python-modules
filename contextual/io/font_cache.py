"""Headless font-scoped memo keys, FEA fingerprints and invalidation epochs.

A key includes font identity, FEA contents, explicit invalidations, shaping
profile and caller inputs. Anchors/groups/outlines need extra keys or their
own notifications. A memo lives on its font when attr is supplied; pass-local
callers may reuse one dependency check only while inputs remain unchanged.

Mirror: relations-adjust-rf-ext/RelationsAdjust.roboFontExt/lib/font_cache.py
This module is intentionally vendored between the repo tree and the RelationsAdjust.roboFontExt bundle so the extension installs standalone in RoboFont while the CLI/tests still exercise the same logic. Keep both sides in sync.
This is the editable copy. Re-run tools/sync_bundle_mirrors.py in relations-adjust-rf-ext after changing it.
"""
from __future__ import annotations
import hashlib
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
_cache_invalidation_generation = 0
_font_cache_generations: Dict[str, int] = {}
_GENERATION_LIMIT = 64
_sha_by_stat: Dict[str, Tuple[int, int, str]] = {}
_fea_error_seq = 0

def font_cache_identity(font: Any) -> str:
    """Stable per-font key so walkers are not shared across UFOs with the same FEA."""
    try:
        if hasattr(font, 'path') and font.path:
            return str(Path(font.path).resolve())
    except Exception:
        pass
    return f'id:{id(font)}'

def cache_invalidation_token(font: Any) -> Tuple[int, int]:
    """Cheaply detect walker invalidations at callers with their own memo."""
    font_id = font_cache_identity(font)
    return invalidation_token_for_identity(font_id)

def invalidation_token_for_identity(font_id: str) -> Tuple[int, int]:
    """:func:`cache_invalidation_token` for a caller that already holds the identity.

    Two dict reads and nothing else. ``font_cache_identity`` resolves the UFO
    path, so a read path calling it per read pays for a syscall to learn
    something that changes only when the font's path moves; such a caller
    holds the identity, re-derives it on a path change, and asks here
    (``secure_attach.py``'s preview staleness guard is the case).
    """
    return (_cache_invalidation_generation, _font_cache_generations.get(font_id, 0))

def _bump_font_generation(font_id: str) -> None:
    """Advance one font's generation, keeping the counters bounded.

    An unsaved font's identity carries ``id(font)``, so these accumulate for
    the whole session. Dropping a counter would hand that font back a token a
    host memo may still hold, so an overflow folds into the global generation
    instead: every memo refreshes once, and no token is ever reused.
    """
    global _cache_invalidation_generation
    if font_id not in _font_cache_generations and len(_font_cache_generations) >= _GENERATION_LIMIT:
        _cache_invalidation_generation += 1
        _font_cache_generations.clear()
    _font_cache_generations[font_id] = _font_cache_generations.get(font_id, 0) + 1

def _features_fea_path(font: Any) -> Optional[Path]:
    """Locate features.fea for a given font.

    Tries common shapes: font.path / 'features.fea', font.features.path, etc.
    Returns None if no readable features.fea can be found.
    """
    candidates = []
    try:
        if hasattr(font, 'path') and font.path:
            candidates.append(Path(font.path) / 'features.fea')
    except Exception:
        pass
    try:
        if hasattr(font, 'features') and hasattr(font.features, 'path') and font.features.path:
            candidates.append(Path(font.features.path))
    except Exception:
        pass
    for c in candidates:
        if c.is_file():
            return c
    return None

def _fea_sha(fea_path: Path) -> str:
    """SHA-256 of the FEA file contents, used as a cache invalidation key."""
    h = hashlib.sha256()
    with fea_path.open('rb') as f:
        for chunk in iter(lambda: f.read(8192), b''):
            h.update(chunk)
    return h.hexdigest()

def _as_key_tuple(value: Any) -> Tuple:
    """*value* as a tuple, wrapping a scalar rather than iterating it.

    An iterable passes through as its items; a scalar — and a string or bytes,
    which are iterable but never meant as a sequence of key parts — becomes a
    one-item tuple. Plain ``tuple(value)`` cannot be used: a bare string
    fingerprint would explode into one element per character, still a usable
    key but one that compares equal to a different caller's character sequence,
    and an int would raise ``TypeError`` from inside a cache key where the
    traceback names neither the caller nor the value.

    It does not make a key part hashable: an iterable of lists still produces a
    tuple of lists, and the ``TypeError`` surfaces at the dict lookup as it did
    before. Only the scalar and string cases are rescued here.
    """
    if isinstance(value, tuple):
        return value
    if isinstance(value, (str, bytes)):
        return (value,)
    try:
        return tuple(value)
    except TypeError:
        return (value,)

def font_dependency_key(font: Any, *, profile_fingerprint: Any=(), extra: Any=()) -> Tuple:
    """The key every per-font cache in this bundle holds and re-checks on read.

    The module docstring states its lifetime and dependencies. The tuple is
    opaque to callers: compare it rather than unpacking it.

    ``profile_fingerprint`` and ``extra`` each take a tuple or list of key
    parts, or a single scalar — a lone string or int is wrapped, not iterated.
    Both default to ``()``, which contributes nothing.

    Cheap enough for an interactive read path — the FEA hash is memoized on
    ``(path, mtime, size)``, so a hit costs one ``stat``. Not cheap enough for a
    *per-read* path: a caller reading many times inside one pass should compute
    the key once per pass (``walker_access_mixin.WalkerAccessMixin``).
    """
    fea_path = _features_fea_path(font)
    try:
        fea_sha: Any = _fea_sha(fea_path) if fea_path is not None else None
    except OSError:
        global _fea_error_seq
        _fea_error_seq += 1
        fea_sha = ('__fea_oserror__', _fea_error_seq)
    return (font_cache_identity(font), fea_sha, cache_invalidation_token(font), _as_key_tuple(profile_fingerprint), _as_key_tuple(extra))

class FontScopedMemo:
    """A per-font dict that empties itself when :func:`font_dependency_key` moves.

    The declared way to hold a per-font cache here. Nothing registers it and no
    invalidation site knows about it; a stale entry cannot be served because the
    key is checked on the way in::

        _MEMO = FontScopedMemo(attr="_ra_decomposition_cache")

        memo = _MEMO.memo(font)
        if memo is not None and name in memo:
            return memo[name]

    ``attr`` stores the dict on the font object, for a memo that must die with
    the font; a font that will not carry the attribute gets ``None`` and its
    caller recomputes. Without ``attr`` the dict is held here, keyed by font
    identity, and ``memo()`` never returns ``None``.

    ``profile_fingerprint`` and ``extra`` are per-call, because one memo may
    legitimately serve several profiles; passing different values returns
    different dicts rather than the same one under a changing key.

    Only answers belong in the dict. A failure is not an answer — caching one
    freezes a transient block in until the key happens to move.
    """

    def __init__(self, attr: Optional[str]=None) -> None:
        self._attr = attr
        self._by_font: Dict[Tuple, Tuple[Tuple, Dict, Any]] = {}

    def memo(self, font: Any, *, profile_fingerprint: Any=(), extra: Any=()) -> Optional[Dict]:
        """This font's dict under the current key, or ``None`` when unstorable."""
        if font is None:
            return None
        key = font_dependency_key(font, profile_fingerprint=profile_fingerprint, extra=extra)
        if self._attr is not None:
            held = getattr(font, self._attr, None)
            if isinstance(held, tuple) and len(held) == 2 and (held[0] == key):
                return held[1]
            fresh: Dict = {}
            try:
                setattr(font, self._attr, (key, fresh))
            except Exception:
                return None
            return fresh
        slot = (key[0], key[3], key[4])
        held_entry = self._by_font.get(slot)
        if held_entry is not None and held_entry[0] == key and (held_entry[2] is font):
            return held_entry[1]
        fresh = {}
        self._by_font[slot] = (key, fresh, font)
        return fresh

    def clear(self, font: Any=None) -> None:
        """Drop one font's dicts, or every font's.

        Callers do not need this to stay correct — the key already does that.
        It exists for a caller that wants the memory back, or that knows an
        input the key cannot see (an anchor move, a group edit) has changed.
        """
        if self._attr is not None:
            if font is not None:
                try:
                    delattr(font, self._attr)
                except Exception:
                    pass
            return
        if font is None:
            self._by_font.clear()
            return
        font_id = font_cache_identity(font)
        for slot in [s for s in self._by_font if s[0] == font_id]:
            del self._by_font[slot]

def invalidate_font_dependencies(font: Any=None) -> None:
    """Advance the dependency epoch for one font, or for all fonts."""
    global _cache_invalidation_generation
    if font is None:
        _cache_invalidation_generation += 1
        _font_cache_generations.clear()
    else:
        _bump_font_generation(font_cache_identity(font))
