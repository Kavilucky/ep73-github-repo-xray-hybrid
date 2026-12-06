from . import db


def send_receipt(order_id):
    order = db.load(order_id)
    return f"Чек по заказу {order_id}: {order['total']} руб."
