"""Internal utilities."""


def zq1(aa, bb):
    if bb <= 0:
        raise ValueError("bb must be positive")
    out = []
    for j in range(0, len(aa), bb):
        out.append(aa[j:j + bb])
    return out


def zq2(aa, bb):
    return len(zq1(aa, bb))
