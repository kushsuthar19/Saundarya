"""Part 3D salary formula check without the database.
Usage (test settings loaded, PYTHONPATH = repo): python3 salary3d_offline.py
1. Past months: the shared _month_salary() gives exactly what the old month
   detail (cd3a076) gave, on 2,000 random months (attendance, half days,
   morning duty, punch times, closed days, services, fixed/commission).
2. Current month: days after today are not absent (L4).
3. K2: _pay_values_for_month picks the values that applied in each month.
Prints RESULT: ALL PASS."""
import random, calendar
from datetime import date
import backend.routers.main_routers as mr

FREE = 2
def old_summary(info, yr, mo, att_by_day, svc_rows, day_off_set):
    """The old month-detail salary maths, as it was in cd3a076."""
    dim = calendar.monthrange(yr, mo)[1]
    rev = sum(float(r['line_total'] or 0) for r in svc_rows)
    present = half = morning = late = over = 0
    for day in range(1, dim + 1):
        d = f"{yr}-{mo:02d}-{day:02d}"; a = att_by_day.get(d)
        if a and a.get('is_present'): present += 1
        if a and a.get('half_day'): half += 1
        if a and a.get('morning_duty'): morning += 1
        ded, add, _ = mr._compute_day_timing(a.get('in_time') if a else None, a.get('out_time') if a else None)
        late += ded; over += add
    per_day = (info['base_salary'] or 0) / dim
    day_off_count = sum(1 for d in day_off_set if not (att_by_day.get(d) or {}).get('is_present'))
    full_absent = max(0, dim - present - day_off_count)
    chargeable = max(0, full_absent + half * 0.5 - FREE)
    base_earned = round((info['base_salary'] or 0) - chargeable * per_day)
    pct = 0.0 if info['salary_type'] == 'fixed' else (0.03 if rev >= 100000 else 0.02)
    comm = round(rev * pct)
    return {"present_days": present, "half_day_count": half, "morning_duty_count": morning,
            "full_absent_days": full_absent, "day_off_count": day_off_count, "chargeable_absent_days": chargeable,
            "base_earned": base_earned, "commission_amt": comm, "morning_duty_pay": morning * 150,
            "timing_net": over - late, "total_salary": base_earned + comm + morning * 150 + over - late}

TIMES_IN = [None, "09:55", "10:10", "10:30", "11:00", "12:45", "13:30"]
TIMES_OUT = [None, "13:00", "15:00", "18:30", "19:50", "20:30", "21:15"]
def random_month(rng, yr, mo):
    dim = calendar.monthrange(yr, mo)[1]; att = {}
    for day in range(1, dim + 1):
        if rng.random() < 0.8:
            d = f"{yr}-{mo:02d}-{day:02d}"
            att[d] = {"d": d, "is_present": 1 if rng.random() < 0.9 else 0, "half_day": 1 if rng.random() < 0.1 else 0,
                      "morning_duty": 1 if rng.random() < 0.15 else 0, "in_time": rng.choice(TIMES_IN),
                      "out_time": rng.choice(TIMES_OUT), "hours_worked": None, "id": day}
    offs = {f"{yr}-{mo:02d}-{d:02d}" for d in rng.sample(range(1, dim + 1), rng.choice([0, 0, 1, 2]))}
    svcs = [{"d": f"{yr}-{mo:02d}-{rng.randint(1, dim):02d}", "line_total": rng.choice([300, 800, 1500, 6000, 25000])}
            for _ in range(rng.randint(0, 40))]
    info = {"id": 1, "name": "X", "role": "B", "base_salary": rng.choice([0, 9000, 12000, 15000, 18500]),
            "device_user_id": None, "salary_type": rng.choice(["commission", "commission", "fixed"])}
    return info, att, offs, svcs

bad = 0
mr.today_ist = lambda: date(2026, 12, 20)
rng = random.Random(3)
for i in range(2000):
    yr, mo = rng.choice([(2026, 9), (2026, 10), (2026, 11), (2025, 2), (2024, 2)])
    info, att, offs, svcs = random_month(rng, yr, mo)
    dim = calendar.monthrange(yr, mo)[1]
    _days, new = mr._month_salary(info, yr, mo, dim, att, svcs, offs)
    old = old_summary(info, yr, mo, att, svcs, offs)
    diff = {k: (old[k], new[k]) for k in old if old[k] != new[k]}
    if diff:
        bad += 1
        if bad <= 5: print("  DIFFERENT", yr, mo, diff)
print(f"1. past months, old formula vs new: {2000 - bad}/2000 identical")

# 2. current month (today faked to 20 Dec 2026): 5 present days, 1 closed day
att = {f"2026-12-{d:02d}": {"d": f"2026-12-{d:02d}", "is_present": 1, "half_day": 0, "morning_duty": 0,
                           "in_time": "10:00", "out_time": "19:00", "hours_worked": 9, "id": d} for d in (1, 2, 4, 7, 8)}
info = {"id": 1, "name": "X", "role": "B", "base_salary": 15500, "device_user_id": None, "salary_type": "commission"}
_d, s = mr._month_salary(info, 2026, 12, 31, att, [], {"2026-12-10", "2026-12-25"})
ok2 = s["full_absent_days"] == 20 - 5 - 1 and s["counted_days"] == 20
print(f"2. 20 Dec: absent {s['full_absent_days']} (want 14 = 20 days - 5 present - 1 closed), "
      f"old formula would say {old_summary(info, 2026, 12, att, [], {'2026-12-10', '2026-12-25'})['full_absent_days']}: {'OK' if ok2 else 'WRONG'}")
_d, fut = mr._month_salary(info, 2027, 1, 31, {}, [], set())
ok2b = fut["full_absent_days"] == 0
print(f"   a future month (Jan 2027): absent {fut['full_absent_days']}: {'OK' if ok2b else 'WRONG'}")

# 3. K2 history lookup
hist = [{"until": "2026-08", "base_salary": 10000, "salary_type": "fixed"},
        {"until": "2026-11", "base_salary": 15000, "salary_type": "commission"}]
cur = {"base_salary": 20000, "salary_type": "commission"}
got = {m: (mr._pay_values_for_month(cur, hist, m)["base_salary"], mr._pay_values_for_month(cur, hist, m)["salary_type"])
       for m in ("2026-07", "2026-08", "2026-09", "2026-11", "2026-12", "2027-03")}
want = {"2026-07": (10000, "fixed"), "2026-08": (10000, "fixed"), "2026-09": (15000, "commission"),
        "2026-11": (15000, "commission"), "2026-12": (20000, "commission"), "2027-03": (20000, "commission")}
ok3 = got == want
print(f"3. K2 values per month: {got}: {'OK' if ok3 else 'WRONG'}")
print("RESULT: ALL PASS" if not bad and ok2 and ok2b and ok3 else "RESULT: FAILURES")
