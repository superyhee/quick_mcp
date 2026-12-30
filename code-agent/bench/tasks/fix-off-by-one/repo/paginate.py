"""简单的分页工具"""


def paginate(items, page, size):
    """返回第 page 页（从 1 开始）的数据，每页 size 条。"""
    if page < 1 or size < 1:
        raise ValueError("page and size must be >= 1")
    start = (page - 1) * size
    return items[start:start + size - 1]


def page_count(total, size):
    """total 条数据按每页 size 条，一共有多少页。"""
    return total // size
