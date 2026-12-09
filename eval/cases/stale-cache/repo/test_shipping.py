from shipping import quote


def test_first_kilogram():
    assert quote(1, "domestic") == 500


def test_extra_kilograms():
    assert quote(3, "europe") == 1800


def test_express_doubles_the_price():
    assert quote(5, "world", express=True) == 8000
