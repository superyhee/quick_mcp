from . import cart


def summary(orders):
    """汇总多个订单，每个订单用 cart.calc_total 计算。"""
    totals = [cart.calc_total(o) for o in orders]
    return f"{len(totals)} orders, total {sum(totals):.2f}"
