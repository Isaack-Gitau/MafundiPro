from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy.exc import SQLAlchemyError

from app.cli import set_worker_subscription_settings as cli
from app.services.worker_subscription_settings import (
    WorkerSubscriptionSettingsValidationError,
)


class FakeSession:
    def __init__(self, settings=None) -> None:
        self.settings = settings
        self.committed = False
        self.rolled_back = False

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False

    def get(self, model, identity):
        assert identity == 1
        return self.settings

    def commit(self) -> None:
        self.committed = True

    def rollback(self) -> None:
        self.rolled_back = True


def test_parse_accepts_valid_arguments() -> None:
    args = cli._parse(
        [
            "--subscription-price",
            "75.50",
            "--duration-days",
            "45",
            "--grace-period-days",
            "5",
            "--dry-run",
        ]
    )

    assert args.subscription_price == Decimal("75.50")
    assert args.duration_days == 45
    assert args.grace_period_days == 5
    assert args.dry_run is True


def test_parse_rejects_invalid_price_argument() -> None:
    with pytest.raises(SystemExit):
        cli._parse(["--subscription-price", "not-a-price"])


def test_parse_rejects_invalid_integer_arguments() -> None:
    with pytest.raises(SystemExit):
        cli._parse(["--duration-days", "not-an-integer"])

    with pytest.raises(SystemExit):
        cli._parse(["--grace-period-days", "not-an-integer"])


def test_main_displays_current_settings(monkeypatch, capsys) -> None:
    settings = SimpleNamespace(
        subscription_price=Decimal("50.00"),
        subscription_duration_days=30,
        grace_period_days=2,
        currency_code="KES",
    )
    session = FakeSession(settings)

    monkeypatch.setattr(cli, "SessionLocal", lambda: session)

    exit_code = cli.main([])

    output = capsys.readouterr().out

    assert exit_code == 0
    assert "subscription_price:          50.00" in output
    assert "subscription_duration_days:   30" in output
    assert "grace_period_days:            2" in output
    assert "currency_code:                KES" in output
    assert not session.committed


def test_main_reports_missing_settings(monkeypatch, capsys) -> None:
    session = FakeSession(settings=None)
    monkeypatch.setattr(cli, "SessionLocal", lambda: session)

    exit_code = cli.main([])

    assert exit_code == 2
    assert "have not been initialized" in capsys.readouterr().err


def test_main_updates_settings_and_commits(monkeypatch, capsys) -> None:
    session = FakeSession()
    changes = [
        SimpleNamespace(
            setting_name="subscription_price",
            old_value=Decimal("50.00"),
            new_value=Decimal("75.50"),
        ),
        SimpleNamespace(
            setting_name="subscription_duration_days",
            old_value=Decimal("30"),
            new_value=Decimal("45"),
        ),
    ]
    update = MagicMock(return_value=changes)

    monkeypatch.setattr(cli, "SessionLocal", lambda: session)
    monkeypatch.setattr(cli, "update_worker_subscription_settings", update)

    exit_code = cli.main(
        [
            "--subscription-price",
            "75.50",
            "--duration-days",
            "45",
        ]
    )

    output = capsys.readouterr().out

    assert exit_code == 0
    assert session.committed
    assert not session.rolled_back
    update.assert_called_once_with(
        session,
        source="cli",
        subscription_price=Decimal("75.50"),
        subscription_duration_days=45,
        grace_period_days=None,
    )
    assert "Changed 2 setting(s)" in output
    assert "subscription_price: 50.00 -> 75.50" in output
    assert "subscription_duration_days: 30 -> 45" in output
    assert "Existing subscription payments and granted periods retain" in output


def test_main_dry_run_rolls_back_without_committing(
    monkeypatch,
    capsys,
) -> None:
    session = FakeSession()
    changes = [
        SimpleNamespace(
            setting_name="grace_period_days",
            old_value=Decimal("2"),
            new_value=Decimal("5"),
        )
    ]

    monkeypatch.setattr(cli, "SessionLocal", lambda: session)
    monkeypatch.setattr(
        cli,
        "update_worker_subscription_settings",
        lambda *args, **kwargs: changes,
    )

    exit_code = cli.main(["--grace-period-days", "5", "--dry-run"])

    output = capsys.readouterr().out

    assert exit_code == 0
    assert session.rolled_back
    assert not session.committed
    assert "DRY RUN - nothing was written" in output
    assert "grace_period_days: 2 -> 5" in output


def test_main_reports_no_changes(monkeypatch, capsys) -> None:
    session = FakeSession()

    monkeypatch.setattr(cli, "SessionLocal", lambda: session)
    monkeypatch.setattr(
        cli,
        "update_worker_subscription_settings",
        lambda *args, **kwargs: [],
    )

    exit_code = cli.main(["--subscription-price", "50"])

    assert exit_code == 0
    assert session.committed
    assert "No changes" in capsys.readouterr().out


def test_main_rejects_invalid_settings(monkeypatch, capsys) -> None:
    session = FakeSession()

    def reject(*args, **kwargs):
        raise WorkerSubscriptionSettingsValidationError(
            "subscription_price must be between KSh 1 and KSh 100,000."
        )

    monkeypatch.setattr(cli, "SessionLocal", lambda: session)
    monkeypatch.setattr(cli, "update_worker_subscription_settings", reject)

    exit_code = cli.main(["--subscription-price", "0"])

    assert exit_code == 2
    assert session.rolled_back
    assert not session.committed
    assert "Rejected:" in capsys.readouterr().err


def test_main_handles_database_operation_failure(monkeypatch, capsys) -> None:
    session = FakeSession()

    def fail(*args, **kwargs):
        raise SQLAlchemyError("database details")

    monkeypatch.setattr(cli, "SessionLocal", lambda: session)
    monkeypatch.setattr(cli, "update_worker_subscription_settings", fail)

    exit_code = cli.main(["--subscription-price", "75"])

    assert exit_code == 2
    assert session.rolled_back
    assert not session.committed
    assert "Database operation failed" in capsys.readouterr().err


def test_main_handles_database_connection_failure(monkeypatch, capsys) -> None:
    def fail_session():
        raise SQLAlchemyError("database details")

    monkeypatch.setattr(cli, "SessionLocal", fail_session)

    exit_code = cli.main([])

    assert exit_code == 2
    assert "Could not access the database" in capsys.readouterr().err
