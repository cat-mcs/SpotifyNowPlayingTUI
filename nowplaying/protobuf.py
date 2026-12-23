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


def fields(b):  # the library reads millions of these: one-byte numbers, by far the most, skip varint()
    i, end, out = 0, len(b), []
    add = out.append
    while i < end:
        k = b[i]
        if k < 128:
            i += 1
        else:
            k, i = varint(b, i)
        wire = k & 7
        if wire == 0:
            v = b[i]
            if v < 128:
                i += 1
            else:
                v, i = varint(b, i)
            add((k >> 3, v))
            continue
        if wire == 2:
            n = b[i]
            if n < 128:
                i += 1
            else:
                n, i = varint(b, i)
        elif wire == 1 or wire == 5:
            n = 8 if wire == 1 else 4
        else:
            raise ValueError("wire type")
        if i + n > end:
            raise ValueError("truncated")
        add((k >> 3, b[i : i + n]))
        i += n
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
