"""In-memory shipment tracking models and seed lookup for the Shipping Agent."""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping

import pydantic

logger = logging.getLogger(__name__)

_ORDER_ID_EXACT_PATTERN = re.compile(r"^A-\d+$", re.IGNORECASE)

_SHIPMENT_STATUSES: Mapping[str, str] = {
    "A-1001": "SHIPPED",
    "A-1002": "PROCESSING",
    "A-1003": "DELIVERED",
}


class ShippingStatusResponse(pydantic.BaseModel):
    """Carrier and tracking metadata for an order shipment.

    Attributes:
        order_id: Identifier of the order.
        carrier: Shipping carrier name.
        tracking_number: Carrier tracking identifier.
        shipping_status: Current fulfillment or transit status.
    """

    order_id: str = pydantic.Field(description="Identifier of the order.")
    carrier: str = pydantic.Field(description="Shipping carrier name.")
    tracking_number: str = pydantic.Field(description="Carrier tracking identifier.")
    shipping_status: str = pydantic.Field(description="Current fulfillment or transit status.")


def is_valid_order_id(order_id: str) -> bool:
    """Returns whether `order_id` matches the `A-<digits>` identifier format.

    Args:
        order_id: Candidate order identifier string.

    Returns:
        `True` if `order_id` matches `A-<digits>` (case-insensitive), otherwise `False`.
    """
    return bool(_ORDER_ID_EXACT_PATTERN.fullmatch(order_id.strip()))


def invalid_order_id_response() -> ShippingStatusResponse:
    """Builds the structured response returned when no valid order ID was supplied.

    Returns:
        `ShippingStatusResponse` with `order_id="UNKNOWN"` and `shipping_status="INVALID_ORDER_ID"`.
    """
    return ShippingStatusResponse(
        order_id="UNKNOWN",
        carrier="NONE",
        tracking_number="UNASSIGNED",
        shipping_status="INVALID_ORDER_ID",
    )


def lookup_shipping_status(order_id: str) -> ShippingStatusResponse:
    """Returns shipping carrier and tracking metadata for `order_id`.

    Normalizes case before lookup and refuses to log unvalidated input text.

    Args:
        order_id: Identifier of the order to inspect.

    Returns:
        `ShippingStatusResponse` with carrier details, `NOT_FOUND` values if unknown,
        or `INVALID_ORDER_ID` values if `order_id` is malformed.
    """
    normalized_id = order_id.strip().upper()
    if not is_valid_order_id(normalized_id):
        logger.warning("Shipment lookup rejected malformed order_id")
        return invalid_order_id_response()

    status = _SHIPMENT_STATUSES.get(normalized_id)
    if status is None:
        logger.info("Shipment lookup missed for order_id=%s", normalized_id)
        return ShippingStatusResponse(
            order_id=normalized_id,
            carrier="NONE",
            tracking_number="UNASSIGNED",
            shipping_status="NOT_FOUND",
        )
    logger.info("Shipment lookup matched order_id=%s shipping_status=%s", normalized_id, status)
    return ShippingStatusResponse(
        order_id=normalized_id,
        carrier="CloudFreight",
        tracking_number=f"CF-{normalized_id}",
        shipping_status=status,
    )
