ALPHABET = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
BASE = len(ALPHABET)  # 62


def encode_base62(num: int) -> str:
    """Convert a non-negative integer into a Base62 string."""
    if num == 0:
        return ALPHABET[0]

    chars = []
    while num > 0:
        num, remainder = divmod(num, BASE)
        chars.append(ALPHABET[remainder])

    return "".join(reversed(chars))