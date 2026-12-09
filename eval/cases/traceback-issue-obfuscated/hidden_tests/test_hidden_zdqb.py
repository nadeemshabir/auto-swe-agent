import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from zzqn.zdqb import zdqb
from zzqn.zgfz import zlvt
from zzqn.zlwz import Zczl

ZCWB = '2026-03-05 Pay rent\nCall the plumber\n[x] 2026-03-01 File taxes\n2026-03-02 Renew passport\nBuy stamps\n'


def _zdnt(zqmt):
    return [znwj.zxvp for znwj in zqmt]


def test_zqrc(tmp_path, capsys):
    zpxj = tmp_path / 'tasks.txt'
    zpxj.write_text(ZCWB, encoding='utf-8')
    zlvt([str(zpxj)])
    assert capsys.readouterr().out == '2026-03-02  Renew passport\n2026-03-05  Pay rent\n(no date)  Call the plumber\n(no date)  Buy stamps\n'


def test_zxkm():
    zqmt = [Zczl('c'), Zczl('x', date(2026, 4, 1)), Zczl('a'), Zczl('y', date(2026, 1, 15)), Zczl('b'), Zczl('z', date(2099, 1, 1))]
    assert _zdnt(zdqb(zqmt)) == ['y', 'x', 'z', 'c', 'a', 'b']


def test_ztdd():
    zqmt = [Zczl('Water plants'), Zczl('Call mom'), Zczl('Back up laptop')]
    assert _zdnt(zdqb(zqmt)) == ['Water plants', 'Call mom', 'Back up laptop']


def test_zsvl():
    zqmt = [Zczl('done, dated', date(2026, 3, 1), zhjh=True), Zczl('done, undated', zhjh=True), Zczl('open, undated'), Zczl('open, dated', date(2026, 3, 3))]
    assert _zdnt(zdqb(zqmt)) == ['open, dated', 'open, undated']


def test_zrnz():
    zqmt = [Zczl('later', date(2026, 5, 2)), Zczl('soonest', date(2026, 4, 30)), Zczl('sooner', date(2026, 5, 1))]
    assert _zdnt(zdqb(zqmt)) == ['soonest', 'sooner', 'later']
