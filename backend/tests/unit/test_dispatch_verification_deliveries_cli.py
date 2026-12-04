from datetime import timedelta
from unittest.mock import MagicMock

import pytest

from app.cli import dispatch_verification_deliveries as cli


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


def test_main_recovers_expired_claims_before_provider_unavailable(
    monkeypatch,
    capsys,
) -> None:
    sessions = []

    def session_factory():
        session = FakeSession()
        sessions.append(session)
        return session

    recover = MagicMock(return_value=2)
    dispatch = MagicMock()

    monkeypatch.setattr(
        cli,
        "mark_expired_verification_delivery_claims_uncertain",
        recover,
    )
    monkeypatch.setattr(cli, "dispatch_one_verification_delivery", dispatch)

    exit_code = cli.main(
        ["--limit", "7", "--lease-minutes", "9"],
        session_factory=session_factory,
    )

    assert exit_code == 2
    assert len(sessions) == 1
    assert sessions[0].committed
    assert recover.call_args.kwargs == {
        "lease_duration": timedelta(minutes=9),
        "batch_size": 7,
    }
    dispatch.assert_not_called()
    assert "delivery provider or encryption key is unavailable" in capsys.readouterr().out


def test_main_dispatches_until_queue_is_empty(monkeypatch) -> None:
    provider = MagicMock()
    sessions = []

    def session_factory():
        session = FakeSession()
        sessions.append(session)
        return session

    outcomes = iter(["submitted", "cancelled", "empty"])
    dispatch = MagicMock(side_effect=lambda **kwargs: next(outcomes))

    monkeypatch.setattr(
        cli,
        "mark_expired_verification_delivery_claims_uncertain",
        lambda *args, **kwargs: 0,
    )
    monkeypatch.setattr(cli, "dispatch_one_verification_delivery", dispatch)

    exit_code = cli.main(
        ["--limit", "5"],
        provider=provider,
        session_factory=session_factory,
        encryption_key=b"fernet-test-key",
    )

    assert exit_code == 0
    assert len(sessions) == 1
    assert sessions[0].committed
    assert dispatch.call_count == 3
    assert dispatch.call_args.kwargs == {
        "session_factory": session_factory,
        "provider": provider,
        "encryption_key": b"fernet-test-key",
    }


@pytest.mark.parametrize(
    ("outcome", "expected_exit"),
    [
        ("uncertain", 1),
        ("failed", 1),
        ("cancelled", 0),
        ("submitted", 0),
    ],
)
def test_main_counts_terminal_outcomes(
    monkeypatch,
    capsys,
    outcome: str,
    expected_exit: int,
) -> None:
    outcomes = iter([outcome, "empty"])

    monkeypatch.setattr(
        cli,
        "mark_expired_verification_delivery_claims_uncertain",
        lambda *args, **kwargs: 0,
    )
    monkeypatch.setattr(
        cli,
        "dispatch_one_verification_delivery",
        lambda **kwargs: next(outcomes),
    )

    exit_code = cli.main(
        ["--limit", "5"],
        provider=MagicMock(),
        session_factory=FakeSession,
        encryption_key=b"fernet-test-key",
    )

    output = capsys.readouterr().out
    assert exit_code == expected_exit

    if outcome == "uncertain":
        assert "Uncertain outcomes: 1" in output
    elif outcome == "failed":
        assert "Definitive delivery failures: 1" in output
    elif outcome == "cancelled":
        assert "Cancelled stale deliveries: 1" in output
    else:
        assert "Provider submissions accepted: 1" in output


def test_main_reports_recovery_failure_without_dispatching(monkeypatch, capsys) -> None:
    dispatch = MagicMock()

    def fail_recovery(*args, **kwargs):
        raise RuntimeError("Sensitive database details")

    monkeypatch.setattr(
        cli,
        "mark_expired_verification_delivery_claims_uncertain",
        fail_recovery,
    )
    monkeypatch.setattr(cli, "dispatch_one_verification_delivery", dispatch)

    exit_code = cli.main(
        [],
        provider=MagicMock(),
        session_factory=FakeSession,
        encryption_key=b"fernet-test-key",
    )

    assert exit_code == 1
    dispatch.assert_not_called()
    output = capsys.readouterr().out
    assert "RuntimeError" in output
    assert "Sensitive database details" not in output


def test_main_reports_dispatch_exception_without_exposing_message(
    monkeypatch,
    capsys,
) -> None:
    dispatch = MagicMock(side_effect=[TimeoutError("Sensitive provider response"), "submitted"])

    monkeypatch.setattr(
        cli,
        "mark_expired_verification_delivery_claims_uncertain",
        lambda *args, **kwargs: 0,
    )
    monkeypatch.setattr(cli, "dispatch_one_verification_delivery", dispatch)

    exit_code = cli.main(
        ["--limit", "5"],
        provider=MagicMock(),
        session_factory=FakeSession,
        encryption_key=b"fernet-test-key",
    )

    assert exit_code == 1
    dispatch.assert_called_once()
    output = capsys.readouterr().out
    assert "TimeoutError" in output
    assert "Sensitive provider response" not in output
    assert "Processing errors: 1" in output


def test_main_fails_when_expired_claims_were_recovered(
    monkeypatch,
    capsys,
) -> None:
    dispatch = MagicMock(return_value="empty")

    monkeypatch.setattr(
        cli,
        "mark_expired_verification_delivery_claims_uncertain",
        lambda *args, **kwargs: 1,
    )
    monkeypatch.setattr(cli, "dispatch_one_verification_delivery", dispatch)

    exit_code = cli.main(
        [],
        provider=MagicMock(),
        session_factory=FakeSession,
        encryption_key=b"fernet-test-key",
    )

    assert exit_code == 1
    assert "Expired claims marked uncertain: 1" in capsys.readouterr().out
