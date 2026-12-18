"""The workers setting by day and hour: the `schedule` setting of a task.

A schedule is a list of rules, each {"days": ["mon", ...], "from": "09:00", "to": "18:00", "workers": 1}. `from` and
`to` are optional: without them the rule holds all day. A rule whose `to` is not after its `from` runs past midnight
and belongs to the day it starts on. The first rule that holds at a moment gives the workers then; when none does, the
`workers` setting gives it. The clock is the local one of the machine Hades runs on. 0 workers means no run starts.
"""
import re
import time

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
MOST = 20  # rules in a schedule
CLOCK = re.compile(r"([01]\d|2[0-3]):([0-5]\d)$")


def minutes(text):
    m = CLOCK.match(text)
    return int(m.group(1)) * 60 + int(m.group(2))


def clean(rules):
    """The schedule as it is stored, or ValueError saying what is wrong with it."""
    if not isinstance(rules, list) or len(rules) > MOST:
        raise ValueError("schedule is a list of at most %d rules" % MOST)
    out = []
    for n, r in enumerate(rules, 1):
        if not isinstance(r, dict) or set(r) - {"days", "from", "to", "workers"}:
            raise ValueError("schedule rule %d holds days, workers and, to bound its hours, from and to" % n)
        days, w = r.get("days"), r.get("workers")
        if not isinstance(days, list) or not days or any(d not in DAYS for d in days):
            raise ValueError("schedule rule %d: days is a list of %s" % (n, ", ".join(DAYS)))
        if not isinstance(w, int) or isinstance(w, bool) or w < 0:
            raise ValueError("schedule rule %d: workers is a whole number, 0 or more" % n)
        rule = {"days": [d for d in DAYS if d in days], "workers": w}
        a, b = r.get("from") or "", r.get("to") or ""
        if a or b:
            if not (isinstance(a, str) and isinstance(b, str) and CLOCK.match(a) and CLOCK.match(b)):
                raise ValueError("schedule rule %d: from and to are both given, as HH:MM" % n)
            rule["from"], rule["to"] = a, b
        out.append(rule)
    return out


def holds(rule, day, minute):
    """Does the rule hold on this day (0 is Monday) at this minute of it?"""
    days = [DAYS.index(d) for d in rule.get("days") or [] if d in DAYS]
    if not rule.get("from"):
        return day in days
    a, b = minutes(rule["from"]), minutes(rule["to"])
    if a < b:
        return day in days and a <= minute < b
    return (day in days and minute >= a) or ((day - 1) % 7 in days and minute < b)


def workers(settings, now=None):
    """(workers now, the rule that gives it or None), from the schedule and the workers setting."""
    t = time.localtime(now)
    for rule in settings.get("schedule") or []:
        try:
            if holds(rule, t.tm_wday, t.tm_hour * 60 + t.tm_min):
                return int(rule["workers"]), rule
        except (AttributeError, KeyError, TypeError, ValueError):  # a rule written by hand that cannot be read
            continue
    return int(settings.get("workers") or 0), None


def words(rule):
    days = rule["days"]
    span = ("%s to %s" % (days[0], days[-1]) if len(days) > 2 and [DAYS.index(d) for d in days] == list(range(DAYS.index(days[0]), DAYS.index(days[0]) + len(days)))
            else " ".join(days))
    return span + (" %s-%s" % (rule["from"], rule["to"]) if rule.get("from") else "")
