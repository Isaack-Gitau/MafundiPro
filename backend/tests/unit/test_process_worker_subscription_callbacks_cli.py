from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.cli import process_worker_subscription_callbacks as cli


class FakeSession:
    def __init__(self) -> None:
        self.committed = False
        self.rolled_back = False

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        if exc_type is not None:
            self.rollback()
        return False

    def commit(self) -> None:
        self.committed = True

    def rollback(self) -> None:
        self.rolled_back = True


def test_parse_accepts_valid_arguments() -> None:
    args = cli._parse(["--limit", "50", "--lease-minutes", "10"])

    assert args.limit == 50
    assert args.lease_minutes == 10


def test_parse_uses_defaults() -> None:
    args = cli._parse([])

    assert args.limit == 100
    assert args.lease_minutes == 5


@pytest.mark.parametrize(
    "arguments",
    [
        ["--limit", "0"],
        ["--limit", "1001"],
        ["--lease-minutes", "0"],
        ["--lease-minutes", "-1"],
    ],
)
def test_parse_rejects_invalid_arguments(arguments: list[str]) -> None:
    with pytest.raises(SystemExit):
        cli._parse(arguments)


def test_main_processes_callback_after_committing_claim(monkeypatch) -> None:
    provider = MagicMock()
    sessions: list[FakeSession] = []

    def session_factory() -> FakeSession:
        session = FakeSession()
        sessions.append(session)
        return session

    claim = (SimpleNamespace(hex="inbox-id"), datetime.now(UTC))
    claims = iter([claim, None])

    def process_callback(db, actual_provider, inbox_id, claimed_at):
        assert sessions[1].committed
        assert db is sessions[2]
        assert actual_provider is provider
        assert inbox_id is claim[0]
        assert claimed_at is claim[1]
        return "granted"

    monkeypatch.setattr(cli, "get_payment_provider", lambda: provider)
    monkeypatch.setattr(cli, "SessionLocal", session_factory)
    monkeypatch.setattr(
        cli,
        "recover_expired_worker_subscription_callback_claims",
        lambda *a, **kw: 2,
    )
    monkeypatch.setattr(
        cli,
        "claim_next_worker_subscription_callback",
        lambda *a, **kw: next(claims),
    )
    monkeypatch.setattr(
        cli,
        "process_claimed_worker_subscription_callback",
        process_callback,
    )

    exit_code = cli.main(["--limit", "5"])

    assert exit_code == 0
    assert len(sessions) == 4
    assert all(session.committed for session in sessions)


@pytest.mark.parametrize(
    "outcome",
    [
        "unknown_payment",
        "verification_unavailable",
    ],
)
def test_main_counts_retryable_outcomes_without_failing(
    monkeypatch,
    capsys,
    outcome: str,
) -> None:
    provider = MagicMock()
    claim = (SimpleNamespace(hex="inbox-id"), datetime.now(UTC))
    claims = iter([claim, None])

    monkeypatch.setattr(cli, "get_payment_provider", lambda: provider)
    monkeypatch.setattr(cli, "SessionLocal", FakeSession)
    monkeypatch.setattr(
        cli,
        "recover_expired_worker_subscription_callback_claims",
        lambda *a, **kw: 0,
    )
    monkeypatch.setattr(
        cli,
        "claim_next_worker_subscription_callback",
        lambda *a, **kw: next(claims),
    )
    monkeypatch.setattr(
        cli,
        "process_claimed_worker_subscription_callback",
        lambda *a, **kw: outcome,
    )

    exit_code = cli.main(["--limit", "5"])

    assert exit_code == 0
    assert "Retryable callbacks: 1" in capsys.readouterr().out


@pytest.mark.parametrize(
    "outcome",
    [
        "granted",
        "duplicate",
        "payment_failed",
        "duplicate_receipt",
        "verification_failed",
        "rejected_invalid_success",
    ],
)
def test_main_counts_terminal_outcomes_as_processed(
    monkeypatch,
    capsys,
    outcome: str,
) -> None:
    provider = MagicMock()
    claim = (SimpleNamespace(hex="inbox-id"), datetime.now(UTC))
    claims = iter([claim, None])

    monkeypatch.setattr(cli, "get_payment_provider", lambda: provider)
    monkeypatch.setattr(cli, "SessionLocal", FakeSession)
    monkeypatch.setattr(
        cli,
        "recover_expired_worker_subscription_callback_claims",
        lambda *a, **kw: 0,
    )
    monkeypatch.setattr(
        cli,
        "claim_next_worker_subscription_callback",
        lambda *a, **kw: next(claims),
    )
    monkeypatch.setattr(
        cli,
        "process_claimed_worker_subscription_callback",
        lambda *a, **kw: outcome,
    )

    exit_code = cli.main(["--limit", "5"])

    assert exit_code == 0
    assert "Processed callbacks: 1" in capsys.readouterr().out


def test_main_counts_invalid_stored_callback_as_failure(
    monkeypatch,
    capsys,
) -> None:
    provider = MagicMock()
    claim = (SimpleNamespace(hex="inbox-id"), datetime.now(UTC))
    claims = iter([claim, None])

    monkeypatch.setattr(cli, "get_payment_provider", lambda: provider)
    monkeypatch.setattr(cli, "SessionLocal", FakeSession)
    monkeypatch.setattr(
        cli,
        "recover_expired_worker_subscription_callback_claims",
        lambda *a, **kw: 0,
    )
    monkeypatch.setattr(
        cli,
        "claim_next_worker_subscription_callback",
        lambda *a, **kw: next(claims),
    )
    monkeypatch.setattr(
        cli,
        "process_claimed_worker_subscription_callback",
        lambda *a, **kw: "invalid_stored_callback",
    )

    exit_code = cli.main(["--limit", "5"])
    output = capsys.readouterr().out

    assert exit_code == 1
    assert "Invalid stored callbacks: 1" in output


def test_main_reports_needs_review_as_operational_failure(
    monkeypatch,
    capsys,
) -> None:
    provider = MagicMock()
    claim = (SimpleNamespace(hex="inbox-id"), datetime.now(UTC))
    claims = iter([claim, None])

    monkeypatch.setattr(cli, "get_payment_provider", lambda: provider)
    monkeypatch.setattr(cli, "SessionLocal", FakeSession)
    monkeypatch.setattr(
        cli,
        "recover_expired_worker_subscription_callback_claims",
        lambda *a, **kw: 0,
    )
    monkeypatch.setattr(
        cli,
        "claim_next_worker_subscription_callback",
        lambda *a, **kw: next(claims),
    )
    monkeypatch.setattr(
        cli,
        "process_claimed_worker_subscription_callback",
        lambda *a, **kw: "needs_review",
    )

    exit_code = cli.main(["--limit", "5"])
    output = capsys.readouterr().out

    assert exit_code == 1
    assert "Processed callbacks: 0" in output
    assert "Payments requiring review: 1" in output


def test_main_reports_unexpected_outcomes_as_errors(
    monkeypatch,
    capsys,
) -> None:
    provider = MagicMock()
    claim = (SimpleNamespace(hex="inbox-id"), datetime.now(UTC))
    claims = iter([claim, None])

    monkeypatch.setattr(cli, "get_payment_provider", lambda: provider)
    monkeypatch.setattr(cli, "SessionLocal", FakeSession)
    monkeypatch.setattr(
        cli,
        "recover_expired_worker_subscription_callback_claims",
        lambda *a, **kw: 0,
    )
    monkeypatch.setattr(
        cli,
        "claim_next_worker_subscription_callback",
        lambda *a, **kw: next(claims),
    )
    monkeypatch.setattr(
        cli,
        "process_claimed_worker_subscription_callback",
        lambda *a, **kw: "unexpected_outcome",
    )

    exit_code = cli.main(["--limit", "5"])
    output = capsys.readouterr().out

    assert exit_code == 1
    assert "Processing errors: 1" in output
    assert "unexpected_outcome" in output


def test_main_recovers_expired_claims(monkeypatch, capsys) -> None:
    provider = MagicMock()
    recovery = MagicMock(return_value=3)

    monkeypatch.setattr(cli, "get_payment_provider", lambda: provider)
    monkeypatch.setattr(cli, "SessionLocal", FakeSession)
    monkeypatch.setattr(
        cli,
        "recover_expired_worker_subscription_callback_claims",
        recovery,
    )
    monkeypatch.setattr(
        cli,
        "claim_next_worker_subscription_callback",
        lambda *a, **kw: None,
    )

    exit_code = cli.main(["--limit", "10", "--lease-minutes", "8"])

    assert exit_code == 0
    recovery.assert_called_once()
    assert recovery.call_args.kwargs["batch_size"] == 10
    assert recovery.call_args.kwargs["lease_duration"] == timedelta(minutes=8)
    assert "Expired claims recovered: 3" in capsys.readouterr().out


def test_main_stops_after_claim_error(monkeypatch, capsys) -> None:
    provider = MagicMock()

    monkeypatch.setattr(cli, "get_payment_provider", lambda: provider)
    monkeypatch.setattr(cli, "SessionLocal", FakeSession)
    monkeypatch.setattr(
        cli,
        "recover_expired_worker_subscription_callback_claims",
        lambda *a, **kw: 0,
    )

    def fail_claim(*args, **kwargs):
        raise RuntimeError("Database failure")

    process = MagicMock()
    monkeypatch.setattr(
        cli,
        "claim_next_worker_subscription_callback",
        fail_claim,
    )
    monkeypatch.setattr(
        cli,
        "process_claimed_worker_subscription_callback",
        process,
    )

    exit_code = cli.main(["--limit", "5"])

    assert exit_code == 1
    process.assert_not_called()
    assert "RuntimeError" in capsys.readouterr().out


def test_main_leaves_failed_processing_claim_for_lease_recovery(
    monkeypatch,
    capsys,
) -> None:
    provider = MagicMock()
    sessions: list[FakeSession] = []

    def session_factory() -> FakeSession:
        session = FakeSession()
        sessions.append(session)
        return session

    claim = (SimpleNamespace(hex="inbox-id"), datetime.now(UTC))
    claims = iter([claim, None])

    def fail_processing(*args, **kwargs):
        raise RuntimeError("Database failure")

    monkeypatch.setattr(cli, "get_payment_provider", lambda: provider)
    monkeypatch.setattr(cli, "SessionLocal", session_factory)
    monkeypatch.setattr(
        cli,
        "recover_expired_worker_subscription_callback_claims",
        lambda *a, **kw: 0,
    )
    monkeypatch.setattr(
        cli,
        "claim_next_worker_subscription_callback",
        lambda *a, **kw: next(claims),
    )
    monkeypatch.setattr(
        cli,
        "process_claimed_worker_subscription_callback",
        fail_processing,
    )

    exit_code = cli.main(["--limit", "5"])

    assert exit_code == 1
    assert sessions[1].committed
    assert not sessions[2].committed
    assert sessions[2].rolled_back
    assert "RuntimeError" in capsys.readouterr().out


def test_main_stops_when_expired_claim_recovery_fails(monkeypatch) -> None:
    provider_factory = MagicMock()
    session = FakeSession()

    def fail_recovery(*args, **kwargs):
        raise RuntimeError("Database failure")

    monkeypatch.setattr(cli, "SessionLocal", lambda: session)
    monkeypatch.setattr(
        cli,
        "recover_expired_worker_subscription_callback_claims",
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
    sessions: list[FakeSession] = []

    def session_factory() -> FakeSession:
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
        "recover_expired_worker_subscription_callback_claims",
        lambda *a, **kw: 2,
    )
    monkeypatch.setattr(cli, "get_payment_provider", unavailable_provider)
    monkeypatch.setattr(
        cli,
        "claim_next_worker_subscription_callback",
        claim,
    )

    exit_code = cli.main(["--limit", "5"])

    assert exit_code == 2
    assert len(sessions) == 1
    assert sessions[0].committed
    claim.assert_not_called()
    assert "Expired worker callback claims were recovered" in capsys.readouterr().out
