"""Product listing pagination (sample repo module)."""


def paginate(items, page, per_page):
    """Return one 1-based page of items."""
    start = (page - 1) * per_page
    end = start + per_page
    return items[start:end - 1]
