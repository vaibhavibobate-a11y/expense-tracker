import re
import sqlite3
from contextlib import closing
from datetime import date
from decimal import Decimal, InvalidOperation
from math import ceil
from pathlib import Path

from flask import Flask, abort, flash, redirect, render_template, request, url_for

app = Flask(__name__)
app.secret_key = "dev-secret-key"

DATABASE = Path(__file__).with_name("expenses.db")
PER_PAGE = 8
NEAR_LIMIT = 80  # warn when this percentage of a budget is used
CATEGORIES = ["Food", "Travel", "Bills", "Shopping", "Health", "Entertainment", "Other"]
MODES = ["Cash", "UPI", "Credit Card", "Debit Card", "Net Banking"]
SORTS = {
    "date_desc": "date DESC, id DESC",
    "date_asc": "date ASC, id ASC",
    "amount_desc": "amount DESC, id DESC",
    "amount_asc": "amount ASC, id ASC",
}
FILTER_KEYS = ("q", "category", "month", "start", "end", "sort")


# ---------- Database ----------
def query(sql, params=()):
    with closing(sqlite3.connect(DATABASE)) as conn, conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(sql, params).fetchall()


def init_db():
    # Amounts are stored as whole paise to avoid rounding errors
    query("""CREATE TABLE IF NOT EXISTS expenses (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        title TEXT NOT NULL,
        amount INTEGER NOT NULL CHECK (amount > 0),
        category TEXT NOT NULL,
        date TEXT NOT NULL,
        mode TEXT NOT NULL)""")
    query("""CREATE TABLE IF NOT EXISTS income (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source TEXT NOT NULL,
        amount INTEGER NOT NULL CHECK (amount > 0),
        date TEXT NOT NULL)""")
    query("""CREATE TABLE IF NOT EXISTS budgets (
        category TEXT PRIMARY KEY,
        amount INTEGER NOT NULL CHECK (amount > 0))""")


# ---------- Validation and helpers ----------
def to_paise(text):
    """Return a positive amount in paise, or None if invalid."""
    try:
        value = Decimal(text.strip())
        if not value.is_finite() or not 0 < value <= 1_000_000_000:
            return None
        if value != value.quantize(Decimal("0.01")):
            return None
    except InvalidOperation:
        return None
    return int(value * 100)


def valid_date(text):
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return False
    try:
        date.fromisoformat(text)
        return True
    except ValueError:
        return False


@app.template_filter("money")
def money(paise):
    sign = "-" if paise < 0 else ""
    return f"{sign}₹{abs(paise) / 100:,.2f}"


def list_state():
    """Current filters, sort and page, so they survive edit and delete."""
    keys = FILTER_KEYS + ("page",)
    return {k: request.args[k] for k in keys if request.args.get(k)}


def back():
    return redirect(url_for("index", **list_state()))


def total_of(table, month=None):
    sql = f"SELECT COALESCE(SUM(amount), 0) FROM {table}"  # table names are fixed
    if month:
        return query(sql + " WHERE substr(date, 1, 7) = ?", (month,))[0][0]
    return query(sql)[0][0]


def budget_report(month):
    """Spending and budget status for each category in one month."""
    spent = dict(query("SELECT category, SUM(amount) FROM expenses "
                       "WHERE substr(date, 1, 7) = ? GROUP BY category", (month,)))
    budgets = dict(query("SELECT category, amount FROM budgets"))
    month_total = sum(spent.values())
    report = []
    for name in CATEGORIES:
        used_amount, budget = spent.get(name, 0), budgets.get(name)
        if not used_amount and not budget:
            continue
        used = used_amount * 100 / budget if budget else 0
        level = "danger" if used >= 100 else "warning" if used >= NEAR_LIMIT else "success"
        report.append({
            "name": name, "spent": used_amount, "budget": budget,
            "share": used_amount * 100 / month_total if month_total else 0,
            "used": used, "level": level,
        })
    return report


def budget_message(item, month):
    if item["spent"] > item["budget"]:
        status = "has crossed"
    elif item["spent"] == item["budget"]:
        status = "has reached"
    else:
        status = "is near"
    return (f"{item['name']} {status} its budget for {month}: "
            f"{money(item['spent'])} of {money(item['budget'])}.")


def read_expense():
    """Return the submitted form and the values to save (None if invalid)."""
    form = {k: request.form.get(k, "").strip()
            for k in ("title", "amount", "category", "date", "mode")}
    amount = to_paise(form["amount"])
    errors = []
    if not form["title"]:
        errors.append("Title is required.")
    if amount is None:
        errors.append("Amount must be positive, with at most 2 decimal places.")
    if form["category"] not in CATEGORIES:
        errors.append("Choose a category.")
    if not valid_date(form["date"]):
        errors.append("Enter a valid date.")
    if form["mode"] not in MODES:
        errors.append("Choose a payment mode.")
    for error in errors:
        flash(error, "danger")
    values = None if errors else (
        form["title"], amount, form["category"], form["date"], form["mode"])
    return form, values


def warn_budget(category, day):
    month = day[:7]
    for item in budget_report(month):
        if item["name"] == category and item["budget"] and item["used"] >= NEAR_LIMIT:
            flash(budget_message(item, month), item["level"])


# ---------- Routes ----------
@app.route("/")
def index():
    filters = {k: request.args.get(k, "").strip() for k in FILTER_KEYS}
    if filters["sort"] not in SORTS:
        filters["sort"] = "date_desc"

    conditions, params = [], []
    if filters["q"]:
        conditions.append("instr(lower(title), lower(?)) > 0")
        params.append(filters["q"])
    if filters["category"] in CATEGORIES:
        conditions.append("category = ?")
        params.append(filters["category"])

    valid_month = re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", filters["month"])
    if valid_month:
        conditions.append("substr(date, 1, 7) = ?")
        params.append(filters["month"])

    if filters["start"] and filters["end"] and filters["start"] > filters["end"]:
        flash("The start date is after the end date.", "warning")
    for key, operator in (("start", ">="), ("end", "<=")):
        if valid_date(filters[key]):
            conditions.append(f"date {operator} ?")
            params.append(filters[key])

    where = " WHERE " + " AND ".join(conditions) if conditions else ""
    count, filtered_total = query(
        "SELECT COUNT(*), COALESCE(SUM(amount), 0) FROM expenses" + where, params)[0]
    pages = max(1, ceil(count / PER_PAGE))
    page = min(max(request.args.get("page", 1, type=int), 1), pages)
    expenses = query(
        f"SELECT * FROM expenses{where} ORDER BY {SORTS[filters['sort']]} LIMIT ? OFFSET ?",
        params + [PER_PAGE, (page - 1) * PER_PAGE])

    # Dashboard follows the month filter, otherwise the current month
    month = filters["month"] if valid_month else date.today().strftime("%Y-%m")
    report = budget_report(month)
    highest = query("SELECT * FROM expenses WHERE substr(date, 1, 7) = ? "
                    "ORDER BY amount DESC LIMIT 1", (month,))
    alerts = [(item["level"], budget_message(item, month)) for item in report
              if item["budget"] and item["used"] >= NEAR_LIMIT]

    return render_template(
        "index.html", expenses=expenses, filters=filters, categories=CATEGORIES,
        count=count, filtered_total=filtered_total, page=page, pages=pages,
        month=month, report=report, alerts=alerts,
        highest=highest[0] if highest else None,
        month_expense=total_of("expenses", month),
        month_income=total_of("income", month),
        balance=total_of("income") - total_of("expenses"),
        incomes=query("SELECT * FROM income WHERE substr(date, 1, 7) = ? "
                      "ORDER BY date DESC, id DESC", (month,)),
        today=date.today().isoformat())


@app.route("/add", methods=["GET", "POST"])
def add():
    form = {"title": "", "amount": "", "category": "", "mode": "",
            "date": date.today().isoformat()}
    if request.method == "POST":
        form, values = read_expense()
        if values:
            query("INSERT INTO expenses (title, amount, category, date, mode) "
                  "VALUES (?, ?, ?, ?, ?)", values)
            flash("Expense added.", "success")
            warn_budget(form["category"], form["date"])
            return redirect(url_for("index"))
    return render_template("add.html", form=form, categories=CATEGORIES, modes=MODES)


@app.route("/edit/<int:expense_id>", methods=["GET", "POST"])
def edit(expense_id):
    rows = query("SELECT * FROM expenses WHERE id = ?", (expense_id,))
    if not rows:
        abort(404)
    form = dict(rows[0])
    form["amount"] = f"{form['amount'] / 100:.2f}"

    if request.method == "POST":
        form, values = read_expense()
        if values:
            query("UPDATE expenses SET title=?, amount=?, category=?, date=?, mode=? "
                  "WHERE id=?", values + (expense_id,))
            flash("Expense updated.", "success")
            warn_budget(form["category"], form["date"])
            return back()
    return render_template("edit.html", form=form, categories=CATEGORIES,
                           modes=MODES, state=list_state())


@app.route("/delete/<int:expense_id>", methods=["POST"])
def delete(expense_id):
    query("DELETE FROM expenses WHERE id = ?", (expense_id,))
    flash("Expense deleted.", "success")
    return back()


@app.route("/income", methods=["POST"])
def add_income():
    source = request.form.get("source", "").strip()
    amount = to_paise(request.form.get("amount", ""))
    day = request.form.get("date", "")
    if source and amount and valid_date(day):
        query("INSERT INTO income (source, amount, date) VALUES (?, ?, ?)",
              (source, amount, day))
        flash("Income added.", "success")
    else:
        flash("Enter a source, a positive amount and a valid date.", "danger")
    return back()


@app.route("/income/delete/<int:income_id>", methods=["POST"])
def delete_income(income_id):
    query("DELETE FROM income WHERE id = ?", (income_id,))
    flash("Income deleted.", "success")
    return back()


@app.route("/budget", methods=["POST"])
def set_budget():
    category = request.form.get("category", "")
    amount = to_paise(request.form.get("amount", ""))
    if category in CATEGORIES and amount:
        query("INSERT INTO budgets (category, amount) VALUES (?, ?) "
              "ON CONFLICT(category) DO UPDATE SET amount = excluded.amount",
              (category, amount))
        flash(f"Monthly budget saved for {category}.", "success")
    else:
        flash("Choose a category and enter a positive amount.", "danger")
    return back()


@app.route("/budget/delete/<category>", methods=["POST"])
def delete_budget(category):
    query("DELETE FROM budgets WHERE category = ?", (category,))
    flash("Budget removed.", "success")
    return back()


init_db()

if __name__ == "__main__":
    app.run(debug=True)