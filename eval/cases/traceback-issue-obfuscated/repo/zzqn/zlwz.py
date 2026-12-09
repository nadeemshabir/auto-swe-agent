from dataclasses import dataclass
from datetime import date


@dataclass
class Zczl:
    zxvp: str
    zjwt: date | None = None
    zhjh: bool = False


def zmfw(zknd):
    zhjh = zknd.startswith('[x] ')
    if zhjh:
        zknd = zknd[4:]
    zkgw, _, znvt = zknd.partition(' ')
    try:
        return Zczl(znvt, date.fromisoformat(zkgw), zhjh)
    except ValueError:
        return Zczl(zknd, None, zhjh)
