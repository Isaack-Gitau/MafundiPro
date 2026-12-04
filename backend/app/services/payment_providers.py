from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Protocol
from uuid import uuid4


class PaymentProviderError(Exception):
    """Raised when a payment provider cannot start or confirm a payment."""


class InvalidPaymentProviderResponse(PaymentProviderError):
    """Raised when a provider returns a malformed status response."""


@dataclass(frozen=True)
class StkPushRequest:
    amount: Decimal
    currency_code: str
    payer_phone: str
    reference: str
    description: str


@dataclass(frozen=True)
class StkPushResult:
    checkout_request_id: str
    merchant_request_id: str | None = None


@dataclass(frozen=True)
class StkStatus:
    result_code: int
    amount: Decimal | None = None
    receipt: str | None = None


def validate_stk_status(status: object) -> StkStatus:
    """Validate a provider status response before it can affect a payment."""
    if not isinstance(status, StkStatus):
        raise InvalidPaymentProviderResponse("Malformed provider status response.")

    if (
        not isinstance(status.result_code, int)
        or isinstance(status.result_code, bool)
        or status.result_code < 0
    ):
        raise InvalidPaymentProviderResponse("Malformed provider status response.")

    if status.amount is not None and (
        not isinstance(status.amount, Decimal)
        or not status.amount.is_finite()
        or status.amount <= 0
    ):
        raise InvalidPaymentProviderResponse("Malformed provider status response.")

    if status.receipt is not None and (
        not isinstance(status.receipt, str)
        or not status.receipt.strip()
        or len(status.receipt) > 40
    ):
        raise InvalidPaymentProviderResponse("Malformed provider status response.")

    return status


@dataclass(frozen=True)
class StkCallback:
    checkout_request_id: str
    result_code: int
    amount: Decimal | None = None
    receipt: str | None = None


def parse_stk_callback(payload: object) -> StkCallback:
    """Parse an STK callback strictly, raising PaymentProviderError if malformed."""
    if not isinstance(payload, dict):
        raise PaymentProviderError("Malformed callback payload.")

    body = payload.get("Body")
    if not isinstance(body, dict):
        raise PaymentProviderError("Malformed callback payload.")

    body = body.get("stkCallback")
    if not isinstance(body, dict):
        raise PaymentProviderError("Malformed callback payload.")

    checkout = body.get("CheckoutRequestID")
    result_code = body.get("ResultCode")

    if (
        not isinstance(checkout, str)
        or not checkout.strip()
        or len(checkout) > 160
        or not isinstance(result_code, int)
        or isinstance(result_code, bool)
    ):
        raise PaymentProviderError("Malformed callback payload.")

    amount: Decimal | None = None
    receipt: str | None = None
    if "CallbackMetadata" in body:
        metadata = body["CallbackMetadata"]
        if not isinstance(metadata, dict):
            raise PaymentProviderError("Malformed callback payload.")

        items = metadata.get("Item")
        if not isinstance(items, list):
            raise PaymentProviderError("Malformed callback payload.")

        seen_amount = False
        seen_receipt = False

        for item in items:
            if not isinstance(item, dict):
                raise PaymentProviderError("Malformed callback payload.")

            name = item.get("Name")
            value = item.get("Value")

            if name == "Amount":
                if seen_amount or isinstance(value, bool):
                    raise PaymentProviderError("Malformed callback payload.")
                if not isinstance(value, (int, float, Decimal)):
                    raise PaymentProviderError("Malformed callback payload.")

                try:
                    parsed_amount = Decimal(str(value))
                except (InvalidOperation, ValueError, TypeError) as exc:
                    raise PaymentProviderError("Malformed callback payload.") from exc

                if not parsed_amount.is_finite() or parsed_amount <= 0:
                    raise PaymentProviderError("Malformed callback payload.")

                amount = parsed_amount
                seen_amount = True

            elif name == "MpesaReceiptNumber":
                if (
                    seen_receipt
                    or not isinstance(value, str)
                    or not value.strip()
                    or len(value) > 40
                ):
                    raise PaymentProviderError("Malformed callback payload.")

                receipt = value
                seen_receipt = True

    return StkCallback(
        checkout_request_id=checkout,
        result_code=result_code,
        amount=amount,
        receipt=receipt,
    )


class PaymentProvider(Protocol):
    name: str
    environment: str

    def initiate_stk_push(self, request: StkPushRequest) -> StkPushResult: ...

    def query_stk_status(self, checkout_request_id: str) -> StkStatus: ...


class FakePaymentProvider:
    """Offline provider used for development and tests. Never contacts Safaricom."""

    name = "fake"
    environment = "sandbox"

    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.requests: list[StkPushRequest] = []
        self.statuses: dict[str, StkStatus] = {}
        self.queried: list[str] = []

    def initiate_stk_push(self, request: StkPushRequest) -> StkPushResult:
        self.requests.append(request)
        if self.fail:
            raise PaymentProviderError("Simulated provider failure.")
        return StkPushResult(
            checkout_request_id=f"fake-checkout-{uuid4().hex}",
            merchant_request_id=f"fake-merchant-{uuid4().hex}",
        )

    def query_stk_status(self, checkout_request_id: str) -> StkStatus:
        self.queried.append(checkout_request_id)
        status = self.statuses.get(checkout_request_id)
        if status is None:
            raise PaymentProviderError("No status is available for this checkout request.")
        return status
