"""Хранилище заказов в памяти."""
ORDERS = {}


def save(order_id, data):
    ORDERS[order_id] = dict(data)


def load(order_id):
    return ORDERS.get(order_id)
