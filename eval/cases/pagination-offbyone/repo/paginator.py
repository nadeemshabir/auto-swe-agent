"""A tiny pagination helper used by the (fictional) API layer."""


def paginate(items, page_size):
    """Split `items` into consecutive pages of `page_size`.

    BUG (planted for eval): integer division drops the final partial page.
    """
    if page_size <= 0:
        raise ValueError("page_size must be positive")
    pages = []
    for i in range(len(items) // page_size):
        start = i * page_size
        pages.append(items[start:start + page_size])
    return pages


def page_count(items, page_size):
    """How many pages paginate() returns."""
    return len(paginate(items, page_size))
