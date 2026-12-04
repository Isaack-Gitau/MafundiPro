"""Provider contracts for verification message delivery."""

from dataclasses import dataclass
from typing import Protocol


class VerificationDeliveryRejected(Exception):
    """The provider definitively rejected the delivery request."""


@dataclass(frozen=True)
class VerificationDeliveryAccepted:
    """Explicit confirmation that a provider accepted a delivery request."""

    provider_reference: str | None = None


class VerificationDeliveryProvider(Protocol):
    """Transport interface implemented by WhatsApp and email adapters."""

    def send_whatsapp(
        self,
        *,
        destination: str,
        code: str,
    ) -> VerificationDeliveryAccepted: ...

    def send_email(
        self,
        *,
        destination: str,
        code: str,
    ) -> VerificationDeliveryAccepted: ...
