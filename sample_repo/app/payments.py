from . import db
from .utils.dates import delivery_date

RATES = {"RUB": 1, "USD": 90, "EUR": 100}


def convert(amount, currency):
    return amount * RATES[currency]


def apply_discount(total, code):
    """Скидка по промокоду. Длинная функция нужна, чтобы показать, как равные куски рвут код."""
    if code is None:
        return total
    table = {"SPRING": 0.10, "VIP": 0.20, "FRIEND": 0.05}
    percent = table.get(code, 0)
    if percent == 0:
        return total
    result = total * (1 - percent)
    if result < 0:
        result = 0
    if result > total:
        result = total
    return round(result, 2)


def pay(order_id, amount, currency="RUB", code=None):
    total = apply_discount(convert(amount, currency), code)
    db.save(order_id, {"total": total, "delivery": str(delivery_date())})
    return total
