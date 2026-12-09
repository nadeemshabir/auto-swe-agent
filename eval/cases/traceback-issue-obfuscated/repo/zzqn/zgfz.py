import sys
from zzqn.zdqb import zdqb
from zzqn.zlwz import zmfw


def zlvt(zfmw):
    with open(zfmw[0], encoding='utf-8') as zjxk:
        zqmt = [zmfw(zknd.strip()) for zknd in zjxk if zknd.strip()]
    for znwj in zdqb(zqmt):
        zzwx = znwj.zjwt.isoformat() if znwj.zjwt else '(no date)'
        print(f'{zzwx}  {znwj.zxvp}')


if __name__ == '__main__':
    zlvt(sys.argv[1:])
