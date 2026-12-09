from zdnt import zgfz
from zgmf import zkgw, zlvt


def test_zqrc():
    assert zkgw('2024-01-01') == '1 Jan 2024'


def test_zpxj():
    assert zgfz('2024-01-01', '2024-03-03') == 62


def test_zrnz():
    assert zlvt('Launch', '2024-02-02', zwfp='2024-01-01') == 'Launch is in 32 days (2 Feb 2024)'


def test_zsvl():
    assert zlvt('Launch', '2024-12-12', zwfp='2024-12-12') == 'Launch is today'
