from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.cli import dispatch_worker_subscription_payments as cli


class FakeSession:
    def __init__(self) -> None:
        self.committed = False

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False

    def commit(self) -> None:
        self.committed = True


def test_parse_accepts_valid_arguments() -> None:
    args = cli._parse(["--limit", "20", "--lease-minutes", "10"])

    assert args.limit == 20
    assert args.lease_minutes == 10


def test_parse_uses_defaults() -> None:
    args = cli._parse([])

    assert args.limit == 50
    assert args.lease_minutes == 5


@pytest.mark.parametrize(
    "arguments",
    [
        ["--limit", "0"],
        ["--limit", "501"],
        ["--lease-minutes", "0"],
        ["--lease-minutes", "-1"],
    ],
)
def test_parse_rejects_invalid_arguments(arguments: list[str]) -> None:
    with pytest.raises(SystemExit):
        cli._parse(arguments)


def test_main_dispatches_payment_and_commits_each_transaction(monkeypatch) -> None:
    provider = MagicMock()
    result = SimpleNamespace(checkout_request_id="checkout-test")
    provider.initiate_stk_push.return_value = result

    sessions = []

    def session_factory():
        session = FakeSession()
        sessions.append(session)
        return session

    claim = SimpleNamespace(payment_id="worker-payment-test")
    claims = iter([claim, None])

    recover = MagicMock(return_value=0)
    claim_next = MagicMock(side_effect=lambda db, selected_provider: next(claims))
    build_request = MagicMock(return_value="worker-request")
    record_success = MagicMock(return_value=True)

    monkeypatch.setattr(cli, "get_payment_provider", lambda: provider)
    monkeypatch.setattr(cli, "SessionLocal", session_factory)
    monkeypatch.setattr(
        cli,
        "mark_expired_worker_subscription_claims_uncertain",
        recover,
    )
    monkeypatch.setattr(
        cli,
        "claim_next_worker_subscription_payment",
        claim_next,
    )
    monkeypatch.setattr(
        cli,
        "build_worker_subscription_stk_push_request",
        build_request,
    )
    monkeypatch.setattr(
        cli,
        "record_worker_subscription_submission_success",
        record_success,
    )

    exit_code = cli.main(["--limit", "5", "--lease-minutes", "10"])

    assert exit_code == 0
    assert recover.call_args.kwargs == {
        "lease_duration": timedelta(minutes=10),
        "batch_size": 5,
    }
    assert claim_next.call_count == 2
    build_request.assert_called_once_with(claim)
    provider.initiate_stk_push.assert_called_once_with("worker-request")
    record_success.assert_called_once_with(sessions[2], claim, result)
    assert len(sessions) == 4
    assert all(session.committed for session in sessions)


def test_main_records_ambiguous_provider_failure(monkeypatch) -> None:
    provider = MagicMock()
    provider.initiate_stk_push.side_effect = TimeoutError("Sensitive provider response")

    sessions = []

    def session_factory():
        session = FakeSession()
        sessions.append(session)
        return session

    claim = SimpleNamespace(payment_id="worker-payment-test")
    claims = iter([claim, None])
    record_uncertain = MagicMock(return_value=True)

    monkeypatch.setattr(cli, "get_payment_provider", lambda: provider)
    monkeypatch.setattr(cli, "SessionLocal", session_factory)
    monkeypatch.setattr(
        cli,
        "mark_expired_worker_subscription_claims_uncertain",
        lambda *args, **kwargs: 0,
    )
    monkeypatch.setattr(
        cli,
        "claim_next_worker_subscription_payment",
        lambda *args, **kwargs: next(claims),
    )
    monkeypatch.setattr(
        cli,
        "build_worker_subscription_stk_push_request",
        lambda value: "worker-request",
    )
    monkeypatch.setattr(
        cli,
        "record_worker_subscription_submission_uncertain",
        record_uncertain,
    )

    exit_code = cli.main(["--limit", "5"])

    assert exit_code == 1
    record_uncertain.assert_called_once()
    assert record_uncertain.call_args.args[1] is claim
    assert isinstance(record_uncertain.call_args.args[2], TimeoutError)
    assert all(session.committed for session in sessions)


def test_main_returns_failure_when_claiming_raises(monkeypatch) -> None:
    provider = MagicMock()
    session = FakeSession()

    monkeypatch.setattr(cli, "get_payment_provider", lambda: provider)
    monkeypatch.setattr(cli, "SessionLocal", lambda: session)
    monkeypatch.setattr(
        cli,
        "mark_expired_worker_subscription_claims_uncertain",
        lambda *args, **kwargs: 0,
    )

    def fail_claim(*args, **kwargs):
        raise RuntimeError("Database failure")

    monkeypatch.setattr(
        cli,
        "claim_next_worker_subscription_payment",
        fail_claim,
    )

    exit_code = cli.main(["--limit", "5"])

    assert exit_code == 1
    assert session.committed
    provider.initiate_stk_push.assert_not_called()


def test_main_returns_failure_when_success_cannot_be_confirmed(
    monkeypatch,
) -> None:
    provider = MagicMock()
    provider.initiate_stk_push.return_value = SimpleNamespace(checkout_request_id="checkout-test")

    sessions = []

    def session_factory():
        session = FakeSession()
        sessions.append(session)
        return session

    claim = SimpleNamespace(payment_id="worker-payment-test")
    claims = iter([claim, None])
    record_uncertain = MagicMock(return_value=True)

    monkeypatch.setattr(cli, "get_payment_provider", lambda: provider)
    monkeypatch.setattr(cli, "SessionLocal", session_factory)
    monkeypatch.setattr(
        cli,
        "mark_expired_worker_subscription_claims_uncertain",
        lambda *args, **kwargs: 0,
    )
    monkeypatch.setattr(
        cli,
        "claim_next_worker_subscription_payment",
        lambda *args, **kwargs: next(claims),
    )
    monkeypatch.setattr(
        cli,
        "build_worker_subscription_stk_push_request",
        lambda value: "worker-request",
    )
    monkeypatch.setattr(
        cli,
        "record_worker_subscription_submission_success",
        lambda *args, **kwargs: False,
    )
    monkeypatch.setattr(
        cli,
        "record_worker_subscription_submission_uncertain",
        record_uncertain,
    )

    exit_code = cli.main(["--limit", "5"])

    assert exit_code == 1
    record_uncertain.assert_not_called()
    assert all(session.committed for session in sessions)


def test_main_stops_when_expired_claim_recovery_fails(monkeypatch) -> None:
    provider_factory = MagicMock()
    session = FakeSession()

    def fail_recovery(*args, **kwargs):
        raise RuntimeError("Database failure")

    monkeypatch.setattr(cli, "SessionLocal", lambda: session)
    monkeypatch.setattr(
        cli,
        "mark_expired_worker_subscription_claims_uncertain",
        fail_recovery,
    )
    monkeypatch.setattr(cli, "get_payment_provider", provider_factory)

    exit_code = cli.main(["--limit", "5"])

    assert exit_code == 1
    assert not session.committed
    provider_factory.assert_not_called()


def test_main_returns_two_when_provider_is_unavailable(
    monkeypatch,
    capsys,
) -> None:
    sessions = []

    def session_factory():
        session = FakeSession()
        sessions.append(session)
        return session

    def unavailable_provider():
        raise cli.AppError(
            503,
            "PAYMENT_PROVIDER_UNAVAILABLE",
            "Provider unavailable",
        )

    claim = MagicMock()

    monkeypatch.setattr(cli, "SessionLocal", session_factory)
    monkeypatch.setattr(
        cli,
        "mark_expired_worker_subscription_claims_uncertain",
        lambda *args, **kwargs: 2,
    )
    monkeypatch.setattr(cli, "get_payment_provider", unavailable_provider)
    monkeypatch.setattr(
        cli,
        "claim_next_worker_subscription_payment",
        claim,
    )

    exit_code = cli.main(["--limit", "5"])

    assert exit_code == 2
    assert len(sessions) == 1
    assert sessions[0].committed
    claim.assert_not_called()
    assert "Expired worker subscription claims were recovered" in (capsys.readouterr().out)
