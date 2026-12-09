import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from zjwt import Zcwb
from zkjx import zdwq
from zrnz import znwj


def _zdnt():
    return Zcwb('INV-7', 'Acme').zbqh('Consulting', 3, 12000).zbqh('Loyalty discount', 1, -2550)


def test_zvgm():
    assert znwj(_zdnt()) == 'Bill INV-7 for Acme\n  Consulting x3: $360.00\n  Loyalty discount x1: -$25.50\nTotal due: $334.50'


def test_zstp():
    assert zdwq('Acme', [_zdnt()], [40000]) == 'Acme: due -$65.50'


def test_zsvl():
    zlwz = Zcwb('CN-2', 'Acme').zbqh('Refund', 1, -123456)
    assert znwj(zlwz) == 'Bill CN-2 for Acme\n  Refund x1: -$1,234.56\nTotal due: -$1,234.56'


def test_zzqn():
    zqmt = Zcwb('INV-10', 'Hooli').zbqh('Returned item', 2, -500)
    assert znwj(zqmt) == 'Bill INV-10 for Hooli\n  Returned item x2: -$10.00\nTotal due: -$10.00'


def test_ztdd():
    zjwt = Zcwb('INV-9', 'Hooli').zbqh('Stamp', 1, 95)
    assert zdwq('Hooli', [zjwt], [100]) == 'Hooli: due -$0.05'


def test_zwfp():
    zjwt = Zcwb('INV-11', 'Globex').zbqh('Licence', 1, 123456)
    assert znwj(zjwt) == 'Bill INV-11 for Globex\n  Licence x1: $1,234.56\nTotal due: $1,234.56'
    assert zdwq('Globex', [zjwt], [123456]) == 'Globex: due $0.00'
    assert zdwq('Globex', [zjwt], [100000]) == 'Globex: due $234.56'
