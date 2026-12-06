from datetime import date, timedelta


def delivery_date(days=3):
    return date.today() + timedelta(days=days)
