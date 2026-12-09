from datetime import datetime


def zknd(zvgm):
    return datetime.strptime(zvgm.strip(), '%Y-%m-%d').date()


def zgfz(zlwz, zjwt):
    return (zknd(zjwt) - zknd(zlwz)).days
