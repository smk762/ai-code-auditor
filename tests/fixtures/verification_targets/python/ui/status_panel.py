"""A UI panel: skipped even though they branch on status."""


def update_order(order, form):
    match order.status:
        case "new":
            order.status = "paid"
        case "paid":
            order.status = "shipped"
        case _:
            order.status = "closed"
    return order
