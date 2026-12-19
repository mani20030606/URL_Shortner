ALPHABET = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
BASE = len(ALPHABET)  # 62


def encode_base62(num: int) -> str:
    """Convert a non-negative integer into a Base62 string."""
    if num < 0:
        raise ValueError("num must be non-negative")
    if num == 0:
        return ALPHABET[0]

    chars = []
    while num > 0:
        num, remainder = divmod(num, BASE)
        chars.append(ALPHABET[remainder])

    return "".join(reversed(chars))


def scrambled_code(row_id: int, width: int, multiplier: int) -> str:
    """Map an ID to a fixed-width code that does not reveal neighbouring IDs.

    `x -> (x * multiplier) mod 62**width` is a bijection on [0, 62**width) when
    the multiplier is coprime with 62, so two different IDs never produce the
    same code of the same width. Consecutive IDs land far apart, so codes can't
    be enumerated by counting. This is obfuscation, not cryptography: links are
    not secrets.
    """
    space = BASE**width
    if not 0 <= row_id < space:
        raise ValueError(f"row_id {row_id} does not fit in {width} base62 chars")
    return encode_base62((row_id * multiplier) % space).rjust(width, ALPHABET[0])


def candidate_codes(row_id: int, min_width: int, multiplier: int, attempts: int = 4):
    """Yield successively wider codes for one ID.

    Each width is its own bijection, so if a custom alias already took the
    7-char code, the 8-char code for the same ID is still unique among
    generated codes.
    """
    width = min_width
    while BASE**width <= row_id:
        width += 1
    for extra in range(attempts):
        yield scrambled_code(row_id, width + extra, multiplier)
