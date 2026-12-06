from . import db, payments


class Order:
    def __init__(self, order_id, amount):
        self.order_id = order_id
        self.amount = amount

    def checkout(self, currency="RUB", code=None):
        return payments.pay(self.order_id, self.amount, currency, code)

    def status(self):
        return "paid" if db.load(self.order_id) else "new"
