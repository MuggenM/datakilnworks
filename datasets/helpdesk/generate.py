"""Generate a fictional IT help desk dataset: 20,000 English tickets with comments, employees and agents.

    docker run --rm -v "$PWD":/d -w /d localspark-lakehouse-notebook python generate.py

Same seed = same data. Needs pyarrow (in the studio image). Every person, address and phone number is invented:
addresses use example.com, phone numbers the range the UK reserves for fiction (01632 960xxx). README.md describes the
columns, the patterns and the planted errors.
"""
import argparse
import math
import random
from datetime import datetime, timedelta
from pathlib import Path

import pyarrow as pa
import pyarrow.csv as pacsv
import pyarrow.parquet as pq

import texts as T

START, NOW = datetime(2024, 12, 21), datetime(2026, 12, 20, 23, 59)   # NOW = the moment the "export" was made
N_EMPLOYEES, N_AGENTS = 1500, 40
SLA_HOURS = {"Low": 168, "Medium": 72, "High": 24, "Urgent": 4}
MEDIAN_HOURS = {"Low": 60, "Medium": 24, "High": 6, "Urgent": 1.8}
SLOW_TEAM, SLOW_FACTOR = "Applications", 2.6
SITES = {"Rotterdam": 40, "Utrecht": 22, "Antwerp": 14, "Manchester": 14, "Dublin": 10}
DEPARTMENTS = {"Sales": 18, "Operations": 20, "Finance": 10, "Customer Service": 16, "Logistics": 12, "Marketing": 7, "HR": 5,
               "Engineering": 9, "Legal": 3}
DEVICES = {"ThinkPad T14": 35, "Latitude 5440": 30, "EliteBook 840": 20, "MacBook Pro": 10, "Surface Pro": 5}
CHANNELS = {"Portal": 45, "Email": 32, "Phone": 13, "Chat": 10}
TEAM_SIZE = {T.SD: 13, T.IAM: 6, T.NET: 5, T.WP: 7, T.APP: 6, T.SEC: 3}
# name: (first ticket, hours of reports, tickets, moment of the fix, only this site)
OUTAGES = {"vpn_outage": (datetime(2025, 3, 11, 7, 20), 5, 260, datetime(2025, 3, 11, 13, 5), None),
           "email_outage": (datetime(2025, 10, 6, 8, 5), 7, 340, datetime(2025, 10, 6, 16, 40), None),
           "wifi_outage": (datetime(2026, 6, 3, 8, 10), 31, 180, datetime(2026, 6, 4, 15, 30), "Utrecht")}
ERRORS = {"missing_category": 100, "resolved_before_created": 80, "double_report": 60, "duplicate_row": 40, "satisfaction_out_of_range": 40,
          "unknown_requester": 40, "misspelled_category": 40}


def pick(rng, weights):
    return rng.choices(list(weights), list(weights.values()))[0]


def day_weight(d):
    if d.weekday() >= 5:
        w = 0.07
    else:
        w = (1.45, 1.1, 1.0, 0.95, 0.8)[d.weekday()]
    if (d.month, d.day) >= (12, 22) or (d.month, d.day) <= (1, 2):
        w *= 0.2                                                     # Christmas holidays
    elif (d.month, d.day) in ((1, 1), (5, 1), (12, 25), (12, 26)):
        w *= 0.1
    elif (7, 15) <= (d.month, d.day) <= (8, 25):
        w *= 0.6                                                     # summer holidays
    return w * (1 + 0.25 * (d - START).days / 730)                   # slow growth


def moment(rng, day):
    hours = {7: 3, 8: 12, 9: 17, 10: 14, 11: 11, 12: 6, 13: 9, 14: 10, 15: 8, 16: 6, 17: 2, 18: 1, 20: 1, 22: 0.4}
    if day.weekday() == 0:
        hours |= {8: 24, 9: 28}
    return day + timedelta(hours=pick(rng, hours), seconds=rng.randrange(3600))


def workday(rng, t):
    """Move a moment outside office hours to the next working morning."""
    if t.hour >= 18:
        t = (t + timedelta(days=1)).replace(hour=0)
    while t.weekday() >= 5:
        t = (t + timedelta(days=1)).replace(hour=0)
    return t.replace(hour=8, minute=0, second=0) + timedelta(seconds=rng.randrange(7200)) if t.hour < 8 else t


def office_time(rng, first, span):
    """A moment in the conversation, during working hours when the period has any."""
    for _ in range(40):
        t = first + timedelta(seconds=int(span * rng.random()))
        if t.weekday() < 5 and 8 <= t.hour < 18:
            break
    return t


def people(rng):
    names = [(f, l) for f in T.FIRST for l in T.LAST]
    rng.shuffle(names)
    emp, agents = [], []
    for i, (f, l) in enumerate(names[:N_EMPLOYEES + N_AGENTS]):
        row = dict(full_name=f"{f} {l}", email=f"{f}.{l}@example.com".lower())
        if i < N_EMPLOYEES:
            emp.append(dict(employee_id=f"E{10001 + i}", **row, phone=f"+44 1632 960{rng.randrange(1000):03d}", department=pick(rng, DEPARTMENTS),
                            site=pick(rng, SITES), device=pick(rng, DEVICES),
                            hired_on=(datetime(2008, 1, 7) + timedelta(days=int(6190 * rng.random() ** 0.6))).date()))
        else:
            agents.append(dict(agent_id=f"A{101 + i - N_EMPLOYEES}", **row, team=None, level=rng.choices(["L1", "L2", "L3"], [5, 4, 2])[0]))
    teams = [t for t, n in TEAM_SIZE.items() for _ in range(n)]
    for a, t in zip(agents, teams):
        a["team"] = t
    return emp, agents


class Fill(dict):
    """Slot values, drawn once per ticket."""

    def __init__(self, rng, emp, colleague, created):
        howto = rng.choice(T.HOWTO)
        super().__init__(
            {k: rng.choice(v) for k, v in T.SLOTS.items()}, device=emp["device"], site=emp["site"], dept=emp["department"], empid=emp["employee_id"],
            colleague=colleague["full_name"], first=emp["full_name"].split()[0], howto=howto[0], howto_short=howto[1], floor=rng.randint(1, 6),
            n=rng.randint(3, 68), hex=f"{rng.randrange(16 ** 8):08X}", order=str(rng.randint(100000, 999999)), cost=f"CC{rng.randint(1000, 9999)}",
            printer=f"PRN-{emp['site'][:3].upper()}-{rng.randint(1, 24):02d}", printer2=f"PRN-{emp['site'][:3].upper()}-{rng.randint(25, 40)}",
            doctool=rng.choice(T.DOC_TOOLS), weekday=(created - timedelta(days=rng.randint(2, 6))).strftime("%A"))
        self["since"] = rng.choice(T.SINCE).format(**self)
        self["started"] = {"since this morning": "this morning", "since yesterday": "yesterday", "since last week": "last week",
                           "for about an hour": "about an hour ago"}.get(self["since"], "a few days ago")

    def __call__(self, text):
        out = text.format(**self).replace("the the ", "the ")
        return out[0].upper() + out[1:]


def typos(rng, text):
    words = text.split(" ")
    for i in rng.sample(range(len(words)), min(len(words), rng.randint(1, 3))):
        w = words[i]
        if len(w) > 4 and w.isalpha():
            p = rng.randrange(1, len(w) - 2)
            words[i] = rng.choice([w[:p] + w[p + 1] + w[p] + w[p + 2:], w[:p] + w[p + 1:], w[:p] + w[p] + w[p:]])
    return " ".join(words)


def write_text(rng, iss, fill, emp, channel, outage):
    """Title and description in the voice of one requester."""
    src = T.OUTAGES[outage] if outage else iss
    title, first = fill(rng.choice(src["titles"])), fill(rng.choice(src["body"]))
    if channel == "Phone":                                           # typed in by an agent during the call
        parts = ["Caller reports: " + first] + ([fill(rng.choice(iss["detail"]))] if rng.random() < .6 and not outage else [])
        return title, " ".join(parts + [f"Call back on {emp['phone']}."] * (rng.random() < .5))
    parts = [first]
    if rng.random() < .75 and not outage:
        parts.append(fill(rng.choice(iss["detail"])))
    if iss["kind"] == "Incident":
        if rng.random() < .45 and "since" not in first and not outage:
            parts.append(fill(rng.choice(T.SINCE_SENTENCE)))
        if rng.random() < .4 and iss["category"] != "Security":
            parts.append(fill(rng.choice(T.TRIED)))
        if rng.random() < .4 and iss["category"] != "Security":
            parts.append(fill(rng.choice(T.IMPACT)))
        if rng.random() < .05:
            parts.append(rng.choice(T.ANGRY))
    if rng.random() < .55 and not first.endswith("?"):
        parts.append(fill(rng.choice(T.ASK_INCIDENT if iss["kind"] == "Incident" else T.ASK_REQUEST)))
    if rng.random() < .04:
        title = rng.choice(T.LAZY_TITLES)
    text = " ".join(parts)
    if channel == "Chat":
        text = (rng.choice(["hi, ", "hey ", "hello, ", ""]) + text).lower() if rng.random() < .6 else text
    elif rng.random() < (.95 if channel == "Email" else .3):
        name = emp["full_name"] if rng.random() < .6 else fill["first"]
        text = f"{rng.choice(T.GREETING)}\n\n{text}\n\n{rng.choice(T.CLOSING)}\n{name}"
        if rng.random() < .3:
            text += f"\n{emp['department']} | {emp['phone']}"
        if channel == "Email" and rng.random() < .12:
            title = rng.choice(["Fwd: ", "RE: "]) + title
    if rng.random() < .09:
        text = typos(rng, text)
    return title, text


def write_comments(rng, tk, iss, fill, emp, agent, fix, late):
    """The conversation, as (author type, author, internal, text) in order of time."""
    done, A, U = tk["resolved_at"] is not None, "agent", "requester"
    say = []
    if tk["first_response_at"]:
        if rng.random() < .62:
            say.append((A, False, rng.choice(T.FIRST_REPLY)))
        if rng.random() < .33:
            q, a = rng.choice(iss["qa"])
            say.append((A, False, q))
            if tk["status"] != "Waiting for User":
                say.append((U, False, a))
        if rng.random() < .24:
            say.append((A, True, rng.choice(T.INTERNAL)))
        if late and rng.random() < .6:
            say += [(U, False, rng.choice(T.CHASE)), (A, False, rng.choice(T.UPDATE))][:rng.randint(1, 2)]
        if done and rng.random() < .55:
            say.append((A, False, rng.choice(T.SOLVED)))
            if rng.random() < .5:
                say.append((U, False, rng.choice(T.CONFIRM_LATE if late else T.CONFIRM)))
    fill["fix"], fill["agentfirst"] = fix, agent["full_name"].split()[0]
    end = tk["resolved_at"] or NOW
    first = tk["first_response_at"]
    span = max((end - first).total_seconds(), 60) if first else 0
    if not done:
        span = min(span, 5 * 86400)
    times = [first] + sorted(office_time(rng, first, span) for _ in say[1:]) if say else []
    return [dict(ticket_id=None, created_at=t, author_type=w, author_id=agent["agent_id"] if w == A else emp["employee_id"], is_internal=i, body=fill(x))
            for t, (w, i, x) in zip(times, say)]


def make_ticket(rng, created, emp, employees, by_team, outage=None):
    iss = next(i for i in T.ISSUES if i["key"] == T.OUTAGES[outage]["issue"]) if outage else rng.choices(T.ISSUES, [i["weight"] for i in T.ISSUES])[0]
    fill = Fill(rng, emp, rng.choice(employees), created)
    channel = pick(rng, CHANNELS | ({"Phone": 35} if outage else {}))
    prio = rng.choices(list(SLA_HOURS), (0, 1, 5, 4) if outage else iss["prio"])[0]
    agent = rng.choice(by_team[iss["team"]])
    title, text = write_text(rng, iss, fill, emp, channel, outage)
    if outage:
        fix = T.OUTAGES[outage]["fix"]
        resolved = max(OUTAGES[outage][3], created) + timedelta(minutes=rng.randint(5, 150))
        response = created + timedelta(minutes=rng.randint(3, 50))
    else:
        fix = fill(rng.choice(iss["fix"]))
        hours = MEDIAN_HOURS[prio] * math.exp(rng.gauss(0, .9)) * (SLOW_FACTOR if iss["team"] == SLOW_TEAM else 1)
        resolved, response = created + timedelta(hours=hours), created + timedelta(hours=hours * rng.uniform(.03, .35))
        if prio != "Urgent":
            resolved, response = workday(rng, resolved), workday(rng, response)
            resolved = max(resolved, response + timedelta(minutes=rng.randint(10, 150)))
    late = resolved > created + timedelta(hours=SLA_HOURS[prio])
    response = response.replace(microsecond=0)
    resolved = resolved.replace(microsecond=0)
    if resolved <= NOW:
        status = "Closed" if resolved < NOW - timedelta(days=7) else "Resolved"
    else:
        status = "New" if response > NOW else rng.choices(["In Progress", "Waiting for User"], [6, 4])[0]
        resolved, fix = None, None
    score = None
    if resolved and rng.random() < .42:
        mean = 4.4 - (1.3 if late else 0) - (.5 if iss["team"] == SLOW_TEAM else 0) - (.6 if outage else 0)
        score = min(5, max(1, round(rng.gauss(mean, .85))))
    tk = dict(ticket_id=None, created_at=created, first_response_at=response if response <= NOW else None, resolved_at=resolved,
              due_at=created + timedelta(hours=SLA_HOURS[prio]), type=iss["kind"], category=iss["category"], priority=prio, status=status,
              channel=channel, title=title, description=text, requester_id=emp["employee_id"], team=iss["team"],
              agent_id=agent["agent_id"] if status != "New" else None, resolution=fix, satisfaction=score)
    comments = write_comments(rng, tk, iss, fill, emp, agent, fix, late)
    return dict(t=tk, c=comments, label=dict(ticket_id=None, issue_type=iss["key"], major_incident=outage, planted_error=None))


def plant_errors(rng, items):
    """Break exactly sum(ERRORS) tickets, each in one way. Returns the items plus the double reports, and the duplicate rows."""
    done = [x for x in items if x["t"]["resolved_at"] and not x["label"]["major_incident"]]
    chosen = iter(rng.sample(done, sum(ERRORS.values())))
    extra, repeat = [], []
    for kind, count in ERRORS.items():
        for _ in range(count):
            x = next(chosen)
            t = x["t"]
            if kind == "double_report":                              # the same person sends the same text again a little later
                gap = timedelta(minutes=rng.randint(1, 25))
                x = dict(t=t | dict(created_at=t["created_at"] + gap, due_at=t["due_at"] + gap, first_response_at=t["resolved_at"],
                                    resolution="Duplicate of an earlier ticket.", satisfaction=None), c=[], label=dict(x["label"]))
                x["t"]["resolved_at"] = max(t["resolved_at"], x["t"]["created_at"])
                x["t"]["first_response_at"] = x["t"]["resolved_at"]
                extra.append(x)
            elif kind == "duplicate_row":
                repeat.append(x)
            elif kind == "missing_category":
                t["category"] = None
            elif kind == "resolved_before_created":
                t["resolved_at"] = t["created_at"] - timedelta(hours=rng.randint(1, 72))
            elif kind == "satisfaction_out_of_range":
                t["satisfaction"] = rng.choice([0, 9, 10, 99])
            elif kind == "unknown_requester":
                t["requester_id"] = f"E{rng.randint(90000, 99999)}"
            elif kind == "misspelled_category":
                c = t["category"]
                t["category"] = rng.choice([c.lower(), c.upper(), c + " ", c[:2] + c[3] + c[2] + c[4:]])
            x["label"]["planted_error"] = kind
    return items + extra, repeat


def build(seed, size):
    rng = random.Random(seed)
    employees, agents = people(rng)
    by_team = {t: [a for a in agents if a["team"] == t] for t in TEAM_SIZE}
    # a few people report a lot, most people little
    activity = [rng.paretovariate(1.6) for _ in employees]
    days = [START + timedelta(days=i) for i in range((NOW - START).days + 1)]
    normal = size - sum(o[2] for o in OUTAGES.values()) - ERRORS["double_report"] - ERRORS["duplicate_row"]
    items = [make_ticket(rng, moment(rng, d), e, employees, by_team)
             for d, e in zip(rng.choices(days, [day_weight(d) for d in days], k=normal), rng.choices(employees, activity, k=normal))]
    for name, (start, hours, count, _, site) in OUTAGES.items():
        for e in rng.sample([e for e in employees if site in (None, e["site"])], count):
            at = start + timedelta(hours=hours * rng.betavariate(1.3, 3))
            if at.hour >= 19 or at.hour < 7:
                at = at.replace(hour=rng.randint(8, 11)) + timedelta(days=at.hour >= 19)
            items.append(make_ticket(rng, at.replace(microsecond=0), e, employees, by_team, name))
    items, repeat = plant_errors(rng, items)
    items.sort(key=lambda x: x["t"]["created_at"])
    for i, x in enumerate(items, 1):
        for row in (x["t"], x["label"], *x["c"]):
            row["ticket_id"] = f"TCK-{i:06d}"
    tickets = sorted([x["t"] for x in items] + [x["t"] for x in repeat], key=lambda t: t["ticket_id"])
    comments = sorted((c for x in items for c in x["c"]), key=lambda c: (c["created_at"], c["ticket_id"]))
    comments = [dict(comment_id=i, **c) for i, c in enumerate(comments, 1)]
    return dict(tickets=tickets, ticket_comments=comments, employees=employees, agents=agents, ticket_labels=[x["label"] for x in items])


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", default=str(Path(__file__).parent / "data"))
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--tickets", type=int, default=20000, help="number of ticket rows, at least 5000")
    args = ap.parse_args()
    if args.tickets < 5000:
        ap.error("--tickets must be at least 5000")
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    for name, rows in build(args.seed, args.tickets).items():
        table = pa.Table.from_pylist(rows)
        table = table.cast(pa.schema([pa.field(f.name, pa.timestamp("ms") if pa.types.is_timestamp(f.type) else f.type) for f in table.schema]))
        pq.write_table(table, out / f"{name}.parquet", compression="zstd")
        if name == "tickets":
            pacsv.write_csv(table, out / "tickets.csv")
        print(f"{name:16} {table.num_rows:7,} rows  {(out / f'{name}.parquet').stat().st_size / 1e6:.1f} MB")


if __name__ == "__main__":
    main()
