"""Recognises the same job when both sources list it.

The sources use different ids, titles and links for one job, and vanshb03's
links are short links that hide the employer's address. Following a short link
gives an address that can be compared.
"""

import re
import sys
import time
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit

import requests

SHORT_LINK_HOSTS = {"go.vansh.nyc"}
# Stop following links after this many failures in a row, so an outage at the
# short-link site can't stall the run. Those listings keep their short link.
MAX_FAILURES = 3
# ...and after this long in total, in case the site is slow but still answers.
MAX_SECONDS = 60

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
    led_here = {}
    failures = 0
    started = time.monotonic()
    for listing in listings:
        if not is_short_link(listing):
            continue
        if failures >= MAX_FAILURES or time.monotonic() - started > MAX_SECONDS:
            print("Short links are not resolving; using them as they are.", file=sys.stderr)
            break
        url = listing["url"].strip()
        try:
            response = requests.get(url, allow_redirects=False, timeout=10)
            target = urljoin(url, response.headers["Location"])
            if not target.lower().startswith(("http://", "https://")):
                raise ValueError("not a web address")
            if _host(target) in SHORT_LINK_HOSTS:
                raise ValueError("leads back to the short-link site")
        except (requests.RequestException, KeyError, ValueError):
            failures += 1
            continue
        failures = 0
        resolved[str(listing["id"])] = target
        led_here.setdefault(target, set()).add(_job_name(listing))
    # Different jobs all leading to one address means it's a notice or home
    # page, not a job. Keep the short links rather than treat them as one job.
    return {key: target for key, target in resolved.items() if len(led_here[target]) == 1}


def _job_name(listing):
    text = f"{listing.get('company_name', '')} | {listing.get('title', '')}"
    return " ".join(text.lower().split())


def _greenhouse_id(host, path, query):
    """Greenhouse's own job number, which appears in several forms of link."""
    number = query.get("gh_jid", "")
    if not number and host.endswith("greenhouse.io"):
        in_path = re.search(r"/jobs/(\d+)", path)
        number = in_path.group(1) if in_path else query.get("token", "")
    return number if re.fullmatch(r"\d{5,}", number) else ""


def job_key(listing, resolved=None, address_only=False):
    """The same text for the same job, whichever source it came from.

    `address_only` gives the form used before Greenhouse numbers were
    recognised, so jobs posted back then still match.

    Never raises: one odd listing must not stop the others from posting.
    """
    url = (resolved or {}).get(str(listing.get("id")), listing.get("url", ""))
    url = str(url).strip()
    try:
        parts = urlsplit(url)
        query = sorted((k, v) for k, v in parse_qsl(parts.query) if not TRACKING_PARAM.match(k))
        host = (parts.hostname or "").lower().removeprefix("www.")
        greenhouse_id = _greenhouse_id(host, parts.path, dict(query))
        if greenhouse_id and not address_only:
            return f"job|greenhouse|{greenhouse_id}"
        query = urlencode(query, errors="surrogatepass")
    except ValueError:
        return f"job|{url}"
    path = re.sub(r"/(apply|application)$", "", parts.path.rstrip("/"), flags=re.IGNORECASE)
    key = f"job|{host}{path}?{query}#{parts.fragment}"
    if re.search(r"\d{4}", key):
        return key
    # No job number in the address: it may be a general careers page shared by
    # several jobs, so the company and title have to match as well.
    return f"{key}|{_job_name(listing)}"
