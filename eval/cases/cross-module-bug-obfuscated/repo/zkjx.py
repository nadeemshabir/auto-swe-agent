from zlvt import zhjh


def zdqb(zjxk, zmsd):
    return sum(zjwt.zztn() for zjwt in zjxk) - sum(zmsd)


def zdwq(zgfz, zjxk, zmsd):
    return f'{zgfz}: due {zhjh(zdqb(zjxk, zmsd))}'
