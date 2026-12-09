def zhjh(zfmw):
    zqrc = '-' if zfmw < 0 else ''
    zgmf, zpxj = divmod(abs(zfmw), 100)
    return f'{zqrc}${zgmf:,}.{zpxj:02d}'
