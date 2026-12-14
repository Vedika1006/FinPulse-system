"""
Builds a natural-language summary of a user's financial situation for use as
LLM context (RAG). Reads directly from the DB — no persistence, no caching.

The context has two parts:
  * "This month" figures — the framing for questions about the current month.
  * A multi-month window (default: the last 6 months, configurable with the
    AI_CONTEXT_WINDOW_MONTHS env var) with per-month totals, category totals and
    the largest single expenses, so cross-month questions can be answered.
"""
import calendar
import os
from datetime import datetime
from typing import Optional

from sqlalchemy.orm import Session
from sqlalchemy import func

from app.models import Expense, Budget, Income, Goal, User
from app.services.analytics_service import get_isolation_forest_anomalies

DEFAULT_CONTEXT_WINDOW_MONTHS = 6
MAX_CONTEXT_WINDOW_MONTHS = 24
_MAX_CATEGORIES_PER_MONTH = 12
_MAX_CATEGORY_TOTALS = 10
_MAX_LARGEST_EXPENSES = 5


def get_context_window_months() -> int:
    """Number of trailing months (including the current one) sent to the LLM."""
    raw = os.getenv("AI_CONTEXT_WINDOW_MONTHS", "").strip()
    try:
        n = int(raw) if raw else DEFAULT_CONTEXT_WINDOW_MONTHS
    except ValueError:
        n = DEFAULT_CONTEXT_WINDOW_MONTHS
    return max(1, min(n, MAX_CONTEXT_WINDOW_MONTHS))


def _month_bounds(now: datetime):
    cur_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if cur_start.month == 12:
        next_start = cur_start.replace(year=cur_start.year + 1, month=1)
    else:
        next_start = cur_start.replace(month=cur_start.month + 1)
    if cur_start.month == 1:
        prev_start = cur_start.replace(year=cur_start.year - 1, month=12)
    else:
        prev_start = cur_start.replace(month=cur_start.month - 1)
    prev_end = cur_start
    return cur_start, next_start, prev_start, prev_end


def _shift_month(month_start: datetime, delta: int) -> datetime:
    """Return the first day of the month `delta` months away from `month_start`."""
    idx = month_start.year * 12 + (month_start.month - 1) + delta
    return month_start.replace(year=idx // 12, month=idx % 12 + 1, day=1)


def _effective_date(exp: Expense):
    # Prefer the user-entered transaction date; fall back to row insert time
    # only for legacy rows created before the `date` column existed.
    return exp.date if exp.date is not None else exp.created_at


def _format_inr(amount: float) -> str:
    n = int(round(amount))
    sign = "-" if n < 0 else ""
    n = abs(n)
    s = str(n)
    if len(s) <= 3:
        grouped = s
    else:
        last3 = s[-3:]
        rest = s[:-3]
        parts = []
        while len(rest) > 2:
            parts.insert(0, rest[-2:])
            rest = rest[:-2]
        if rest:
            parts.insert(0, rest)
        grouped = ",".join(parts) + "," + last3
    return f"{sign}₹{grouped}"


def _title(category: str) -> str:
    v = (category or "uncategorized").strip()
    parts = [p for p in v.replace("_", " ").replace("-", " ").split(" ") if p]
    return " ".join(p[:1].upper() + p[1:].lower() for p in parts) or "Uncategorized"


def _safe_to_spend_today(total_income: float, total_expenses: float, total_budget: float, now: datetime) -> float:
    # Mirrors frontend/src/components/dashboard/HeroBanner.jsx: reserve = budgets,
    # else 30% of income; split what's left over the days remaining in the month.
    days_in_month = calendar.monthrange(now.year, now.month)[1]
    days_remaining = days_in_month - now.day + 1
    reserved = total_budget if total_budget > 0 else total_income * 0.3
    available = max(total_income - reserved - total_expenses, 0.0)
    return round(available / days_remaining) if days_remaining > 0 else 0.0


def compute_window(
    db: Session,
    user_id: int,
    now: Optional[datetime] = None,
    months: Optional[int] = None,
) -> dict:
    """
    Aggregate income and expenses for every month in the trailing window that
    ends with the current month. Returns plain JSON-serialisable data, with one
    entry per month (oldest first) so the LLM can answer cross-month questions.
    """
    now = now or datetime.utcnow()
    n = months if months is not None else get_context_window_months()
    n = max(1, min(int(n), MAX_CONTEXT_WINDOW_MONTHS))

    cur_start, next_start, _, _ = _month_bounds(now)
    window_start = _shift_month(cur_start, -(n - 1))
    month_starts = [_shift_month(window_start, i) for i in range(n)]
    month_keys = [m.strftime("%Y-%m") for m in month_starts]

    effective_date = func.coalesce(Expense.date, Expense.created_at)
    expenses = (
        db.query(Expense)
        .filter(
            Expense.user_id == user_id,
            effective_date >= window_start,
            effective_date < next_start,
        )
        .all()
    )

    income_rows = (
        db.query(Income.month, func.coalesce(func.sum(Income.amount), 0))
        .filter(Income.user_id == user_id, Income.month.in_(month_keys))
        .group_by(Income.month)
        .all()
    )
    income_by_month = {m: float(v or 0) for m, v in income_rows}

    per_month: dict[str, dict] = {k: {"expense": 0.0, "by_category": {}} for k in month_keys}
    cat_totals: dict[str, float] = {}
    in_window: list[tuple[Expense, str]] = []
    for e in expenses:
        d = _effective_date(e)
        if d is None:
            continue
        key = d.strftime("%Y-%m")
        if key not in per_month:
            continue
        amt = float(e.amount or 0)
        cat = (e.category or "uncategorized").strip().lower()
        per_month[key]["expense"] += amt
        per_month[key]["by_category"][cat] = per_month[key]["by_category"].get(cat, 0.0) + amt
        cat_totals[cat] = cat_totals.get(cat, 0.0) + amt
        in_window.append((e, key))

    months_out = []
    for key, start in zip(month_keys, month_starts):
        inc = income_by_month.get(key, 0.0)
        exp = per_month[key]["expense"]
        cats = sorted(
            per_month[key]["by_category"].items(), key=lambda kv: kv[1], reverse=True
        )[:_MAX_CATEGORIES_PER_MONTH]
        months_out.append({
            "month": key,
            "label": start.strftime("%B %Y"),
            "income": round(inc, 2),
            "expense": round(exp, 2),
            "savings": round(inc - exp, 2),
            "by_category": {c: round(v, 2) for c, v in cats},
        })

    total_income = sum(income_by_month.get(k, 0.0) for k in month_keys)
    total_expense = sum(per_month[k]["expense"] for k in month_keys)
    savings_rate = ((total_income - total_expense) / total_income * 100) if total_income > 0 else 0.0

    largest = sorted(in_window, key=lambda pair: float(pair[0].amount or 0), reverse=True)[:_MAX_LARGEST_EXPENSES]
    largest_out = [
        {
            "date": _effective_date(e).strftime("%Y-%m-%d"),
            "month": key,
            "category": (e.category or "uncategorized").strip().lower(),
            "description": (e.description or "").strip() or None,
            "amount": round(float(e.amount or 0), 2),
        }
        for e, key in largest
    ]

    return {
        "window_months": n,
        "window_start_month": month_keys[0],
        "window_end_month": month_keys[-1],
        "months": months_out,
        "totals": {
            "income": round(total_income, 2),
            "expense": round(total_expense, 2),
            "savings": round(total_income - total_expense, 2),
            "savings_rate_pct": round(savings_rate, 1),
        },
        "category_totals": [
            {"category": c, "amount": round(v, 2)}
            for c, v in sorted(cat_totals.items(), key=lambda kv: kv[1], reverse=True)[:_MAX_CATEGORY_TOTALS]
        ],
        "largest_expenses": largest_out,
    }


def _window_paragraphs(window: dict, first_name: str) -> list[str]:
    n = window["window_months"]
    months = window["months"]
    totals = window["totals"]
    first_label = months[0]["label"]
    last_label = months[-1]["label"]

    paragraphs = [
        f"Across the last {n} month{'s' if n != 1 else ''} ({first_label} to {last_label}), {first_name} "
        f"earned {_format_inr(totals['income'])}, spent {_format_inr(totals['expense'])}, and saved "
        f"{_format_inr(totals['savings'])} (savings rate {totals['savings_rate_pct']:.1f}%). Use these "
        "window figures for questions about last month, the last few months, or any past period. Only use "
        "the 'This month' figures above when the question is specifically about the current month."
    ]

    month_lines = []
    for m in months:
        if m["expense"] <= 0 and m["income"] <= 0:
            month_lines.append(f"{m['label']}: no income or transactions logged")
            continue
        top = ", ".join(f"{_title(c)} ({_format_inr(v)})" for c, v in list(m["by_category"].items())[:5])
        line = (
            f"{m['label']}: earned {_format_inr(m['income'])}, spent {_format_inr(m['expense'])}, "
            f"saved {_format_inr(m['savings'])}"
        )
        if top:
            line += f"; top categories: {top}"
        month_lines.append(line)
    paragraphs.append("Month by month: " + "; ".join(month_lines) + ".")

    if window["category_totals"]:
        cat_text = ", ".join(
            f"{_title(c['category'])} ({_format_inr(c['amount'])})" for c in window["category_totals"]
        )
        paragraphs.append(f"Category totals across the whole window: {cat_text}.")

    if window["largest_expenses"]:
        big = "; ".join(
            f"{_format_inr(e['amount'])} on {e['date']} ({_title(e['category'])}"
            + (f", '{e['description']}'" if e["description"] else "")
            + ")"
            for e in window["largest_expenses"]
        )
        paragraphs.append(f"Largest single expenses in the window: {big}.")

    return paragraphs


def build_user_context(user_id: int, db: Session) -> str:
    try:
        user = db.query(User).filter(User.id == user_id).first()
        first_name = "there"
        if user and user.name and user.name.strip():
            first_name = user.name.strip().split()[0].title()

        all_expenses = db.query(Expense).filter(Expense.user_id == user_id).all()
        any_income = db.query(Income.id).filter(Income.user_id == user_id).first()
        any_goals = db.query(Goal.id).filter(Goal.user_id == user_id).first()

        if not all_expenses and not any_income and not any_goals:
            return (
                f"{first_name} has just started tracking finances on FinPulse and has no "
                "expense, income, or goal history yet. There is nothing to compare against, "
                "so encourage them to log a few transactions and set a budget to unlock "
                "personalized insights."
            )

        now = datetime.utcnow()
        cur_start, next_start, _, _ = _month_bounds(now)
        month_key = cur_start.strftime("%Y-%m")
        month_label = cur_start.strftime("%B %Y")

        this_month_expenses = [e for e in all_expenses if _effective_date(e) and cur_start <= _effective_date(e) < next_start]

        total_expense = sum(float(e.amount) for e in this_month_expenses)

        total_income = float(
            db.query(func.coalesce(func.sum(Income.amount), 0))
            .filter(Income.user_id == user_id, Income.month == month_key)
            .scalar() or 0
        )

        savings = total_income - total_expense
        savings_rate = (savings / total_income * 100) if total_income > 0 else 0.0

        cat_totals: dict[str, float] = {}
        for e in this_month_expenses:
            cat = (e.category or "uncategorized").strip().lower()
            cat_totals[cat] = cat_totals.get(cat, 0.0) + float(e.amount)
        top_categories = sorted(cat_totals.items(), key=lambda kv: kv[1], reverse=True)[:5]

        budget_rows = db.query(Budget).filter(Budget.user_id == user_id, Budget.month == month_key).all()
        total_budget = sum(float(b.limit if b.limit is not None else b.amount) for b in budget_rows)
        budget_lines = []
        for b in budget_rows:
            limit_amt = float(b.limit if b.limit is not None else b.amount)
            spent = cat_totals.get((b.category or "").strip().lower(), 0.0)
            status = "over" if spent > limit_amt else "under"
            budget_lines.append((_title(b.category), limit_amt, spent, status))

        goals = db.query(Goal).filter(Goal.user_id == user_id).all()
        active_goals = [g for g in goals if float(g.saved_amount or 0) < float(g.target_amount or 0)]

        try:
            anomaly_result = get_isolation_forest_anomalies(db, user_id)
            anomalies = anomaly_result.get("anomalies", []) or []
        except Exception:
            anomalies = []
        recent_anomalies = sorted(anomalies, key=lambda a: a.get("date", ""), reverse=True)[:5]

        safe_to_spend = _safe_to_spend_today(total_income, total_expense, total_budget, now)

        paragraphs: list[str] = []

        overview = (
            f"This month ({month_label}), {first_name} earned {_format_inr(total_income)} and has spent "
            f"{_format_inr(total_expense)} so far. That leaves {_format_inr(savings)} in savings, "
            f"a savings rate of {savings_rate:.1f}%. Based on remaining income after budgets (or 30% "
            f"reserved if no budgets are set), it's safe to spend about {_format_inr(safe_to_spend)} per "
            "day for the rest of the month."
        )
        paragraphs.append(overview)

        if top_categories:
            cat_text = ", ".join(f"{_title(c)} ({_format_inr(v)})" for c, v in top_categories)
            paragraphs.append(f"Top spending categories this month are: {cat_text}.")
        else:
            paragraphs.append("No expenses have been logged yet this month.")

        if budget_lines:
            b_text = "; ".join(
                f"{cat} — spent {_format_inr(spent)} of a {_format_inr(limit)} limit ({status} budget)"
                for cat, limit, spent, status in budget_lines
            )
            paragraphs.append(f"Budget status by category: {b_text}.")
        else:
            paragraphs.append("No budgets are set for this month.")

        if active_goals:
            g_text = "; ".join(
                f"'{g.name}' — {_format_inr(float(g.saved_amount or 0))} saved of a "
                f"{_format_inr(float(g.target_amount or 0))} target "
                f"({(float(g.saved_amount or 0) / float(g.target_amount)) * 100:.0f}% complete)"
                for g in active_goals
                if float(g.target_amount or 0) > 0
            )
            if g_text:
                paragraphs.append(f"Active savings goals: {g_text}.")
        else:
            paragraphs.append("There are no active savings goals right now.")

        if recent_anomalies:
            a_text = " ".join(
                f"On {a.get('date')}, {a.get('reason', 'an unusual expense was flagged')}"
                for a in recent_anomalies
            )
            paragraphs.append(f"Recent unusual spending flagged by anomaly detection: {a_text}")

        window = compute_window(db, user_id, now=now)
        paragraphs.extend(_window_paragraphs(window, first_name))

        return "\n\n".join(paragraphs)
    except Exception:
        return "This user has just started tracking, no financial history yet."
