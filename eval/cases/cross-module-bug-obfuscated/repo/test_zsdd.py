from zjwt import Zcwb
from zkjx import zdwq
from zrnz import znwj


def test_zxkm():
    zjwt = Zcwb('INV-1', 'Globex').zbqh('Hosting', 12, 2500).zbqh('Setup', 1, 9999)
    assert znwj(zjwt) == 'Bill INV-1 for Globex\n  Hosting x12: $300.00\n  Setup x1: $99.99\nTotal due: $399.99'


def test_zrxl():
    zjwt = Zcwb('INV-2', 'Initech').zbqh('Licence', 1, 150000)
    assert zdwq('Initech', [zjwt], [50000]) == 'Initech: due $1,000.00'
