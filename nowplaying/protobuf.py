"""Just enough protobuf to read the records Spotify stores: every field comes back as (number, value)."""

B62 = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"


def varint(b, i):
    r = s = 0
    while True:
        c = b[i]
        i += 1
        r |= (c & 127) << s
        s += 7
        if c < 128:
            return r, i


def fields(b):
    i, out = 0, []
    while i < len(b):
        k, i = varint(b, i)
        wire = k & 7
        if wire == 0:
            v, i = varint(b, i)
        else:
            if wire == 2:
                n, i = varint(b, i)
            elif wire in (1, 5):
                n = 8 if wire == 1 else 4
            else:
                raise ValueError("wire type")
            if i + n > len(b):
                raise ValueError("truncated")
            v = b[i : i + n]
            i += n
        out.append((k >> 3, v))
    return out


def sub(b, *path):
    for k in path:
        b = next(v for n, v in fields(b) if n == k)
    return b


def track_id(gid):
    n, s = int.from_bytes(gid, "big"), ""
    while n:
        n, r = divmod(n, 62)
        s = B62[r] + s
    return s.rjust(22, "0")
