"""In-memory order store and domain operations for the Orders FastMCP server."""

from __future__ import annotations

import logging

import pydantic

logger = logging.getLogger(__name__)

_CANCELLABLE_STATUSES: frozenset[str] = frozenset({"PROCESSING", "SHIPPED"})


class OrderNotFoundError(LookupError):
    """Raised when an order identifier does not exist in the order store."""


class OrderCancellationError(ValueError):
    """Raised when an order is in a state that cannot be cancelled."""


class OrderRecord(pydantic.BaseModel):
    """Customer order record in the in-memory store.

    Attributes:
        order_id: Identifier of the order in `A-<digits>` format.
        customer: Customer full name or identifier.
        status: Current fulfillment status of the order.
        items: Line item descriptions.
        total_usd: Total order value in USD.
    """

    order_id: str = pydantic.Field(description="Identifier of the order in A-<digits> format.")
    customer: str = pydantic.Field(description="Customer full name or identifier.")
    status: str = pydantic.Field(description="Current fulfillment status of the order.")
    items: list[str] = pydantic.Field(default_factory=list, description="Line item descriptions.")
    total_usd: float = pydantic.Field(ge=0.0, description="Total order value in USD.")


_INITIAL_ORDERS: dict[str, OrderRecord] = {
    "A-1001": OrderRecord(
        order_id="A-1001",
        customer="Alice Rivera",
        status="SHIPPED",
        items=["GKE Enterprise Router", "Fiber Patch Cable"],
        total_usd=249.50,
    ),
    "A-1002": OrderRecord(
        order_id="A-1002",
        customer="Ben Chen",
        status="PROCESSING",
        items=["Cloud Hardware Security Key"],
        total_usd=55.00,
    ),
    "A-1003": OrderRecord(
        order_id="A-1003",
        customer="Clara Singh",
        status="DELIVERED",
        items=["Rackmount Switch 24-Port"],
        total_usd=410.00,
    ),
}

_ORDER_STORE: dict[str, OrderRecord] = {key: record.model_copy(deep=True) for key, record in _INITIAL_ORDERS.items()}


def reset_order_store() -> None:
    """Resets the in-memory order store to its initial seed state."""
    _ORDER_STORE.clear()
    for key, record in _INITIAL_ORDERS.items():
        _ORDER_STORE[key] = record.model_copy(deep=True)


def lookup_order(order_id: str) -> OrderRecord:
    """Returns the order record for an order ID.

    Args:
        order_id: Identifier of the order to look up.

    Returns:
        Deep copy of the matching `OrderRecord`.

    Raises:
        OrderNotFoundError: If `order_id` does not exist in the store.
    """
    record = _ORDER_STORE.get(order_id)
    if record is None:
        logger.info("Order lookup missed for order_id=%s", order_id)
        raise OrderNotFoundError(f"Order '{order_id}' was not found.")
    logger.info("Order lookup matched order_id=%s status=%s", order_id, record.status)
    return record.model_copy(deep=True)


def cancel_existing_order(order_id: str) -> OrderRecord:
    """Cancels an existing `PROCESSING` or `SHIPPED` order in the store.

    Args:
        order_id: Identifier of the order to cancel.

    Returns:
        Deep copy of the updated `OrderRecord` with status `CANCELLED`.

    Raises:
        OrderNotFoundError: If `order_id` does not exist in the store.
        OrderCancellationError: If the order status is `DELIVERED` or `CANCELLED`.
    """
    record = _ORDER_STORE.get(order_id)
    if record is None:
        logger.warning("Order cancellation requested for unknown order_id=%s", order_id)
        raise OrderNotFoundError(f"Order '{order_id}' was not found.")
    if record.status not in _CANCELLABLE_STATUSES:
        logger.warning(
            "Order cancellation rejected for order_id=%s with status=%s",
            order_id,
            record.status,
        )
        raise OrderCancellationError(f"Order '{order_id}' cannot be cancelled because its status is {record.status}.")
    updated = record.model_copy(update={"status": "CANCELLED"}, deep=True)
    _ORDER_STORE[order_id] = updated
    logger.info("Order cancelled for order_id=%s", order_id)
    return updated.model_copy(deep=True)
