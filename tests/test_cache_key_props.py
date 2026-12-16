"""Properties of the cache key, checked on generated inputs (hypothesis)."""

import json

import psycopg
from hypothesis import example, given
from hypothesis import strategies as st
from psycopg.types.json import Jsonb

from verdict.cache_key import cache_key, canonical_json
from verdict.experiment import Params

# Any JSON value: null, booleans, finite numbers, strings, and lists/objects of them.
json_values = st.recursive(
    st.none()
    | st.booleans()
    | st.integers()
    | st.floats(allow_nan=False, allow_infinity=False)
    | st.text(),
    lambda children: st.lists(children) | st.dictionaries(st.text(), children),
    max_leaves=20,
)
json_objects = st.dictionaries(st.text(), json_values)

# Text that can reach a request body: no NUL (rejected when the experiment loads) and no lone
# surrogates (decoding a UTF-8 file never produces them).
body_text = st.text(st.characters(exclude_categories=["Cs"], exclude_characters="\x00"), min_size=1)

# Request bodies as `experiment.py` builds them, with params passed through the real validation.
bodies = st.builds(
    lambda model, contents, params: {
        "model": model,
        "messages": [{"role": "user", "content": content} for content in contents],
        **params.model_dump(),
    },
    body_text,
    st.lists(body_text, min_size=1, max_size=3),
    st.builds(
        Params,
        temperature=st.floats(min_value=-0.0, max_value=2),  # `ge=0` accepts -0.0
        max_tokens=st.integers(min_value=1, max_value=100_000),
    ),
)


def reversed_keys(value: object) -> object:
    """The same JSON value with every object's keys in reverse insertion order."""
    if isinstance(value, dict):
        return {k: reversed_keys(value[k]) for k in reversed(list(value))}
    if isinstance(value, list):
        return [reversed_keys(v) for v in value]
    return value


@given(json_objects, st.integers(min_value=0))
def test_key_order_never_changes_the_key(request: dict, sample_index: int) -> None:
    reordered = reversed_keys(request)

    assert cache_key(reordered, sample_index=sample_index) == cache_key(
        request, sample_index=sample_index
    )


@given(json_objects, st.integers(min_value=0), st.integers(min_value=0))
def test_different_samples_never_share_a_key(request: dict, i: int, j: int) -> None:
    same_key = cache_key(request, sample_index=i) == cache_key(request, sample_index=j)

    assert same_key == (i == j)


@given(json_values)
def test_canonical_json_decodes_back_to_the_same_value(value: object) -> None:
    assert json.loads(canonical_json(value)) == value


NEGATIVE_ZERO = {
    "model": "m",
    "messages": [{"role": "user", "content": "q"}],
    **Params(temperature=-0.0, max_tokens=1).model_dump(),
}


@given(bodies, st.integers(min_value=0))
@example(NEGATIVE_ZERO, 0)  # found by hypothesis once; pinned so every run checks it
def test_the_key_survives_a_round_trip_through_jsonb(
    database_url: str, body: dict, sample_index: int
) -> None:
    # Keys are computed both before storing (run creation) and after reading back (workers).
    with psycopg.connect(database_url) as conn:
        row = conn.execute("select %s::jsonb", (Jsonb(body),)).fetchone()
    assert row is not None

    assert cache_key(row[0], sample_index=sample_index) == cache_key(
        body, sample_index=sample_index
    )
