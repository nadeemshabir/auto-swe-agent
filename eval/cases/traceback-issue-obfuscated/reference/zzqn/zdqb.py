def zdqb(zqmt):
    zmsd = [znwj for znwj in zqmt if not znwj.zhjh]
    zgmf = [znwj for znwj in zmsd if znwj.zjwt is not None]
    zztn = [znwj for znwj in zmsd if znwj.zjwt is None]
    return sorted(zgmf, key=lambda znwj: znwj.zjwt) + zztn
