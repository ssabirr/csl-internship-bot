"""Finds Georgia and US-remote internships directly on Greenhouse job boards.

Greenhouse gives every company that uses it a free public feed. Companies are
discovered from the links in the main sources, so there is no list to maintain.
This is an extra: any failure here is logged and never affects the main sources.
"""

import re
import sys
import time
import zlib
from datetime import datetime
from urllib.parse import parse_qs, urlsplit

import requests

from post_format import is_georgia

API = "https://boards-api.greenhouse.io/v1/boards/{}/jobs"

# Checked every run: boards that have had Georgia jobs. Others take turns.
GEORGIA_BOARDS = """
andurilindustries bgeinc bgeinccampus cortland databricks fanduel gusto hearst
hivefinancialsystems incidentiq nasdaq oldcastlebuildingenvelope onetrust
otrcapital1 premierautomation prophet purestorage ridgeline salesloft
southernpovertylawcenter stackav stripe syskahennessy veeamsoftware verkada
woolpert
""".split()

# Every other board is checked once per this many hours. New jobs stay
# eligible for days, so nothing is missed.
HOURS_PER_ROUND = 6
# Greenhouse refuses rapid requests, so go one at a time and stop when told to.
SECONDS_BETWEEN_REQUESTS = 0.4
MAX_REFUSALS = 3
MAX_SECONDS = 150

INTERNSHIP = re.compile(r"\b(interns?|internships?|co-?ops?)\b", re.IGNORECASE)
# SkillBridge is only for people leaving the military; the rest run internships.
NOT_FOR_STUDENTS = re.compile(
    r"skillbridge|\brecruiter, interns|\b(internships?|interns?|co-?op) (program )?(manager|coordinator|recruiter|director|lead)\b",
    re.IGNORECASE,
)
TERM = re.compile(r"\b(spring|summer|fall|winter)\s+(20\d\d)\b", re.IGNORECASE)
REMOTE = re.compile(r"\bremote\b", re.IGNORECASE)
# IN and DE are left out because they usually mean India and Germany, and OR
# because it is also a word.
STATES = (
    "Alabama Alaska Arizona Arkansas California Colorado Connecticut Delaware Florida Georgia Hawaii Idaho "
    "Illinois Indiana Iowa Kansas Kentucky Louisiana Maine Maryland Massachusetts Michigan Minnesota "
    "Mississippi Missouri Montana Nebraska Nevada Ohio Oklahoma Oregon Pennsylvania Tennessee Texas Utah "
    "Vermont Virginia Washington Wisconsin Wyoming "
    "AL AK AZ AR CA CO CT FL GA HI ID IL IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND OH OK "
    "PA RI SC SD TN TX UT VT VA WA WV WI WY DC"
).split() + ["New Hampshire", "New Jersey", "New Mexico", "New York", "North Carolina", "North Dakota"]
STATES += ["Chicago", "NYC", "SF", "San Francisco", "Rhode Island", "South Carolina", "South Dakota", "West Virginia"]
COUNTRY = r"\b(US|USA|United States)\b|\bU\.S\."
NAMES_COUNTRY = re.compile(COUNTRY)
UNITED_STATES = re.compile(COUNTRY + r"|, OR\b|\b(" + "|".join(STATES) + r")\b")
NOT_US = re.compile(r"\bnon-?\s?(U\.?S|remote)\b|\b(outside|except)\b", re.IGNORECASE)
ABROAD = re.compile(r"\b(Canada|Ontario|Toronto|Tel Aviv|Israel|Bogot[aá]|Colombia)\b", re.IGNORECASE)
FILLER = re.compile(r"\b(remote|fully|flexible|or|in|the)\b|[^A-Za-z]", re.IGNORECASE)


def board_names(source_listings):
    """Greenhouse board names found in the main sources' links."""
    names = set()
    for listing in source_listings:
        try:
            parts = urlsplit(str(listing.get("url", "")))
            if parts.hostname not in ("boards.greenhouse.io", "job-boards.greenhouse.io"):
                continue
            path = parts.path.strip("/").split("/")
            name = path[0] if len(path) == 3 and path[1] == "jobs" else ""
            name = name or parse_qs(parts.query).get("for", [""])[0]
        except ValueError:
            continue
        if re.fullmatch(r"[A-Za-z0-9_-]+", name):
            names.add(name.lower())
    return names


def boards_for_this_hour(names, now):
    turn = int(now // 3600) % HOURS_PER_ROUND
    others = sorted(set(names) - set(GEORGIA_BOARDS))
    due = [n for n in others if zlib.crc32(n.encode()) % HOURS_PER_ROUND == turn]
    # Start further along each day, so if runs keep stopping early it isn't
    # always the same boards that miss out.
    start = int(now // 86400) * 17 % len(due) if due else 0
    return GEORGIA_BOARDS + due[start:] + due[:start]


def _is_us_remote(location, all_locations):
    if not REMOTE.search(location) or NOT_US.search(location) or re.search("hybrid", location, re.IGNORECASE):
        return False
    if NAMES_COUNTRY.search(location):
        return True
    if ABROAD.search(location):
        return False
    if UNITED_STATES.search(location):
        return True
    # Just "Remote": trust it unless the job's other locations are all abroad.
    others = [place for place in all_locations if place != location]
    return not FILLER.sub("", location) and (not others or any(map(UNITED_STATES.search, others)))


def to_listing(job, board):
    """A Greenhouse job in the main sources' format, or None if not wanted."""
    title = " ".join(str(job["title"]).split())
    if not INTERNSHIP.search(title) or NOT_FOR_STUDENTS.search(title):
        return None
    if job.get("internal_job_id", 0) is None:
        return None  # An "expression of interest", not a real opening.
    locations = [part.strip() for part in str((job.get("location") or {}).get("name") or "").split(";")]
    locations = [part for part in locations if part]
    if not any(is_georgia(place) or _is_us_remote(place, locations) for place in locations):
        return None
    published = datetime.fromisoformat(job["first_published"].replace("Z", "+00:00"))
    listing = {
        "id": f"greenhouse-{job['id']}",
        "company_name": str(job.get("company_name") or board).strip(),
        "title": title,
        "url": job["absolute_url"],
        "locations": locations,
        "terms": [f"{season.capitalize()} {year}" for season, year in TERM.findall(title)],
        "date_posted": int(published.timestamp()),
        "active": True,
        "source": "Greenhouse",
    }
    if job.get("internal_job_id"):
        # Some companies list one opening on two boards, with different links.
        listing["opening"] = f"greenhouse-opening|{job['internal_job_id']}|{title}|{';'.join(locations)}"
    return listing


def fetch_greenhouse(source_listings, now=None):
    """Listings from the Greenhouse boards due this hour. Never raises."""
    listings = []
    openings = set()
    checked = refusals = 0
    try:
        boards = boards_for_this_hour(board_names(source_listings), now or time.time())
        started = time.monotonic()
        for board in boards:
            if refusals >= MAX_REFUSALS or time.monotonic() - started > MAX_SECONDS:
                print("Greenhouse: stopping early; the rest are checked later.", file=sys.stderr)
                break
            time.sleep(SECONDS_BETWEEN_REQUESTS)
            try:
                response = requests.get(API.format(board), timeout=20)
                if response.status_code == 404:
                    continue  # The company closed its board.
                response.raise_for_status()
                jobs = response.json()["jobs"]
                if not isinstance(jobs, list):
                    raise ValueError("unexpected answer")
            except (requests.RequestException, ValueError, KeyError, TypeError):
                refusals += 1
                continue
            refusals = 0
            checked += 1
            for job in jobs:
                try:
                    listing = to_listing(job, board)
                except (KeyError, TypeError, ValueError, AttributeError):
                    continue  # One odd job must not hide the others.
                if not listing:
                    continue
                opening = listing.get("opening")
                if opening and opening in openings:
                    continue
                openings.add(opening)
                listings.append(listing)
        print(f"Greenhouse: checked {checked} of {len(boards)} boards, {len(listings)} matching internships.")
    except Exception as exc:
        print(f"Greenhouse check failed: {type(exc).__name__}", file=sys.stderr)
    return listings
