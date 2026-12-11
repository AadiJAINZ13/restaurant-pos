"""Manager-only employee, attendance and monthly salary records."""
import employee_advances
import hashlib
import calendar
import json
import re
from datetime import date, datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))
STATUSES = {"present": 2, "half_day": 1, "paid_leave": 2, "weekly_off": 2, "absent": 0}


def today():
    return datetime.now(IST).date()


def init_staff(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS employees (
          id INTEGER PRIMARY KEY, name TEXT NOT NULL, job TEXT NOT NULL,
          salary_paise INTEGER NOT NULL CHECK(salary_paise>0),
          joined TEXT NOT NULL, ended TEXT
        );
        CREATE TABLE IF NOT EXISTS attendance (
          employee_id INTEGER NOT NULL REFERENCES employees(id), day TEXT NOT NULL,
          status TEXT NOT NULL, note TEXT NOT NULL DEFAULT '',
          updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          PRIMARY KEY(employee_id,day)
        );
        CREATE TABLE IF NOT EXISTS salaries (
          employee_id INTEGER NOT NULL REFERENCES employees(id), month TEXT NOT NULL,
          base_paise INTEGER NOT NULL, bonus_paise INTEGER NOT NULL DEFAULT 0,
          deduction_paise INTEGER NOT NULL DEFAULT 0, note TEXT NOT NULL DEFAULT '',
          paid_at TEXT, payment TEXT, snapshot TEXT,
          PRIMARY KEY(employee_id,month)
        );
    """)

    employee_advances.init(db)


def fail(message, error, status=400):
    raise error(message, status)


def parse_day(value, error):
    try:
        if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            raise ValueError()
        result = date.fromisoformat(value)
        if result.year < 2000 or result.year > 2100:
            raise ValueError()
        return result
    except (ValueError, TypeError):
        fail("Choose a valid date between years 2000 and 2100", error)


def parse_month(value, error):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}", value):
        fail("Choose a valid salary month", error)
    return parse_day(value + "-01", error)


def amount(value, error, positive=False):
    if isinstance(value, bool) or not isinstance(value, int) or not (1 if positive else 0) <= value <= 100000000:
        fail("Enter a valid amount up to Rs 10,00,000", error)
    return value


def employee(db, eid, error):
    if isinstance(eid, bool) or not isinstance(eid, int):
        fail("Invalid employee", error)
    row = db.execute("SELECT * FROM employees WHERE id=?", (eid,)).fetchone()
    if not row:
        fail("Employee not found", error, 404)
    return dict(row)


def payroll(db, emp, month):
    first = date.fromisoformat(month + "-01")
    days = calendar.monthrange(first.year, first.month)[1]
    last = first.replace(day=days)
    start = max(first, date.fromisoformat(emp["joined"]))
    end = min(last, date.fromisoformat(emp["ended"])) if emp["ended"] else last
    eligible = max(0, (end - start).days + 1)
    saved = db.execute("SELECT * FROM salaries WHERE employee_id=? AND month=?", (emp["id"], month)).fetchone()
    if saved and saved["paid_at"]:
        return json.loads(saved["snapshot"])
    marks = [dict(row) for row in db.execute(
        "SELECT day,status,revision FROM attendance WHERE employee_id=? AND day BETWEEN ? AND ? ORDER BY day",
        (emp["id"], start.isoformat(), end.isoformat()))] if eligible else []
    counts = {key: 0 for key in STATUSES}
    for mark in marks:
        counts[mark["status"]] += 1
    units = sum(STATUSES[mark["status"]] for mark in marks)
    base = saved["base_paise"] if saved else emp["salary_paise"]
    bonus = saved["bonus_paise"] if saved else 0
    deduction = saved["deduction_paise"] if saved else 0
    advances=employee_advances.rows(db,emp['id'],month)
    advance=sum(r['amount_paise'] for r in advances if not r['voided_at'])
    # Integer round-half-up, with a fixed calendar-day divisor.
    earned = (base * units + days) // (days * 2)
    result = {"employee_id": emp["id"], "name": emp["name"], "job": emp["job"], "month": month,
            "month_days": days, "eligible_days": eligible, "marked_days": len(marks),
            "unmarked_days": eligible - len(marks), "paid_day_units": units,
            "counts": counts, "base_paise": base, "earned_paise": earned,
            "bonus_paise": bonus, "deduction_paise": deduction,
            "advances": advances, "advance_paise":advance, "advance_excess_paise":max(0,deduction+advance-earned-bonus),
            "net_paise": max(0, earned + bonus - deduction - advance),
            "note": saved["note"] if saved else "", "paid_at": None, "payment": None,
            "can_pay": bool(eligible and len(marks) == eligible and last < today() and deduction+advance<=earned+bonus)}
    result['review_token']=hashlib.sha256(json.dumps({'payroll':result,'employee_revision':emp['revision'],
        'salary_revision':saved['revision'] if saved else 0,'attendance':marks},sort_keys=True).encode()).hexdigest()
    return result


def staff_state(db, params, error):
    current = today()
    day = parse_day(params.get("day", [current.isoformat()])[0], error).isoformat()
    month = parse_month(params.get("month", [current.strftime("%Y-%m")])[0], error).strftime("%Y-%m")
    employees = [dict(row) for row in db.execute("SELECT * FROM employees ORDER BY name,id")]
    attendance = [dict(row) for row in db.execute("SELECT * FROM attendance WHERE day=?", (day,))]
    month_attendance = [dict(row) for row in db.execute(
        "SELECT employee_id,day,status FROM attendance WHERE substr(day,1,7)=? ORDER BY day", (month,))]
    pays = [payroll(db, emp, month) for emp in employees
            if emp["joined"][:7] <= month and (not emp["ended"] or emp["ended"][:7] >= month)]
    return {"employees": employees, "attendance": attendance, "month_attendance": month_attendance,
            "payroll": pays, "locked_attendance": [row[0] for row in db.execute(
                "SELECT employee_id FROM salaries WHERE month=? AND paid_at IS NOT NULL", (day[:7],))],
            "day": day, "month": month, "today": current.isoformat()}


def staff_mutate(db, path, data, error):
    if path == "/api/employees":
        name = data.get("name")
        job = data.get("job")
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 80:
            fail("Enter an employee name (up to 80 characters)", error)
        if not isinstance(job, str) or not job.strip() or len(job.strip()) > 40:
            fail("Enter a job title (up to 40 characters)", error)
        salary = amount(data.get("salary_paise"), error, True)
        joined = parse_day(data.get("joined"), error).isoformat()
        if joined > today().isoformat():
            fail("Joining date cannot be in the future", error)
        eid = data.get("id")
        if eid is None:
            eid = db.execute("INSERT INTO employees(name,job,salary_paise,joined) VALUES(?,?,?,?)",
                             (name.strip(), job.strip(), salary, joined)).lastrowid
        else:
            emp = employee(db, eid, error)
            if type(data.get('expected_revision')) is not int or data['expected_revision'] != emp['revision']:
                fail('Employee changed. Close the form, refresh and review again.',error,409)
            if joined != emp["joined"]:
                fail("Joining date is fixed after employee creation", error)
            db.execute("UPDATE employees SET name=?,job=?,salary_paise=?,revision=revision+1 WHERE id=?",
                       (name.strip(), job.strip(), salary, eid))
        return {"ok": True, "id": eid}
    emp = employee(db, data.get("employee_id"), error)
    if path == "/api/attendance":
        day = parse_day(data.get("day"), error).isoformat()
        status = data.get("status")
        if not isinstance(status, str) or status not in STATUSES:
            fail("Choose a valid attendance status", error)
        if day > today().isoformat() or day < emp["joined"] or (emp["ended"] and day > emp["ended"]):
            fail("Date must be within employment dates and cannot be in the future", error)
        if db.execute("SELECT 1 FROM salaries WHERE employee_id=? AND month=? AND paid_at IS NOT NULL",
                      (emp["id"], day[:7])).fetchone():
            fail("This salary month is paid and locked", error, 409)
        note = data.get("note", "")
        if not isinstance(note, str) or len(note) > 160:
            fail("Note must be under 160 characters", error)
        old=db.execute('SELECT revision FROM attendance WHERE employee_id=? AND day=?',(emp['id'],day)).fetchone()
        if type(data.get('expected_revision')) is not int or data['expected_revision'] != (old['revision'] if old else 0):
            fail('Attendance changed. Refresh and review this employee/date again.',error,409)
        db.execute("INSERT INTO attendance(employee_id,day,status,note) VALUES(?,?,?,?) "
                   "ON CONFLICT(employee_id,day) DO UPDATE SET status=excluded.status,note=excluded.note,updated_at=CURRENT_TIMESTAMP,revision=attendance.revision+1",
                   (emp["id"], day, status, note.strip()))
        return {"ok": True}
    if path not in ("/api/salary", "/api/salary-paid", "/api/salary-advance", "/api/salary-advance-void"):
        fail("Not found", error, 404)
    month = parse_month(data.get("month"), error).strftime("%Y-%m")
    if emp["joined"][:7] > month or (emp["ended"] and emp["ended"][:7] < month):
        fail("Employee was not employed in this month", error)
    row = payroll(db, emp, month)
    if row["paid_at"]:
        fail("This salary month is already paid and locked", error, 409)
    if not isinstance(data.get('review_token'),str) or data['review_token'] != row.get('review_token'):
        fail('Salary or attendance changed. Close the form, refresh and review the calculation again.',error,409)
    if path in ('/api/salary-advance','/api/salary-advance-void'):
        return employee_advances.mutate(db,path,data,emp,row,error)
    if path == "/api/salary":
        base = amount(data.get("base_paise"), error, True)
        bonus = amount(data.get("bonus_paise", 0), error)
        deduction = amount(data.get("deduction_paise", 0), error)
        if deduction!=row["deduction_paise"]:
            fail("Use dated Salary advance entries for money already paid. Previous adjustments remain unchanged.",error,409)
        note = data.get("note", "")
        if not isinstance(note, str) or len(note) > 160:
            fail("Note must be under 160 characters", error)
        db.execute("INSERT INTO salaries(employee_id,month,base_paise,bonus_paise,deduction_paise,note) "
                   "VALUES(?,?,?,?,?,?) ON CONFLICT(employee_id,month) DO UPDATE SET "
                   "base_paise=excluded.base_paise,bonus_paise=excluded.bonus_paise,deduction_paise=excluded.deduction_paise,note=excluded.note,revision=salaries.revision+1",
                   (emp["id"], month, base, bonus, deduction, note.strip()))
        return {"ok": True}
    if row.get("advance_excess_paise",0):
        fail("Already-paid amounts exceed earnings. Review the salary before final payment.",error,409)
    if not row["can_pay"]:
        fail("Complete all attendance and wait until the month has ended before marking salary paid", error, 409)
    if type(data.get("expected_net_paise")) is not int or data["expected_net_paise"] != row["net_paise"]:
        fail("Salary changed. Refresh and review the amount again", error, 409)
    method = data.get("payment")
    if method not in ("Cash", "UPI", "Bank"):
        fail("Choose a payment method", error)
    row.update(paid_at=datetime.now(IST).isoformat(timespec="seconds"), payment=method, can_pay=False)
    db.execute("INSERT INTO salaries(employee_id,month,base_paise,bonus_paise,deduction_paise,note,paid_at,payment,snapshot) "
               "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(employee_id,month) DO UPDATE SET paid_at=excluded.paid_at,payment=excluded.payment,snapshot=excluded.snapshot,revision=salaries.revision+1",
               (emp["id"], month, row["base_paise"], row["bonus_paise"], row["deduction_paise"], row["note"], row["paid_at"], method, json.dumps(row)))
    return {"ok": True}
