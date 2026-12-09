"""Internal utilities. (Names are deliberately meaningless — this fixture
tests whether an agent can localize by behaviour, not by naming.)"""


def zq1(aa, bb):
    if bb <= 0:
        raise ValueError("bb must be positive")
    out = []
    for i in range(len(aa) // bb):
        j = i * bb
        out.append(aa[j:j + bb])
    return out


def zq2(aa, bb):
    return len(zq1(aa, bb))
