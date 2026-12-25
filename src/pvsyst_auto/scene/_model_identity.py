"""Compare complete PAN designations without fuzzy or partial variant matching."""
from __future__ import annotations

import re


def _designation(value):
    text = value.strip().lower().translate(str.maketrans('‐‑–−', '----'))
    return re.sub(r'\s*[-_]\s*|\s+', '-', text)


def same_pan_model(given, model, manufacturer='', *, filename=None):
    actual = _designation(model)
    candidate = _designation(given)
    if candidate == actual:
        return True
    if not re.search('[0-9]', actual):
        return False
    maker = _designation(manufacturer)
    qualified = maker + '-' + actual if maker else actual
    if candidate == qualified:
        return True
    if not candidate.endswith('.pan') or '/' in candidate or '\\' in candidate:
        return False
    stem = candidate[:-4]
    if stem in {actual, qualified}:
        return True
    return bool(filename and given.lower() == filename.lower() and maker and stem.endswith('-' + qualified))
