"""Contextual GPOS writers and their shared headless core."""

from __future__ import annotations

import importlib

_TOP_LEVEL_EXPORTS = {
    "ckernFeatureWriter": "contextual.ckern.ckernFeatureWriter",
    "cmarkFeatureWriter": "contextual.cmark.cmarkFeatureWriter",
}

__all__ = list(_TOP_LEVEL_EXPORTS)


def __getattr__(name: str):
    target = _TOP_LEVEL_EXPORTS.get(name)
    if target is not None:
        return importlib.import_module(target)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

