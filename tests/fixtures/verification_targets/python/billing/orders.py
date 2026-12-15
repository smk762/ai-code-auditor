"""An order's lifecycle: a state machine with a transition table."""
from enum import Enum


class OrderState(Enum):
    NEW = "new"
    PAID = "paid"
    SHIPPED = "shipped"
    REFUNDED = "refunded"


TRANSITIONS = {
    (OrderState.NEW, "pay"): OrderState.PAID,
    (OrderState.PAID, "ship"): OrderState.SHIPPED,
    (OrderState.PAID, "refund"): OrderState.REFUNDED,
}


class Order:
    def __init__(self) -> None:
        self.state = OrderState.NEW
        self.paid_cents = 0

    def fire(self, event: str) -> None:
        nxt = TRANSITIONS.get((self.state, event))
        if nxt is None:
            raise ValueError(f"{event} not allowed in {self.state}")
        if nxt is OrderState.REFUNDED:
            self.state = OrderState.REFUNDED
        elif nxt is OrderState.SHIPPED:
            self.state = OrderState.SHIPPED
        else:
            self.state = OrderState.PAID
