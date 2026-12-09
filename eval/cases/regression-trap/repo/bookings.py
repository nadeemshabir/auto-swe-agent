"""Room bookings. A stay is a (check_in, check_out) pair of dates."""
from days import each_day


def nights(check_in, check_out):
    """The nights of a stay, each given as the date it starts on."""
    return list(each_day(check_in, check_out))


def price(check_in, check_out, nightly_rate):
    return len(nights(check_in, check_out)) * nightly_rate


def clashes(stay, other):
    """True when two stays need the same room on the same night."""
    return bool(set(nights(*stay)) & set(nights(*other)))
