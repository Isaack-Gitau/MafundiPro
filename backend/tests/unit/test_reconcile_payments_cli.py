from uuid import uuid4

from app.cli import reconcile_payments


class FakeSession:
    def __init__(self) -> None:
        self.committed = False
        self.rolled_back = False

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False

    def commit(self) -> None:
        self.committed = True

    def rollback(self) -> None:
        self.rolled_back = True


def install_fake_sessions(monkeypatch):
    sessions = []

    def session_factory():
        session = FakeSession()
        sessions.append(session)
        return session

    monkeypatch.setattr(reconcile_payments, "SessionLocal", session_factory)
    return sessions


def test_dry_run_does_not_contact_provider_or_write_to_database(monkeypatch, capsys) -> None:
    sessions = install_fake_sessions(monkeypatch)
    payment_ids = [uuid4(), uuid4()]

    monkeypatch.setattr(
        reconcile_payments,
        "find_due_payment_ids",
        lambda db, **kwargs: payment_ids,
    )
    monkeypatch.setattr(
        reconcile_payments,
        "find_anomalies",
        lambda db, **kwargs: {},
    )

    def unexpected_call(*args, **kwargs):
        raise AssertionError("Dry run must not contact or reconcile payments.")

    monkeypatch.setattr(reconcile_payments, "get_payment_provider", unexpected_call)
    monkeypatch.setattr(reconcile_payments, "reconcile_payment", unexpected_call)

    result = reconcile_payments.main(["--dry-run"])

    assert result == 0
    assert len(sessions) == 2
    assert all(not session.committed for session in sessions)
    assert all(not session.rolled_back for session in sessions)
    assert "Would reconcile 2 pending payment(s)." in capsys.readouterr().out


def test_dry_run_still_reports_anomalies(monkeypatch, capsys) -> None:
    install_fake_sessions(monkeypatch)
    payment_id = uuid4()

    monkeypatch.setattr(
        reconcile_payments,
        "find_due_payment_ids",
        lambda db, **kwargs: [],
    )
    monkeypatch.setattr(
        reconcile_payments,
        "find_anomalies",
        lambda db, **kwargs: {
            "pending_without_reference": [payment_id],
            "succeeded_without_ledger": [],
        },
    )
    monkeypatch.setattr(
        reconcile_payments,
        "get_payment_provider",
        lambda: (_ for _ in ()).throw(AssertionError("Dry run must not initialize the provider.")),
    )

    result = reconcile_payments.main(["--dry-run"])
    output = capsys.readouterr().out

    assert result == 1
    assert "Anomalies:" in output
    assert "pending_without_reference: 1" in output
    assert str(payment_id) in output


def test_normal_run_still_reconciles_and_commits(monkeypatch, capsys) -> None:
    sessions = install_fake_sessions(monkeypatch)
    payment_id = uuid4()
    provider = object()
    reconciliation_calls = []

    monkeypatch.setattr(
        reconcile_payments,
        "find_due_payment_ids",
        lambda db, **kwargs: [payment_id],
    )
    monkeypatch.setattr(
        reconcile_payments,
        "get_payment_provider",
        lambda: provider,
    )

    def fake_reconcile(db, actual_provider, actual_payment_id):
        reconciliation_calls.append((db, actual_provider, actual_payment_id))
        return "granted"

    monkeypatch.setattr(reconcile_payments, "reconcile_payment", fake_reconcile)
    monkeypatch.setattr(
        reconcile_payments,
        "find_anomalies",
        lambda db, **kwargs: {},
    )

    result = reconcile_payments.main([])

    assert result == 0
    assert len(sessions) == 3
    assert sessions[1].committed
    assert reconciliation_calls == [(sessions[1], provider, payment_id)]
    output = capsys.readouterr().out
    assert "Reconciled 1 pending payment(s)." in output
    assert "granted: 1" in output
