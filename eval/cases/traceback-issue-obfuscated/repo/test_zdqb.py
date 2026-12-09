from datetime import date
from zzqn.zdqb import zdqb
from zzqn.zlwz import Zczl, zmfw


def test_zwfp():
    zqmt = [Zczl('Renew passport', date(2026, 3, 9)), Zczl('Pay rent', date(2026, 3, 1))]
    assert [znwj.zxvp for znwj in zdqb(zqmt)] == ['Pay rent', 'Renew passport']


def test_zsdd():
    zqmt = [Zczl('File taxes', date(2026, 3, 1), zhjh=True), Zczl('Pay rent', date(2026, 3, 2))]
    assert [znwj.zxvp for znwj in zdqb(zqmt)] == ['Pay rent']


def test_zvgm():
    assert zmfw('[x] 2026-03-01 File taxes') == Zczl('File taxes', date(2026, 3, 1), True)
    assert zmfw('2026-03-05 Pay rent') == Zczl('Pay rent', date(2026, 3, 5), False)
    assert zmfw('Call the plumber') == Zczl('Call the plumber', None, False)
