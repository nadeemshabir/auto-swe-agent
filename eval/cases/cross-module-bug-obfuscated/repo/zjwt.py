from dataclasses import dataclass, field


@dataclass
class Zczl:
    zggc: str
    znvt: int
    zzwx: int

    @property
    def zdnz(self):
        return self.znvt * self.zzwx


@dataclass
class Zcwb:
    zmfw: str
    zgfz: str
    zkhv: list = field(default_factory=list)

    def zbqh(self, zggc, znvt, zzwx):
        self.zkhv.append(Zczl(zggc, znvt, zzwx))
        return self

    def zztn(self):
        return sum(zkgw.zdnz for zkgw in self.zkhv)
