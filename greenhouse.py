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
# SkillBridge is only for people leaving the military.
NOT_FOR_STUDENTS = re.compile(r"skillbridge", re.IGNORECASE)
TERM = re.compile(r"\b(spring|summer|fall|winter)\s+(20\d\d)\b", re.IGNORECASE)
REMOTE = re.compile(r"\bremote\b", re.IGNORECASE)
UNITED_STATES = re.compile(r"\b(US|USA|United States)\b|\bU\.S\.")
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
    return GEORGIA_BOARDS + [n for n in others if zlib.crc32(n.encode()) % HOURS_PER_ROUND == turn]


def _is_us_remote(location):
    if not REMOTE.search(location) or re.search("hybrid", location, re.IGNORECASE):
        return False
    return bool(UNITED_STATES.search(location)) or not FILLER.sub("", location)


def to_listing(job, board):
    """A Greenhouse job in the main sources' format, or None if not wanted."""
    title = " ".join(str(job["title"]).split())
    if not INTERNSHIP.search(title) or NOT_FOR_STUDENTS.search(title):
        return None
    locations = [part.strip() for part in str((job.get("location") or {}).get("name") or "").split(";")]
    locations = [part for part in locations if part]
    if not any(is_georgia(place) or _is_us_remote(place) for place in locations):
        return None
    published = datetime.fromisoformat(job["first_published"].replace("Z", "+00:00"))
    return {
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


def fetch_greenhouse(source_listings, now=None):
    """Listings from the Greenhouse boards due this hour. Never raises."""
    listings = []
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
                if listing:
                    listings.append(listing)
        print(f"Greenhouse: checked {checked} of {len(boards)} boards, {len(listings)} matching internships.")
    except Exception as exc:
        print(f"Greenhouse check failed: {type(exc).__name__}", file=sys.stderr)
    return listings
