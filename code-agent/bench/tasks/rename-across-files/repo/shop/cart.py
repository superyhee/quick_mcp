def calc_total(items, discount=0.0):
    """计算购物车总价。items 是 (单价, 数量) 列表，discount 是折扣比例。"""
    subtotal = sum(price * qty for price, qty in items)
    return round(subtotal * (1 - discount), 2)
