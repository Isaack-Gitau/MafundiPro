from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.models.payment_receipt import PaymentReceipt


def reserve_payment_receipt(
    db: Session,
    *,
    workflow: str,
    payment_id: UUID,
    provider: str,
    provider_environment: str,
    receipt_number: str,
) -> bool:
    """Reserve a provider receipt for one payment across all workflows.

    Returns True for a new reservation or an identical existing reservation.
    Returns False if the receipt belongs to another payment or this payment
    already owns a different receipt.

    Call inside the same transaction/savepoint as the payment grant.
    """
    if workflow not in {"employer", "worker"}:
        raise ValueError("Unsupported payment workflow.")

    if provider_environment not in {"sandbox", "production"}:
        raise ValueError("Unsupported provider environment.")

    if not receipt_number or len(receipt_number) > 40:
        raise ValueError("Invalid provider receipt number.")

    existing_payment_receipt = db.scalar(
        select(PaymentReceipt).where(
            PaymentReceipt.workflow == workflow,
            PaymentReceipt.payment_id == payment_id,
        )
    )

    if existing_payment_receipt is not None:
        return (
            existing_payment_receipt.provider == provider
            and existing_payment_receipt.provider_environment == provider_environment
            and existing_payment_receipt.receipt_number == receipt_number
        )

    statement = (
        insert(PaymentReceipt)
        .values(
            workflow=workflow,
            payment_id=payment_id,
            provider=provider,
            provider_environment=provider_environment,
            receipt_number=receipt_number,
        )
        .on_conflict_do_nothing()
        .returning(PaymentReceipt.id)
    )

    inserted_id = db.scalar(statement)
    if inserted_id is not None:
        return True

    receipt_owner = db.scalar(
        select(PaymentReceipt).where(
            PaymentReceipt.provider == provider,
            PaymentReceipt.provider_environment == provider_environment,
            PaymentReceipt.receipt_number == receipt_number,
        )
    )

    if receipt_owner is not None:
        return receipt_owner.workflow == workflow and receipt_owner.payment_id == payment_id

    payment_owner = db.scalar(
        select(PaymentReceipt).where(
            PaymentReceipt.workflow == workflow,
            PaymentReceipt.payment_id == payment_id,
        )
    )

    return (
        payment_owner is not None
        and payment_owner.provider == provider
        and payment_owner.provider_environment == provider_environment
        and payment_owner.receipt_number == receipt_number
    )
