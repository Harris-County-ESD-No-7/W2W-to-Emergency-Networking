#!/usr/bin/env python3
"""
position_category_check.py -- find shifts in the next 28 days where the W2W
category does not fit the station (e.g. "Rehab 70" at Station 77) and email the
District Chiefs so the schedule can be corrected.

A shift is flagged only when BOTH are true:
  * (POSITION_ID, CATEGORY_ID) has no row in the equipment mapping, and
  * the station has no apparatus that could fill that category.
A missing mapping for a category the station CAN fill is an IT fix, not a
scheduling error; coverage_check.py already reports those to helpdesk@.

Read-only against W2W. Prints the report; sends mail only with --send.
  ./venv/bin/python position_category_check.py
  ./venv/bin/python position_category_check.py --send

The systemd timer fires daily; --every/--from make it act every 48 hours
(calendar patterns like */2 run two days in a row at month end):
  position_category_check.py --send --every 2 --from 2027-01-01
"""
from __future__ import annotations

import argparse
import os
import re
import smtplib
from datetime import date, datetime, timedelta
from email.message import EmailMessage
from zoneinfo import ZoneInfo

import requests

from config import W2W_TOKEN
from crew_mapping import (
    CATEGORY_ALIAS,
    Ignored_Positions,
    POSITION_AND_CATEGORY_TO_EQUIPMENT,
)

W2W_BASE = "https://www4.whentowork.com/cgi-bin/w2wD.dll/api"
TZ = ZoneInfo("America/Chicago")

MAIL_TO = os.environ.get("W2W_POSCAT_TO", "districtchiefs@springfd.org")
MAIL_FROM = os.environ.get("W2W_POSCAT_FROM", "noreply@springfd.org")
ERROR_TO = os.environ.get("W2W_EN_ALERT_TO", "helpdesk@springfd.org")
SMTP_HOST = os.environ.get("W2W_EN_SMTP_HOST", "relay.springfd.int")
SMTP_PORT = int(os.environ.get("W2W_EN_SMTP_PORT", "25"))

# First matching word in the category name wins -> apparatus types (unit call
# sign prefixes) that can fill it. No match = fits anywhere (Cadet, no category).
# Engine also accepts L/TW: ladder and tower houses staff those as the primary rig.
REQUIRES = [
    ("Rehab", {"RH"}),
    ("Safety", {"SAF"}),
    ("Tanker", {"T"}),
    ("Rescue", {"R"}),
    ("Tower", {"TW"}),
    ("Ladder", {"L", "TW"}),
    ("Engine", {"E", "L", "TW"}),
    ("HUT/Booster", {"HUT", "B"}),
    ("HUT", {"HUT"}),
    ("Booster", {"B"}),
    ("Chief", {"D"}),
]


def station_of(position_name: str) -> str:
    """'STATION 74 CADET/RECRUIT' and 'STATION 74' share apparatus."""
    return position_name.replace("CADET/RECRUIT", "").replace("CADET", "").strip()


def w2w(endpoint: str) -> list[dict]:
    r = requests.get(f"{W2W_BASE}/{endpoint}",
                     headers={"Accept": "application/json", "Authorization": W2W_TOKEN},
                     timeout=90)
    r.raise_for_status()
    return r.json()[endpoint.split("?")[0]]


def fetch_shifts(days: int) -> list[dict]:
    """Assigned shifts from today forward, fetched in <=14-day chunks."""
    today = datetime.now(TZ).date()
    shifts: dict[str, dict] = {}
    for offset in range(0, days, 14):
        start = today + timedelta(days=offset)
        end = today + timedelta(days=min(offset + 14, days) - 1)
        for s in w2w(f"AssignedShiftList?start_date={start:%m/%d/%Y}&end_date={end:%m/%d/%Y}"):
            shifts[s["SHIFT_ID"]] = s
    return list(shifts.values())


def find_problems(shifts: list[dict], positions: dict[str, str],
                  categories: dict[str, str]) -> list[dict]:
    apparatus: dict[str, set[str]] = {}
    units: dict[str, set[str]] = {}
    for (pos, _cat), unit in POSITION_AND_CATEGORY_TO_EQUIPMENT.items():
        if pos in positions:
            station = station_of(positions[pos])
            units.setdefault(station, set()).add(unit)
            apparatus.setdefault(station, set()).add(re.match(r"[A-Z]*", unit).group())

    problems = []
    for s in shifts:
        pos, cat = str(s["POSITION_ID"]), str(s["CATEGORY_ID"])
        if pos in Ignored_Positions or (pos, cat) in POSITION_AND_CATEGORY_TO_EQUIPMENT:
            continue
        station = station_of(positions.get(pos, ""))
        if station not in apparatus:
            continue  # position with no apparatus at all: nothing to compare against
        name = categories.get(CATEGORY_ALIAS.get(cat, cat), "")
        needs = next((types for word, types in REQUIRES
                      if word.lower() in name.lower()), None)
        if needs and not needs & apparatus[station]:
            problems.append({**s, "station": positions[pos],
                             "category": categories.get(cat, cat),
                             "units": ", ".join(sorted(units[station]))})
    return sorted(problems, key=lambda p: (datetime.strptime(p["START_DATE"], "%m/%d/%Y"),
                                           p["station"], p["LAST_NAME"]))


def report(problems: list[dict], days: int) -> str:
    lines = [
        f"These shifts in the next {days} days have a category that does not fit the",
        "station, so they will not show on the Emergency Networking crew schedule.",
        "Please correct them in WhenToWork.",
        "",
    ]
    for p in problems:
        lines.append(f"{p['START_DATE']} {p['START_TIME']}-{p['END_TIME']}  "
                     f"{p['FIRST_NAME']} {p['LAST_NAME']}")
        lines.append(f"    {p['station']} / {p['category']}  "
                     f"(station has: {p['units']})")
    lines += ["", "-- Riley, SFD IT (automated daily check)"]
    return "\n".join(lines)


def is_run_day(today: date, start: date, every: int) -> bool:
    return today >= start and (today - start).days % every == 0


def send(to: str, subject: str, body: str) -> None:
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = MAIL_FROM, to, subject
    msg.set_content(body)
    with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30) as s:
        s.send_message(msg)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--days", type=int, default=28)
    ap.add_argument("--send", action="store_true", help=f"email {MAIL_TO}")
    ap.add_argument("--every", type=int, default=1, help="only run every N days")
    ap.add_argument("--from", dest="start", type=date.fromisoformat,
                    default=date(2027, 1, 1), help="first run day for --every")
    args = ap.parse_args()

    today = datetime.now(TZ).date()
    if args.every > 1 and not is_run_day(today, args.start, args.every):
        print(f"{today} is not a run day (every {args.every}d from {args.start})")
        return

    try:
        positions = {str(r["POSITION_ID"]): r["POSITION_NAME"] for r in w2w("PositionList")}
        categories = {str(r["CATEGORY_ID"]): r["CATEGORY_NAME"] for r in w2w("CategoryList")}
        shifts = fetch_shifts(args.days)
        problems = find_problems(shifts, positions, categories)
        print(f"checked {len(shifts)} shift rows over {args.days}d: {len(problems)} problem(s)")
        if not problems:
            return
        body = report(problems, args.days)
        print(body)
        if args.send:
            send(MAIL_TO, f"W2W schedule: {len(problems)} shift(s) need correction", body)
            print(f"emailed {MAIL_TO}")
    except Exception as e:
        if args.send:  # a silently dead check looks the same as a clean schedule
            send(ERROR_TO, "[W2W position check] FAILED", f"{type(e).__name__}: {e}")
        raise


if __name__ == "__main__":
    main()
