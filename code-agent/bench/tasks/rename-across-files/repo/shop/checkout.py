from .cart import calc_total


def checkout(items, member=False):
    # 会员打 9 折，折扣由 calc_total 统一计算
    total = calc_total(items, discount=0.1 if member else 0.0)
    return {"total": total, "member": member}
