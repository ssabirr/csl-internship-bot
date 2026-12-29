"""Recognises the same job when both sources list it.

The sources use different ids, titles and links for one job, and vanshb03's
links are short links that hide the employer's address. Following a short link
gives an address that can be compared.
"""

import re
import sys
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit

import requests

SHORT_LINK_HOSTS = {"go.vansh.nyc"}
# Stop following links after this many failures in a row, so an outage at the
# short-link site can't stall the run. Those listings keep their short link.
MAX_FAILURES = 3

TRACKING_PARAM = re.compile(r"^(utm_.*|ref|source|src|gh_src|lever-source.*)$", re.IGNORECASE)


def _host(url):
    try:
        return (urlsplit(str(url).strip()).hostname or "").lower()
    except ValueError:
        return ""


def is_short_link(listing):
    return _host(listing.get("url")) in SHORT_LINK_HOSTS


def resolve_short_links(listings):
    """Map each short-linked listing's id to the address its link leads to.

    Reads only the short-link site's redirect; never visits the employer.
    """
    resolved = {}
    failures = 0
    for listing in listings:
        if not is_short_link(listing):
            continue
        if failures >= MAX_FAILURES:
            print("Short links are not resolving; using them as they are.", file=sys.stderr)
            break
        url = listing["url"].strip()
        try:
            response = requests.get(url, allow_redirects=False, timeout=10)
            target = urljoin(url, response.headers["Location"])
            if not target.lower().startswith(("http://", "https://")):
                raise ValueError("not a web address")
        except (requests.RequestException, KeyError, ValueError):
            failures += 1
            continue
        failures = 0
        resolved[listing["id"]] = target
    return resolved


def job_key(listing, resolved=None):
    """The same text for the same job, whichever source it came from."""
    url = (resolved or {}).get(listing.get("id"), listing.get("url", ""))
    url = str(url).strip()
    try:
        parts = urlsplit(url)
        query = sorted((k, v) for k, v in parse_qsl(parts.query) if not TRACKING_PARAM.match(k))
        host = (parts.hostname or "").lower().removeprefix("www.")
    except ValueError:
        return f"job|{url}"
    path = re.sub(r"/(apply|application)$", "", parts.path.rstrip("/"), flags=re.IGNORECASE)
    key = f"job|{host}{path}?{urlencode(query)}#{parts.fragment}"
    if re.search(r"\d{4}", key):
        return key
    # No job number in the address: it may be a general careers page shared by
    # several jobs, so the title has to match as well.
    return f"{key}|{' '.join(str(listing.get('title', '')).lower().split())}"
