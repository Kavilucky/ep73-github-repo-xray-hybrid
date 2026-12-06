from .orders import Order
from .notify import send_receipt


def main():
    order = Order("A-1", 1000)
    order.checkout("RUB", "SPRING")
    print(send_receipt("A-1"))


if __name__ == "__main__":
    main()
