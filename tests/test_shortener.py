from app.core.shortener import encode_base62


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