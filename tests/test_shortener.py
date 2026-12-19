import pytest

from app.core.shortener import BASE, candidate_codes, encode_base62, scrambled_code

MULT = 2_176_477_521_739


def test_encode_zero():
    assert encode_base62(0) == "0"


def test_encode_single_digit_boundaries():
    assert encode_base62(9) == "9"
    assert encode_base62(10) == "a"
    assert encode_base62(61) == "Z"


def test_encode_rollover():
    assert encode_base62(62) == "10"


def test_encode_large_number():
    assert encode_base62(100_001) == "q0V"


def test_encode_rejects_negative():
    with pytest.raises(ValueError):
        encode_base62(-1)


def test_scrambled_code_is_a_bijection_on_small_space():
    # Width 2 => 62**2 = 3844 values: every ID must map to a distinct code.
    codes = {scrambled_code(i, 2, MULT) for i in range(BASE**2)}
    assert len(codes) == BASE**2


def test_scrambled_codes_are_fixed_width_and_spread_out():
    codes = [scrambled_code(i, 7, MULT) for i in range(1, 50)]
    assert all(len(c) == 7 for c in codes)
    assert len(set(codes)) == len(codes)
    assert len({c[0] for c in codes}) > 10


def test_candidate_codes_grow_in_width():
    widths = [len(c) for c in candidate_codes(42, 7, MULT)]
    assert widths == [7, 8, 9, 10]


def test_candidate_codes_handle_ids_beyond_min_width():
    first = next(candidate_codes(BASE**7 + 5, 7, MULT))
    assert len(first) == 8
