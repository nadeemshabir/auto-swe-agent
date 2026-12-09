from zdnt import zgfz, zknd

ZCWB = 'Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec'.split()


def zkgw(zvgm):
    zdqb = zknd(zvgm)
    return f'{zdqb.day} {ZCWB[zdqb.month - 1]} {zdqb.year}'


def zlvt(zjxk, zztn, zwfp):
    zfmw = zgfz(zwfp, zztn)
    if zfmw == 0:
        return f'{zjxk} is today'
    return f'{zjxk} is in {zfmw} days ({zkgw(zztn)})'
