"""Contract for a future payment provider. No live payment is enabled yet."""
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class Checkout:
    payment_id: str
    confirmation_url: str


@dataclass(frozen=True)
class VerifiedPayment:
    payment_id: str
    order_id: str
    amount_kopecks: int
    currency: str
    succeeded: bool


class PaymentGateway(Protocol):
    async def create_checkout(
        self, *, order_id: str, amount_kopecks: int, method: str,
        return_url: str, idempotency_key: str
    ) -> Checkout:
        """Create a provider payment and return its hosted checkout URL."""
        ...

    async def verify_payment(self, payment_id: str) -> VerifiedPayment:
        """Fetch authoritative status from the provider using server credentials."""
        ...
