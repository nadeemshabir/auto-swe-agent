import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from zgmf import zkgw, zlvt


def test_znvt():
    assert zkgw('2024-03-05') == '5 Mar 2024'


def test_zmfw():
    assert zkgw('2024-03-15') == '15 Mar 2024'


def test_zqmt():
    assert zkgw('2024-01-01') == '1 Jan 2024'


def test_zsdd():
    assert zlvt('Team offsite', '2024-04-04', zwfp='2024-03-05') == 'Team offsite is in 30 days (4 Apr 2024)'
