from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.cli import dispatch_payment_callback_ingress as cli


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


def test_main_routes_callback_after_committing_claim(monkeypatch) -> None:
    sessions: list[FakeSession] = []

    def session_factory() -> FakeSession:
        session = FakeSession()
        sessions.append(session)
        return session

    claim = (SimpleNamespace(hex="ingress-id"), datetime.now(UTC))
    claims = iter([claim, None])

    def route_callback(db, ingress_id, claimed_at):
        assert sessions[1].committed
        assert db is sessions[2]
        assert ingress_id is claim[0]
        assert claimed_at is claim[1]
        return "routed"

    monkeypatch.setattr(cli, "SessionLocal", session_factory)
    monkeypatch.setattr(
        cli,
        "recover_expired_payment_callback_claims",
        lambda *args, **kwargs: 2,
    )
    monkeypatch.setattr(
        cli,
        "claim_next_payment_callback",
        lambda *args, **kwargs: next(claims),
    )
    monkeypatch.setattr(cli, "route_claimed_payment_callback", route_callback)

    exit_code = cli.main(["--limit", "5"])

    assert exit_code == 0
    assert len(sessions) == 4
    assert all(session.committed for session in sessions)


@pytest.mark.parametrize(
    ("outcome", "expected_exit", "expected_label"),
    [
        ("routed", 0, "Routed callbacks: 1"),
        ("unmatched", 0, "Unmatched callbacks queued for retry: 1"),
        ("stale_claim", 0, "Stale claims: 1"),
        ("failed", 1, "Failed callbacks requiring review: 1"),
    ],
)
def test_main_counts_routing_outcomes(
    monkeypatch,
    capsys,
    outcome: str,
    expected_exit: int,
    expected_label: str,
) -> None:
    claim = (SimpleNamespace(hex="ingress-id"), datetime.now(UTC))
    claims = iter([claim, None])

    monkeypatch.setattr(cli, "SessionLocal", FakeSession)
    monkeypatch.setattr(
        cli,
        "recover_expired_payment_callback_claims",
        lambda *args, **kwargs: 0,
    )
    monkeypatch.setattr(
        cli,
        "claim_next_payment_callback",
        lambda *args, **kwargs: next(claims),
    )
    monkeypatch.setattr(
        cli,
        "route_claimed_payment_callback",
        lambda *args, **kwargs: outcome,
    )

    exit_code = cli.main(["--limit", "5"])
    output = capsys.readouterr().out

    assert exit_code == expected_exit
    assert expected_label in output


def test_main_recovers_expired_claims_with_configured_lease(
    monkeypatch,
    capsys,
) -> None:
    recovery = []

    def recover(db, **kwargs):
        recovery.append((db, kwargs))
        return 3

    monkeypatch.setattr(cli, "SessionLocal", FakeSession)
    monkeypatch.setattr(cli, "recover_expired_payment_callback_claims", recover)
    monkeypatch.setattr(cli, "claim_next_payment_callback", lambda *args, **kwargs: None)

    exit_code = cli.main(["--limit", "10", "--lease-minutes", "8"])

    assert exit_code == 0
    assert len(recovery) == 1
    assert recovery[0][1]["batch_size"] == 10
    assert recovery[0][1]["lease_duration"].total_seconds() == 480
    assert "Expired claims recovered: 3" in capsys.readouterr().out


def test_main_stops_after_claim_error(monkeypatch, capsys) -> None:
    def fail_claim(*args, **kwargs):
        raise RuntimeError("Database failure")

    def route(*args, **kwargs):
        pytest.fail("Routing must not run.")

    monkeypatch.setattr(cli, "SessionLocal", FakeSession)
    monkeypatch.setattr(
        cli,
        "recover_expired_payment_callback_claims",
        lambda *args, **kwargs: 0,
    )
    monkeypatch.setattr(cli, "claim_next_payment_callback", fail_claim)
    monkeypatch.setattr(cli, "route_claimed_payment_callback", route)

    exit_code = cli.main(["--limit", "5"])

    assert exit_code == 1
    assert "RuntimeError" in capsys.readouterr().out


def test_main_leaves_failed_routing_claim_for_lease_recovery(
    monkeypatch,
    capsys,
) -> None:
    sessions: list[FakeSession] = []

    def session_factory() -> FakeSession:
        session = FakeSession()
        sessions.append(session)
        return session

    claim = (SimpleNamespace(hex="ingress-id"), datetime.now(UTC))
    claims = iter([claim, None])

    def fail_routing(*args, **kwargs):
        raise RuntimeError("Database failure")

    monkeypatch.setattr(cli, "SessionLocal", session_factory)
    monkeypatch.setattr(
        cli,
        "recover_expired_payment_callback_claims",
        lambda *args, **kwargs: 0,
    )
    monkeypatch.setattr(
        cli,
        "claim_next_payment_callback",
        lambda *args, **kwargs: next(claims),
    )
    monkeypatch.setattr(cli, "route_claimed_payment_callback", fail_routing)

    exit_code = cli.main(["--limit", "5"])

    assert exit_code == 1
    assert sessions[1].committed
    assert not sessions[2].committed
    assert sessions[2].rolled_back
    assert "RuntimeError" in capsys.readouterr().out


def test_main_counts_unexpected_outcome_as_error(monkeypatch, capsys) -> None:
    claim = (SimpleNamespace(hex="ingress-id"), datetime.now(UTC))
    claims = iter([claim, None])

    monkeypatch.setattr(cli, "SessionLocal", FakeSession)
    monkeypatch.setattr(
        cli,
        "recover_expired_payment_callback_claims",
        lambda *args, **kwargs: 0,
    )
    monkeypatch.setattr(
        cli,
        "claim_next_payment_callback",
        lambda *args, **kwargs: next(claims),
    )
    monkeypatch.setattr(
        cli,
        "route_claimed_payment_callback",
        lambda *args, **kwargs: "unexpected",
    )

    exit_code = cli.main(["--limit", "5"])
    output = capsys.readouterr().out

    assert exit_code == 1
    assert "Unexpected routing outcome" in output
    assert "Dispatch errors: 1" in output
