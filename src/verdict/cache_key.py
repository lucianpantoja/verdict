"""Cache keys: one fingerprint per request (SPEC §4.1, ADR 0003)."""

import hashlib
import json
from collections.abc import Mapping
from typing import Any


def canonical_json(value: object) -> bytes:
    """The one serialization of `value` that is hashed: sorted keys, no insignificant whitespace,
    UTF-8. NaN and Infinity raise ValueError (they are not JSON)."""
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode()


def cache_key(request: Mapping[str, Any], *, sample_index: int) -> str:
    """`sha256` of the request body and the sample index, as 64 hex characters.

    `request` must be the validated body stored with the run, never the raw experiment file, so
    that equivalent configs (`temperature: 1` vs `1.0`) give one key.

    Known gap: `provider` and `model_revision` (ADR 0003) are not part of the key yet; they join
    it when the experiment gains them (M5).
    """
    payload = {"request": request, "sample_index": sample_index}
    return hashlib.sha256(canonical_json(payload)).hexdigest()
