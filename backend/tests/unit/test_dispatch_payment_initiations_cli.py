from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.cli import dispatch_payment_initiations as cli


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


def test_main_dispatches_payment_and_commits_claim(monkeypatch) -> None:
    provider = MagicMock()
    result = SimpleNamespace(checkout_request_id="checkout-test")
    provider.initiate_stk_push.return_value = result

    sessions = []

    def session_factory():
        session = FakeSession()
        sessions.append(session)
        return session

    claim = SimpleNamespace(payment_id="payment-test")
    claims = iter([claim, None])

    monkeypatch.setattr(cli, "get_payment_provider", lambda: provider)
    monkeypatch.setattr(cli, "SessionLocal", session_factory)
    monkeypatch.setattr(cli, "mark_expired_claims_uncertain", lambda *a, **kw: 0)
    monkeypatch.setattr(cli, "claim_next_payment", lambda *a, **kw: next(claims))
    monkeypatch.setattr(cli, "build_stk_push_request", lambda value: "request")
    monkeypatch.setattr(cli, "record_submission_success", lambda *a: True)

    exit_code = cli.main(["--limit", "5"])

    assert exit_code == 0
    provider.initiate_stk_push.assert_called_once_with("request")
    assert all(session.committed for session in sessions)


def test_main_records_ambiguous_provider_failure(monkeypatch) -> None:
    provider = MagicMock()
    provider.initiate_stk_push.side_effect = TimeoutError("Sensitive provider response")

    claim = SimpleNamespace(payment_id="payment-test")
    claims = iter([claim, None])
    record_uncertain = MagicMock(return_value=True)

    monkeypatch.setattr(cli, "get_payment_provider", lambda: provider)
    monkeypatch.setattr(cli, "SessionLocal", FakeSession)
    monkeypatch.setattr(cli, "mark_expired_claims_uncertain", lambda *a, **kw: 0)
    monkeypatch.setattr(cli, "claim_next_payment", lambda *a, **kw: next(claims))
    monkeypatch.setattr(cli, "build_stk_push_request", lambda value: "request")
    monkeypatch.setattr(cli, "record_submission_uncertain", record_uncertain)

    exit_code = cli.main(["--limit", "5"])

    assert exit_code == 1
    record_uncertain.assert_called_once()
    assert record_uncertain.call_args.args[1] is claim
    assert isinstance(record_uncertain.call_args.args[2], TimeoutError)


def test_main_stops_after_claim_error(monkeypatch) -> None:
    provider = MagicMock()
    session_factory = MagicMock(return_value=FakeSession())

    monkeypatch.setattr(cli, "get_payment_provider", lambda: provider)
    monkeypatch.setattr(cli, "SessionLocal", session_factory)
    monkeypatch.setattr(cli, "mark_expired_claims_uncertain", lambda *a, **kw: 0)

    def fail_claim(*args, **kwargs):
        raise RuntimeError("Database failure")

    monkeypatch.setattr(cli, "claim_next_payment", fail_claim)

    exit_code = cli.main(["--limit", "5"])

    assert exit_code == 1
    provider.initiate_stk_push.assert_not_called()


def test_main_recovers_expired_claims_before_provider_failure(
    monkeypatch,
    capsys,
) -> None:
    sessions = []

    def session_factory():
        session = FakeSession()
        sessions.append(session)
        return session

    def recover(db, **kwargs):
        assert db is sessions[0]
        return 2

    def unavailable_provider():
        assert sessions[0].committed
        raise cli.AppError(
            503,
            "PAYMENT_PROVIDER_UNAVAILABLE",
            "Provider unavailable",
        )

    claim = MagicMock()
    monkeypatch.setattr(cli, "SessionLocal", session_factory)
    monkeypatch.setattr(cli, "mark_expired_claims_uncertain", recover)
    monkeypatch.setattr(cli, "get_payment_provider", unavailable_provider)
    monkeypatch.setattr(cli, "claim_next_payment", claim)

    exit_code = cli.main(["--limit", "5"])

    assert exit_code == 2
    assert len(sessions) == 1
    assert sessions[0].committed
    claim.assert_not_called()
    assert "Expired claims were recovered" in capsys.readouterr().out
