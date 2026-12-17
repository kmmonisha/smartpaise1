import math
import os
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import date
from pathlib import Path

from flask import Flask, abort, flash, redirect, render_template, request, session, url_for


BASE_DIR = Path(__file__).resolve().parent
DATABASE_PATH = os.environ.get("DATABASE_PATH", str(BASE_DIR / "smartpaise.db"))
HOUSEHOLD_TYPES = (
    "Student",
    "Individual",
    "Married couple",
    "Nuclear family",
    "Joint family",
)
CATEGORIES = (
    ("food", "Food"),
    ("utilities", "Utilities"),
    ("transport", "Transport"),
    ("savings", "Savings"),
    ("healthcare", "Healthcare"),
    ("personal", "Personal expenses"),
    ("emergency", "Emergency fund"),
    ("education_misc", "Education and miscellaneous"),
)
SLABS = (
    (30000, "₹0–₹30,000"),
    (60000, "₹30,001–₹60,000"),
    (90000, "₹60,001–₹90,000"),
    (120000, "₹90,001–₹1,20,000"),
    (150000, "₹1,20,001–₹1,50,000"),
    (200000, "₹1,50,001–₹2,00,000"),
    (250000, "₹2,00,001–₹2,50,000"),
)
SAVINGS_RATES = (0.08, 0.12, 0.15, 0.18, 0.20, 0.22, 0.25)
EMERGENCY_RATES = (0.10, 0.10, 0.08, 0.08, 0.07, 0.06, 0.05)

app = Flask(__name__)
if os.environ.get("RENDER") and not os.environ.get("SECRET_KEY"):
    raise RuntimeError("Set SECRET_KEY in the Render environment before deployment.")
app.secret_key = os.environ.get("SECRET_KEY", "local-development-key-change-me")


@contextmanager
def get_db():
    connection = sqlite3.connect(DATABASE_PATH)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def initialize_database():
    Path(DATABASE_PATH).parent.mkdir(parents=True, exist_ok=True)
    with get_db() as connection:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS profiles (
                visitor_id TEXT PRIMARY KEY,
                monthly_income REAL NOT NULL,
                city TEXT NOT NULL,
                household_type TEXT NOT NULL,
                family_members INTEGER NOT NULL,
                dependents INTEGER NOT NULL,
                rent REAL NOT NULL,
                emi REAL NOT NULL,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS annual_plans (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                visitor_id TEXT NOT NULL REFERENCES profiles(visitor_id) ON DELETE CASCADE,
                year INTEGER NOT NULL,
                monthly_income REAL NOT NULL,
                monthly_savings REAL NOT NULL,
                monthly_emergency REAL NOT NULL,
                monthly_expenses REAL NOT NULL,
                UNIQUE(visitor_id, year)
            );
            CREATE TABLE IF NOT EXISTS monthly_records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                plan_id INTEGER NOT NULL REFERENCES annual_plans(id) ON DELETE CASCADE,
                month INTEGER NOT NULL CHECK(month BETWEEN 1 AND 12),
                actual_income REAL,
                actual_expenses REAL,
                actual_savings REAL,
                notes TEXT NOT NULL DEFAULT '',
                UNIQUE(plan_id, month)
            );
            CREATE TABLE IF NOT EXISTS savings_goals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                plan_id INTEGER NOT NULL REFERENCES annual_plans(id) ON DELETE CASCADE,
                goal_type TEXT NOT NULL CHECK(goal_type IN ('goal', 'trip')),
                name TEXT NOT NULL,
                target_amount REAL NOT NULL,
                monthly_contribution REAL NOT NULL,
                target_date TEXT NOT NULL,
                notes TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            """
        )


initialize_database()


def visitor_id():
    if "visitor_id" not in session:
        session["visitor_id"] = str(uuid.uuid4())
    return session["visitor_id"]


def get_profile():
    with get_db() as connection:
        profile = connection.execute(
            "SELECT * FROM profiles WHERE visitor_id = ?", (visitor_id(),)
        ).fetchone()
    return dict(profile) if profile else None


def require_profile():
    profile = get_profile()
    if profile is None:
        flash("Start by entering your profile details to create a budget.", "info")
        return None
    return profile


def calculate_budget(profile):
    income = float(profile["monthly_income"])
    rent = float(profile["rent"])
    emi = float(profile["emi"])
    remaining = max(0, income - rent - emi)
    slab_index = next(
        (index for index, (limit, _) in enumerate(SLABS) if income <= limit),
        len(SLABS) - 1,
    )
    savings_rate = SAVINGS_RATES[slab_index]
    emergency_rate = EMERGENCY_RATES[slab_index]

    family_members = int(profile["family_members"])
    dependents = int(profile["dependents"])
    household_type = profile["household_type"]
    flexible_weights = {
        "food": 0.24 * (1 + min(family_members - 1, 8) * 0.08),
        "utilities": 0.10 * (1 + min(family_members - 1, 8) * 0.04),
        "transport": 0.13,
        "healthcare": 0.07 + min(dependents, 5) * 0.012,
        "personal": 0.14,
        "education_misc": 0.18 + (0.05 if household_type == "Student" else 0),
    }
    flexible_total = sum(flexible_weights.values())
    allocations = {
        "savings": remaining * savings_rate,
        "emergency": remaining * emergency_rate,
    }
    flexible_amount = remaining * (1 - savings_rate - emergency_rate)
    for key, weight in flexible_weights.items():
        allocations[key] = flexible_amount * weight / flexible_total

    # Keep rounded category amounts exactly equal to the post-deduction balance.
    rounded = {key: round(value, 2) for key, value in allocations.items()}
    difference = round(remaining - sum(rounded.values()), 2)
    rounded["education_misc"] = round(rounded["education_misc"] + difference, 2)
    categories = [
        {"key": key, "label": label, "amount": rounded[key]}
        for key, label in CATEGORIES
    ]
    return {
        "income": income,
        "rent": rent,
        "emi": emi,
        "remaining": remaining,
        "slab": SLABS[slab_index][1],
        "slab_note": (
            "The highest listed income band is applied to incomes above ₹2,50,000."
            if income > 250000
            else ""
        ),
        "categories": categories,
        "savings": rounded["savings"],
        "emergency": rounded["emergency"],
        "planned_expenses": round(
            rent + emi + remaining - rounded["savings"] - rounded["emergency"], 2
        ),
    }


def parse_nonnegative_float(field, label, errors, required=True):
    raw_value = request.form.get(field, "").strip()
    if not raw_value and not required:
        return None
    try:
        value = float(raw_value)
    except ValueError:
        errors.append("{} must be a number.".format(label))
        return None
    if not math.isfinite(value) or value < 0:
        errors.append("{} must be zero or more.".format(label))
        return None
    return value


def get_annual_plan(profile, year):
    budget = calculate_budget(profile)
    with get_db() as connection:
        connection.execute(
            """
            INSERT INTO annual_plans
                (visitor_id, year, monthly_income, monthly_savings,
                 monthly_emergency, monthly_expenses)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(visitor_id, year) DO UPDATE SET
                monthly_income = excluded.monthly_income,
                monthly_savings = excluded.monthly_savings,
                monthly_emergency = excluded.monthly_emergency,
                monthly_expenses = excluded.monthly_expenses
            """,
            (
                profile["visitor_id"],
                year,
                budget["income"],
                budget["savings"],
                budget["emergency"],
                budget["planned_expenses"],
            ),
        )
        return connection.execute(
            "SELECT * FROM annual_plans WHERE visitor_id = ? AND year = ?",
            (profile["visitor_id"], year),
        ).fetchone()


def selected_year():
    raw_year = request.values.get("year", str(date.today().year))
    try:
        year = int(raw_year)
    except ValueError:
        abort(400, description="Year must be a number.")
    if year < 2000 or year > 2100:
        abort(400, description="Choose a year between 2000 and 2100.")
    return year


@app.template_filter("money")
def money(value):
    return "₹{:,.0f}".format(float(value or 0))


@app.route("/")
def index():
    return render_template("index.html", now_year=date.today().year)


@app.route("/profile", methods=["GET", "POST"])
def profile():
    if request.method == "POST":
        errors = []
        income = parse_nonnegative_float("monthly_income", "Monthly income", errors)
        rent = parse_nonnegative_float("rent", "Monthly rent", errors)
        emi = parse_nonnegative_float("emi", "Monthly EMI", errors)
        city = request.form.get("city", "").strip()
        household_type = request.form.get("household_type", "").strip()

        try:
            family_members = int(request.form.get("family_members", ""))
            if family_members < 1:
                errors.append("Family members must be at least one.")
            elif family_members > 30:
                errors.append("Family members cannot exceed 30.")
        except ValueError:
            family_members = 0
            errors.append("Enter a valid number of family members.")
        try:
            dependents = int(request.form.get("dependents", ""))
            if dependents < 0:
                errors.append("Dependents cannot be negative.")
            elif dependents > 30:
                errors.append("Dependents cannot exceed 30.")
        except ValueError:
            dependents = -1
            errors.append("Enter a valid number of dependents.")

        if income is not None and income <= 0:
            errors.append("Monthly income must be greater than zero.")
        if not city:
            errors.append("Enter your city or location.")
        if household_type not in HOUSEHOLD_TYPES:
            errors.append("Choose a household type from the list.")
        if dependents >= 0 and family_members > 0 and dependents > family_members:
            errors.append("Dependents cannot exceed the number of family members.")
        if (
            income is not None
            and rent is not None
            and emi is not None
            and rent + emi > income
        ):
            errors.append("Rent and EMI together cannot exceed monthly income.")

        if errors:
            for error in errors:
                flash(error, "error")
            return render_template(
                "profile.html",
                profile=request.form,
                household_types=HOUSEHOLD_TYPES,
            ), 400

        with get_db() as connection:
            connection.execute(
                """
                INSERT INTO profiles
                    (visitor_id, monthly_income, city, household_type,
                     family_members, dependents, rent, emi, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(visitor_id) DO UPDATE SET
                    monthly_income = excluded.monthly_income,
                    city = excluded.city,
                    household_type = excluded.household_type,
                    family_members = excluded.family_members,
                    dependents = excluded.dependents,
                    rent = excluded.rent,
                    emi = excluded.emi,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (
                    visitor_id(),
                    income,
                    city,
                    household_type,
                    family_members,
                    dependents,
                    rent,
                    emi,
                ),
            )
        return redirect(url_for("result"))

    return render_template(
        "profile.html",
        profile=get_profile() or {},
        household_types=HOUSEHOLD_TYPES,
    )


@app.route("/result")
def result():
    user_profile = require_profile()
    if user_profile is None:
        return redirect(url_for("profile"))
    budget = calculate_budget(user_profile)
    chart_data = {
        "labels": [category["label"] for category in budget["categories"]],
        "values": [category["amount"] for category in budget["categories"]],
    }
    return render_template(
        "result.html",
        profile=user_profile,
        budget=budget,
        chart_data=chart_data,
    )


@app.route("/annual")
def annual():
    user_profile = require_profile()
    if user_profile is None:
        return redirect(url_for("profile"))
    year = selected_year()
    plan = get_annual_plan(user_profile, year)
    budget = calculate_budget(user_profile)
    annual_categories = [
        {
            "key": "rent",
            "label": "Rent",
            "monthly": float(user_profile["rent"]),
            "annual": round(float(user_profile["rent"]) * 12, 2),
        },
        {
            "key": "emi",
            "label": "EMI",
            "monthly": float(user_profile["emi"]),
            "annual": round(float(user_profile["emi"]) * 12, 2),
        },
    ]
    for category in budget["categories"]:
        if category["key"] in ("savings", "emergency"):
            continue
        annual_categories.append(
            {
                "key": category["key"],
                "label": category["label"],
                "monthly": category["amount"],
                "annual": round(category["amount"] * 12, 2),
            }
        )
    annual_income_total = round(float(plan["monthly_income"]) * 12, 2)
    annual_expenses_total = round(float(plan["monthly_expenses"]) * 12, 2)
    annual_emergency_total = round(float(plan["monthly_emergency"]) * 12, 2)
    annual_savings_total = round(
        (float(plan["monthly_savings"]) + float(plan["monthly_emergency"])) * 12, 2
    )
    for category in annual_categories:
        category["share"] = (
            round(category["annual"] / annual_expenses_total * 100, 1)
            if annual_expenses_total
            else 0
        )

    with get_db() as connection:
        records = connection.execute(
            "SELECT * FROM monthly_records WHERE plan_id = ?", (plan["id"],)
        ).fetchall()
        goals = connection.execute(
            "SELECT * FROM savings_goals WHERE plan_id = ? ORDER BY id DESC",
            (plan["id"],),
        ).fetchall()
    record_by_month = {record["month"]: record for record in records}
    months = []
    for month in range(1, 13):
        record = record_by_month.get(month)
        months.append(
            {
                "number": month,
                "name": date(year, month, 1).strftime("%B"),
                "recommended_income": plan["monthly_income"],
                "recommended_expenses": plan["monthly_expenses"],
                "recommended_savings": plan["monthly_savings"],
                "actual_income": record["actual_income"] if record else None,
                "actual_expenses": record["actual_expenses"] if record else None,
                "actual_savings": record["actual_savings"] if record else None,
                "notes": record["notes"] if record else "",
            }
        )

    actual_income_total = sum(month["actual_income"] or 0 for month in months)
    actual_expenses_total = sum(month["actual_expenses"] or 0 for month in months)
    actual_savings_total = sum(month["actual_savings"] or 0 for month in months)
    recommended_savings_total = plan["monthly_savings"] * 12
    recorded_months = sum(
        1 for month in months if month["actual_income"] is not None
    )
    today = date.today()
    goal_summaries = []
    for goal in goals:
        created = date.fromisoformat(goal["created_at"][:10])
        elapsed_months = max(
            0, (today.year - created.year) * 12 + today.month - created.month
        )
        progress_amount = min(
            goal["target_amount"], goal["monthly_contribution"] * elapsed_months
        )
        goal_summaries.append(
            {
                **dict(goal),
                "estimated_months": math.ceil(
                    goal["target_amount"] / goal["monthly_contribution"]
                ),
                "progress_amount": progress_amount,
                "progress_percent": min(
                    100, progress_amount / goal["target_amount"] * 100
                ),
            }
        )
    chart_data = {
        "labels": [month["name"][:3] for month in months],
        "recommendedIncome": [month["recommended_income"] for month in months],
        "actualIncome": [month["actual_income"] for month in months],
        "recommendedExpenses": [month["recommended_expenses"] for month in months],
        "actualExpenses": [month["actual_expenses"] for month in months],
        "recommendedSavings": [month["recommended_savings"] for month in months],
        "actualSavings": [month["actual_savings"] for month in months],
        "categoryLabels": [category["label"] for category in annual_categories],
        "categoryValues": [category["annual"] for category in annual_categories],
    }
    return render_template(
        "annual.html",
        year=year,
        plan=plan,
        months=months,
        goals=goal_summaries,
        annual_categories=annual_categories,
        chart_data=chart_data,
        annual_income_total=annual_income_total,
        annual_expenses_total=annual_expenses_total,
        annual_emergency_total=annual_emergency_total,
        annual_savings_total=annual_savings_total,
        actual_income_total=actual_income_total,
        actual_expenses_total=actual_expenses_total,
        actual_savings_total=actual_savings_total,
        recommended_savings_total=recommended_savings_total,
        savings_difference=actual_savings_total - recommended_savings_total,
        recorded_months=recorded_months,
        today=today.isoformat(),
        now_year=today.year,
        now_month=today.month,
    )


@app.route("/annual/monthly", methods=["POST"])
def save_monthly_record():
    user_profile = require_profile()
    if user_profile is None:
        return redirect(url_for("profile"))
    year = selected_year()
    plan = get_annual_plan(user_profile, year)
    errors = []
    try:
        month = int(request.form.get("month", ""))
        if month < 1 or month > 12:
            errors.append("Choose a valid month.")
    except ValueError:
        month = 0
        errors.append("Choose a valid month.")
    actual_income = parse_nonnegative_float(
        "actual_income", "Actual income", errors, required=False
    )
    actual_expenses = parse_nonnegative_float(
        "actual_expenses", "Actual expenses", errors, required=False
    )
    actual_savings = parse_nonnegative_float(
        "actual_savings", "Actual savings", errors, required=False
    )
    notes = request.form.get("notes", "").strip()[:1000]
    if (
        actual_income is None
        and actual_expenses is None
        and actual_savings is None
        and not notes
    ):
        errors.append("Enter at least one monthly figure or a note.")
    if errors:
        for error in errors:
            flash(error, "error")
        return redirect(url_for("annual", year=year) + "#monthly-tracking")

    with get_db() as connection:
        existing = connection.execute(
            "SELECT * FROM monthly_records WHERE plan_id = ? AND month = ?",
            (plan["id"], month),
        ).fetchone()
        if existing:
            actual_income = (
                actual_income if actual_income is not None else existing["actual_income"]
            )
            actual_expenses = (
                actual_expenses
                if actual_expenses is not None
                else existing["actual_expenses"]
            )
            actual_savings = (
                actual_savings
                if actual_savings is not None
                else existing["actual_savings"]
            )
            notes = notes or existing["notes"]
        connection.execute(
            """
            INSERT INTO monthly_records
                (plan_id, month, actual_income, actual_expenses, actual_savings, notes)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(plan_id, month) DO UPDATE SET
                actual_income = excluded.actual_income,
                actual_expenses = excluded.actual_expenses,
                actual_savings = excluded.actual_savings,
                notes = excluded.notes
            """,
            (plan["id"], month, actual_income, actual_expenses, actual_savings, notes),
        )
    flash("Monthly figures saved.", "success")
    return redirect(url_for("annual", year=year) + "#monthly-tracking")


@app.route("/annual/goals", methods=["POST"])
def add_goal():
    user_profile = require_profile()
    if user_profile is None:
        return redirect(url_for("profile"))
    year = selected_year()
    plan = get_annual_plan(user_profile, year)
    goal_type = request.form.get("goal_type", "goal")
    name = request.form.get("name", "").strip()
    target_date = request.form.get("target_date", "").strip()
    notes = request.form.get("notes", "").strip()[:1000]
    errors = []
    target_amount = parse_nonnegative_float(
        "target_amount", "Target amount", errors
    )
    monthly_contribution = parse_nonnegative_float(
        "monthly_contribution", "Monthly contribution", errors
    )
    if not name or len(name) > 100:
        errors.append("Enter a goal name of up to 100 characters.")
    if goal_type not in ("goal", "trip"):
        errors.append("Choose a valid goal type.")
    if target_amount is not None and target_amount <= 0:
        errors.append("Target amount must be greater than zero.")
    if monthly_contribution is not None and monthly_contribution <= 0:
        errors.append("Monthly contribution must be greater than zero.")
    try:
        parsed_target_date = date.fromisoformat(target_date)
        if parsed_target_date < date.today():
            errors.append("Target date must be today or later.")
    except ValueError:
        errors.append("Enter a valid target date.")
    if errors:
        for error in errors:
            flash(error, "error")
        return redirect(url_for("annual", year=year) + "#goals")

    with get_db() as connection:
        connection.execute(
            """
            INSERT INTO savings_goals
                (plan_id, goal_type, name, target_amount, monthly_contribution,
                 target_date, notes)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                plan["id"],
                goal_type,
                name,
                target_amount,
                monthly_contribution,
                target_date,
                notes,
            ),
        )
    flash("Your {} has been added.".format("trip" if goal_type == "trip" else "goal"), "success")
    return redirect(url_for("annual", year=year) + "#goals")


@app.route("/annual/goals/<int:goal_id>/delete", methods=["POST"])
def delete_goal(goal_id):
    user_profile = require_profile()
    if user_profile is None:
        return redirect(url_for("profile"))
    year = selected_year()
    plan = get_annual_plan(user_profile, year)
    with get_db() as connection:
        cursor = connection.execute(
            "DELETE FROM savings_goals WHERE id = ? AND plan_id = ?",
            (goal_id, plan["id"]),
        )
    if cursor.rowcount == 0:
        abort(404)
    flash("Savings item removed.", "success")
    return redirect(url_for("annual", year=year) + "#goals")


if __name__ == "__main__":
    app.run(debug=os.environ.get("FLASK_DEBUG") == "1")
