"""
Cross-month context for the AI advisor: the window of transactions sent to the
LLM must cover every month in the window, not just the current month.
"""
from datetime import datetime

import pytest
from sqlalchemy.orm import sessionmaker

from app.models import Expense, Income, User
from app.services import rag_context_service as rcs

NOW = datetime(2026, 12, 14, 10, 0, 0)


def _add_user(db):
    user = User(email="window@example.com", hashed_password="x", name="Asha Rao")
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


@pytest.fixture()
def seeded(db_engine):
    Session = sessionmaker(bind=db_engine)
    db = Session()
    user = _add_user(db)
    rows = [
        # (date, amount, category, description)
        (datetime(2026, 10, 5), 4200.0, "Food", "Zomato order"),
        (datetime(2026, 10, 20), 15000.0, "Rent", "October rent"),
        (datetime(2026, 11, 3), 900.0, "Food", "Swiggy dinner"),
        (datetime(2026, 11, 18), 2500.0, "Shopping", "Shoes"),
        (datetime(2026, 12, 2), 1200.0, "Groceries", "BigBasket"),
        (datetime(2026, 12, 9), 300.0, "Transport", "Uber"),
        (datetime(2026, 5, 1), 99999.0, "Travel", "Outside the 6-month window"),
    ]
    for d, amt, cat, desc in rows:
        db.add(Expense(amount=amt, category=cat, description=desc, date=d, user_id=user.id))
    db.add(Income(user_id=user.id, month="2026-10", amount=50000))
    db.add(Income(user_id=user.id, month="2026-12", amount=60000))
    db.commit()
    yield db, user
    db.close()


def test_window_covers_every_month_not_just_current(seeded):
    db, user = seeded
    window = rcs.compute_window(db, user.id, now=NOW, months=6)

    assert window["window_months"] == 6
    assert [m["month"] for m in window["months"]] == [
        "2026-07", "2026-08", "2026-09", "2026-10", "2026-11", "2026-12",
    ]
    by_month = {m["month"]: m for m in window["months"]}
    assert by_month["2026-10"]["expense"] == pytest.approx(19200.0)
    assert by_month["2026-11"]["expense"] == pytest.approx(3400.0)
    assert by_month["2026-12"]["expense"] == pytest.approx(1500.0)
    assert by_month["2026-10"]["income"] == pytest.approx(50000.0)
    assert by_month["2026-07"]["expense"] == 0.0


def test_window_excludes_transactions_older_than_window(seeded):
    db, user = seeded
    window = rcs.compute_window(db, user.id, now=NOW, months=6)
    descriptions = [e["description"] for e in window["largest_expenses"]]
    assert "Outside the 6-month window" not in descriptions
    assert window["largest_expenses"][0]["description"] == "October rent"
    assert window["largest_expenses"][0]["amount"] == pytest.approx(15000.0)


def test_window_totals_and_category_totals(seeded):
    db, user = seeded
    window = rcs.compute_window(db, user.id, now=NOW, months=6)
    assert window["totals"]["expense"] == pytest.approx(19200.0 + 3400.0 + 1500.0)
    assert window["totals"]["income"] == pytest.approx(110000.0)
    cats = {c["category"]: c["amount"] for c in window["category_totals"]}
    assert cats["food"] == pytest.approx(5100.0)
    assert cats["rent"] == pytest.approx(15000.0)


def test_window_size_is_configurable(seeded, monkeypatch):
    db, user = seeded
    monkeypatch.setenv("AI_CONTEXT_WINDOW_MONTHS", "3")
    window = rcs.compute_window(db, user.id, now=NOW)
    assert window["window_months"] == 3
    assert [m["month"] for m in window["months"]] == ["2026-10", "2026-11", "2026-12"]


def test_window_default_is_six_months(monkeypatch):
    monkeypatch.delenv("AI_CONTEXT_WINDOW_MONTHS", raising=False)
    assert rcs.get_context_window_months() == 6


@pytest.mark.parametrize("raw,expected", [("0", 1), ("-4", 1), ("100", 24), ("abc", 6), ("12", 12)])
def test_window_env_is_clamped(monkeypatch, raw, expected):
    monkeypatch.setenv("AI_CONTEXT_WINDOW_MONTHS", raw)
    assert rcs.get_context_window_months() == expected


def test_user_context_has_this_month_and_cross_month_sections(seeded, monkeypatch):
    db, user = seeded
    monkeypatch.setattr(rcs, "datetime", _FixedDatetime)
    text = rcs.build_user_context(user.id, db)

    # Current-month framing is still there.
    assert "This month (December 2026)" in text
    # Cross-month content is there too.
    assert "Across the last 6 months (July 2026 to December 2026)" in text
    assert "October 2026: earned ₹50,000, spent ₹19,200" in text
    assert "November 2026: earned ₹0, spent ₹3,400" in text
    assert "Largest single expenses in the window: ₹15,000 on 2026-10-20" in text


class _FixedDatetime(datetime):
    @classmethod
    def utcnow(cls):
        return NOW
