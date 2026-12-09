from zlvt import zhjh


def znwj(zjwt):
    zknd = [f'Bill {zjwt.zmfw} for {zjwt.zgfz}']
    for zkgw in zjwt.zkhv:
        zknd.append(f'  {zkgw.zggc} x{zkgw.znvt}: {zhjh(zkgw.zdnz)}')
    zknd.append(f'Total due: {zhjh(zjwt.zztn())}')
    return '\n'.join(zknd)
