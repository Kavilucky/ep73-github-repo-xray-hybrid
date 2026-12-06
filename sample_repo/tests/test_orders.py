from app.orders import Order


def test_checkout():
    assert Order("T-1", 100).checkout() == 100
