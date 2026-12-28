"""Just enough protobuf to read the records Spotify stores: each field comes back as (number, value)."""

BASE62 = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"


def varint(b, i):
    n = shift = 0
    while True:
        c = b[i]
        i += 1
        n |= (c & 127) << shift
        shift += 7
        if c < 128:
            return n, i


def fields(b):
    # millions of these are read, nearly all with numbers below 128: those skip the call to varint()
    i, end, out = 0, len(b), []
    while i < end:
        key = b[i]
        if key < 128:
            i += 1
        else:
            key, i = varint(b, i)
        wire = key & 7
        if wire == 0 or wire == 2:
            n = b[i]
            if n < 128:
                i += 1
            else:
                n, i = varint(b, i)
            if wire == 0:
                out.append((key >> 3, n))
                continue
        elif wire == 1 or wire == 5:
            n = 8 if wire == 1 else 4
        else:
            raise ValueError("wire type")
        if i + n > end:
            raise ValueError("truncated")
        out.append((key >> 3, b[i : i + n]))
        i += n
    return out


def get(b, *path, default=b""):
    """The first field found by following these field numbers down from b."""
    for number in path:
        b = next((v for n, v in fields(b) if n == number), None)
        if b is None:
            return default
    return b


def track_id(gid):
    n, s = int.from_bytes(gid, "big"), ""
    while n:
        n, digit = divmod(n, 62)
        s = BASE62[digit] + s
    return s.rjust(22, "0")
