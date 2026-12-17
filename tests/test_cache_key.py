import pytest

from verdict.cache_key import cache_key, canonical_json

REQUEST = {
    "model": "mock-a",
    "messages": [{"role": "user", "content": "What is 17 + 25?"}],
    "temperature": 0.7,
    "max_tokens": 16,
}


def test_key_order_does_not_change_the_key() -> None:
    reordered = dict(reversed(list(REQUEST.items())))

    assert cache_key(reordered, sample_index=0) == cache_key(REQUEST, sample_index=0)


def test_each_sample_has_its_own_key() -> None:
    assert cache_key(REQUEST, sample_index=0) != cache_key(REQUEST, sample_index=1)


def test_a_non_finite_number_is_rejected() -> None:
    with pytest.raises(ValueError):
        cache_key({**REQUEST, "temperature": float("nan")}, sample_index=0)


def test_the_key_is_a_sha256_hex_digest() -> None:
    key = cache_key(REQUEST, sample_index=0)

    assert len(key) == 64
    assert all(c in "0123456789abcdef" for c in key)


def test_canonical_json_is_compact_sorted_utf8() -> None:
    assert canonical_json({"b": 1, "a": "ação"}) == '{"a":"ação","b":1}'.encode()
