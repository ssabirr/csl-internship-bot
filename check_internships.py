import hashlib
import json
import os
import subprocess
import sys
import time
import requests

from greenhouse import fetch_greenhouse
from job_match import is_short_link, job_key, resolve_short_links
from post_format import format_embed, group_listings, is_georgia, pack_messages

SOURCES = [
    (
        "SimplifyJobs",
        "https://raw.githubusercontent.com/SimplifyJobs/"
        "Summer2027-Internships/dev/.github/scripts/listings.json",
    ),
    (
        "vanshb03",
        "https://raw.githubusercontent.com/vanshb03/"
        "Summer2027-Internships/main/.github/scripts/listings.json",
    ),
]
STATE_PATH = "posted.json"

# Process at most this many new listings per run, oldest first; any excess
# is simply left for the next run (nothing is marked handled, so it's
# re-evaluated normally next time). This paces a real high-volume burst
# across several runs instead of processing it all in one shot, and -- since
# nothing is written when there's an excess -- a run that's still over the
# cap next time just processes the next batch, self-healing without any
# manual intervention.
PER_RUN_LISTING_LIMIT = 150

# Hard stop reserved for actual corruption (e.g. posted.json wiped or badly
# truncated), not a real high-volume day: exits without posting or writing
# any state, forcing a human to look. The 5-day freshness filter already
# bounds the worst case (fully empty posted.json) to a few hundred, so this
# sits well above any volume that's ever legitimate, while still being far
# below "thousands," which is what actual corruption looks like.
CORRUPTION_GUARD_THRESHOLD = 1000

# Only post listings whose date_posted is this recent -- otherwise a
# listing sourced weeks/months ago (e.g. a source repo backfilling old
# data, or a listing this bot simply hadn't seen yet) shows up as "new".
MAX_LISTING_AGE_DAYS = 5
MAX_LISTING_AGE_SECONDS = MAX_LISTING_AGE_DAYS * 86400
# The furthest back a run started by hand can reach for Georgia jobs.
MAX_CATCH_UP_DAYS = 60

# When Discord rate-limits us (HTTP 429), wait this long and retry the same
# batch. Waits are capped per destination so a run always ends inside the
# workflow's step timeout; whatever is left is picked up by the next run.
RATE_LIMIT_WAIT_SECONDS = 300
MAX_RATE_LIMIT_WAITS = 3
# If Discord asks for longer than this, give up until the next run.
MAX_RETRY_AFTER_SECONDS = 330
# Never start a wait that would end later than this into the run. Leaves room
# to post and save before the step timeout in .github/workflows/check.yml.
LAST_WAIT_ENDS_BY_SECONDS = 48 * 60
RUN_STARTED = time.monotonic()
# Pause between messages so a burst doesn't trip the limit to begin with.
SECONDS_BETWEEN_MESSAGES = 1.5

# Short pauses before retrying a brief outage (5xx, timeout, dropped connection).
TRANSIENT_RETRY_DELAYS = (2, 5, 10)

REQUIRED_FIELDS = ("id", "title", "url", "date_posted", "company_name")

# Sane epoch bounds for date_posted (year 2000 - year 2100). Rejects values
# datetime.fromtimestamp can't handle (e.g. upstream emitting milliseconds
# instead of seconds), which would otherwise raise unguarded in format_embed
# and permanently wedge that listing.
MIN_VALID_EPOCH = 946684800  # 2000-01-01T00:00:00Z
MAX_VALID_EPOCH = 4102444800  # 2100-01-01T00:00:00Z


def validate_listing(listing):
    """Return None if the listing can be posted, else a human-readable reason.

    Length problems are *not* rejections -- format_embed truncates instead.
    """
    if not isinstance(listing, dict):
        return "listing is not an object"
    for field in REQUIRED_FIELDS:
        value = listing.get(field)
        if value is None:
            return f"missing required field '{field}'"
        if isinstance(value, str) and not value.strip():
            return f"empty required field '{field}'"
    date_posted = listing.get("date_posted")
    if not isinstance(date_posted, (int, float)) or isinstance(date_posted, bool):
        return "field 'date_posted' is not a numeric timestamp"
    if not (MIN_VALID_EPOCH <= date_posted <= MAX_VALID_EPOCH):
        return "field 'date_posted' is outside the sane epoch range (2000-2100)"
    if not isinstance(listing.get("title"), str):
        return "field 'title' is not a string"
    if not isinstance(listing.get("url"), str):
        return "field 'url' is not a string"
    if not listing["url"].strip().lower().startswith(("http://", "https://")):
        return "field 'url' is not a web address"
    return None


def _sort_key(listing):
    date_posted = listing.get("date_posted")
    if isinstance(date_posted, (int, float)) and not isinstance(date_posted, bool):
        return (0, date_posted)
    return (1, 0)


def _is_postable(listing):
    return (
        listing.get("active") is True
        and listing.get("is_visible") is not False
    )


def dedup_key(listing):
    """Normalized (company, title, url) signature for cross-source dedup.

    Two independent tracker repos assign different `id`s to the same real
    internship; this identifies "the same job" regardless of which repo it
    came from.
    """
    company = str(listing.get("company_name", "")).strip().lower()
    title = str(listing.get("title", "")).strip().lower()
    url = str(listing.get("url", "")).strip().lower()
    return f"{company}|{title}|{url}"


def fingerprint(value):
    """Short stable stand-in for an id or dedup key, to keep state small."""
    return hashlib.sha256(str(value).encode("utf-8", "surrogatepass")).hexdigest()[:16]


def listing_fingerprints(listing):
    prints = {fingerprint(listing.get("id")), fingerprint(dedup_key(listing))}
    if listing.get("opening"):
        # The same opening on a company's other Greenhouse board.
        prints.add(fingerprint(listing["opening"]))
    return prints


def _is_recent(listing, now, max_age_seconds):
    """True unless date_posted is a valid timestamp older than the cutoff.

    A missing/malformed date_posted is left alone here -- validate_listing
    is what rejects those, keeping this function's only job "is it fresh."
    """
    date_posted = listing.get("date_posted")
    if not isinstance(date_posted, (int, float)) or isinstance(date_posted, bool):
        return True
    return (now - date_posted) <= max(max_age_seconds, listing.get("catch_up_seconds", 0))


def find_new_listings(source_listings, seen, now=None):
    if now is None:
        now = time.time()
    new = [
        listing
        for listing in source_listings
        if _is_postable(listing)
        and listing_fingerprints(listing).isdisjoint(seen)
        and _is_recent(listing, now, MAX_LISTING_AGE_SECONDS)
    ]
    new.sort(key=_sort_key)
    return new


def drop_known_jobs(listings, source_listings, seen, resolved):
    """Remove listings whose job this destination already has under another id.

    Returns (unique, repeats). When both sources bring a new job in the same
    run, the copy with more detail is kept. Each repeat is (listing, kept):
    `kept` is the copy about to be posted, or None if it was posted before.
    """
    posted_keys = {
        job_key(listing, resolved)
        for listing in source_listings
        if fingerprint(listing.get("id")) in seen and validate_listing(listing) is None
    }
    kept = {}
    repeats = []
    for listing in sorted(listings, key=lambda item: not item.get("category")):
        key = job_key(listing, resolved)
        old_key = job_key(listing, resolved, address_only=True)
        if key in posted_keys or not seen.isdisjoint({fingerprint(key), fingerprint(old_key)}):
            repeats.append((listing, None))
        elif key in kept:
            repeats.append((listing, kept[key]))
        else:
            kept[key] = listing
    kept_ids = {id(listing) for listing in kept.values()}
    return [listing for listing in listings if id(listing) in kept_ids], repeats


def bootstrap_seen(source_listings):
    """Fingerprints of every open listing, so none of them count as new."""
    seen = set()
    for listing in source_listings:
        if _is_postable(listing):
            seen |= listing_fingerprints(listing)
    return seen


def select_backfill(source_listings, count, now=None, resolved=None):
    """The `count` newest postable listings, one per distinct job.

    Drawn from the same rules as a normal run (recent, open, valid), so
    leaving these unseeded at bootstrap is enough for them to be posted --
    and retried on the next run if posting fails partway.
    """
    chosen = []
    seen_keys = set()
    for listing in reversed(find_new_listings(source_listings, set(), now=now)):
        if len(chosen) >= count:
            break
        key = job_key(listing, resolved)
        if key in seen_keys or validate_listing(listing) is not None:
            continue
        seen_keys.add(key)
        chosen.append(listing)
    return chosen


def fetch_source_listings(url):
    """Fetch one source, retrying brief failures.

    An empty or non-list response raises ValueError: it means the source is
    broken, and must not be mistaken for "no internships exist".
    """
    for delay in (*TRANSIENT_RETRY_DELAYS, None):
        try:
            response = requests.get(url, timeout=30)
            response.raise_for_status()
            data = response.json()
            if not isinstance(data, list) or not data:
                raise ValueError("source is empty or not a list")
            return [listing for listing in data if isinstance(listing, dict)]
        except (requests.RequestException, ValueError):
            if delay is None:
                raise
            time.sleep(delay)


def fetch_all_sources(sources):
    """Fetch every (name, url) source, tolerating individual failures.

    Returns (combined_listings, failed_source_names). A source that fails
    to fetch is skipped rather than failing the whole run -- one tracker
    repo being briefly down shouldn't block posting from the others.
    """
    combined = []
    failed = []
    for name, url in sources:
        try:
            combined.extend(fetch_source_listings(url))
        except (requests.RequestException, ValueError) as exc:
            print(f"Failed to fetch source '{name}': {type(exc).__name__}", file=sys.stderr)
            failed.append(name)
    return combined, failed


def _from_ids_and_keys(data):
    values = [*data.get("ids", []), *data.get("keys", [])]
    return {"seen": {fingerprint(value) for value in values}}


def load_state(path):
    """Load per-destination state, migrating every older format losslessly.

    Returns {"destinations": {name: {"seen": set}}}, or None if the file
    doesn't exist (first run ever). "seen" holds fingerprints of handled ids
    and dedup keys. Entries are never pruned: sources do bring listings back
    with a fresh date months later, and forgetting one would repost it.
    Older formats: a plain list of
    ids, a flat {"ids", "keys"} dict (both predate multiple destinations, so
    they belong to gsu), and {"ids", "keys"} per destination.
    """
    if not os.path.exists(path):
        return None
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if isinstance(data, list):
        data = {"ids": data}
    if "destinations" not in data:
        data = {"destinations": {"gsu": data}}
    destinations = {}
    for name, dest in data["destinations"].items():
        if "seen" in dest:
            destinations[name] = {"seen": set(dest["seen"])}
        else:
            destinations[name] = _from_ids_and_keys(dest)
    return {"destinations": destinations}


def save_state(path, state):
    serializable = {
        "destinations": {
            name: {"seen": sorted(dest["seen"])}
            for name, dest in state["destinations"].items()
        }
    }
    # Write then swap, so being killed mid-write can't leave a truncated file.
    temp_path = f"{path}.tmp"
    with open(temp_path, "w", encoding="utf-8") as f:
        # One entry per line (no indent) keeps git's stored deltas small.
        json.dump(serializable, f, indent=0)
        f.write("\n")
    os.replace(temp_path, path)


def checkpoint():
    """Push posted.json now, if the workflow configured how.

    Called before long waits and after each destination, so a run that dies
    later loses little. Failure is not fatal: the workflow saves again at the
    end of the job.
    """
    command = os.environ.get("CHECKPOINT_COMMAND")
    if not command:
        return
    try:
        subprocess.run(command.split(), check=True, timeout=150)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"Checkpoint failed ({type(exc).__name__}); will save at the end.", file=sys.stderr)


DESTINATIONS = [
    {"name": "gsu", "type": "bot", "channel_id": "1291082188812582974"},
    {"name": "icna", "type": "bot", "channel_id": "1557562463753343086"},
    # "backfill": on this destination's first run only, post this many of the
    # newest listings instead of starting with an empty channel.
    {"name": "hub", "type": "bot", "channel_id": "1587495357842202776", "backfill": 30},
]


def _resolve_auth(destination):
    """Returns the auth value (bot token or webhook URL) for a destination,
    or None if its required secret/env var is missing or empty -- callers
    must treat None as "skip this destination," never as a 'try anyway'.
    """
    if destination["type"] == "bot":
        return os.environ.get("DISCORD_BOT_TOKEN") or None
    if destination["type"] == "webhook":
        return os.environ.get(destination["secret_env"]) or None
    raise ValueError(f"Unknown destination type: {destination['type']!r}")


def _nonce(destination, embeds):
    """Same message, same nonce: Discord then drops an accidental repeat."""
    content = json.dumps([destination["channel_id"], embeds], sort_keys=True)
    return hashlib.sha256(content.encode("utf-8")).hexdigest()[:25]


def post_embeds(destination, auth, embeds):
    """Posts a batch of embeds to one destination.

    `auth` is the bot token (type: "bot") or the webhook URL itself
    (type: "webhook") -- whatever _resolve_auth returned for this
    destination. Raises requests.RequestException on failure, same
    contract the single-destination post_to_discord had.
    """
    if destination["type"] == "bot":
        url = f"https://discord.com/api/v10/channels/{destination['channel_id']}/messages"
        response = requests.post(
            url,
            headers={"Authorization": f"Bot {auth}"},
            json={"embeds": embeds, "nonce": _nonce(destination, embeds), "enforce_nonce": True},
            timeout=30,
        )
    elif destination["type"] == "webhook":
        response = requests.post(auth, json={"embeds": embeds}, timeout=30)
    else:
        raise ValueError(f"Unknown destination type: {destination['type']!r}")
    response.raise_for_status()


def _status_code(exc):
    """Extract an HTTP status code from a requests exception, if any.

    Never returns or logs the exception string: exceptions from `requests`
    can echo request details, and this keeps the bot token out of logs
    unconditionally rather than relying on knowing exactly what leaks.
    """
    response = getattr(exc, "response", None)
    if response is None:
        return None
    return getattr(response, "status_code", None)


def _retry_after_seconds(exc):
    try:
        return float(exc.response.headers.get("Retry-After", 0))
    except (AttributeError, TypeError, ValueError):
        return 0.0


def _is_transient(destination, exc):
    # Webhooks have no nonce, so a retry there could post the message twice.
    status = _status_code(exc)
    return destination["type"] == "bot" and (status is None or status >= 500)


def post_with_retry(name, destination, auth, embeds, budget):
    """post_embeds, but waits out rate limits and retries brief outages.

    budget["waits"] is how many rate-limit waits this destination has left; it
    is shared by all its messages and spent even if the message then fails.
    Raises the last exception once retries run out, or at once for others.
    """
    delays = list(TRANSIENT_RETRY_DELAYS)
    while True:
        try:
            post_embeds(destination, auth, embeds)
            return
        except requests.RequestException as exc:
            if _status_code(exc) != 429:
                if not delays or not _is_transient(destination, exc):
                    raise
                time.sleep(delays.pop(0))
                continue
            retry_after = _retry_after_seconds(exc)
            scope = exc.response.headers.get("X-RateLimit-Scope", "none given")
            print(f"[{name}] Rate limited (Retry-After {retry_after:g}s, scope {scope}).", flush=True)
            wait = max(RATE_LIMIT_WAIT_SECONDS, retry_after)
            out_of_time = time.monotonic() - RUN_STARTED + wait > LAST_WAIT_ENDS_BY_SECONDS
            if budget["waits"] <= 0 or retry_after > MAX_RETRY_AFTER_SECONDS or out_of_time:
                raise
            budget["waits"] -= 1
            print(f"[{name}] Waiting {wait:g}s, then retrying.", flush=True)
            checkpoint()
            time.sleep(wait)


def process_destination(name, destination, source_listings, state, save_callback, now=None, sources_complete=True, resolved=None):
    """Processes one destination's share of a run.

    `state` is the full {"destinations": {...}} tree; this destination's
    slice lives at state["destinations"][name], created fresh here if
    absent (bootstrap case). Mutates `state` in place and calls
    save_callback() after every change that should be persisted
    immediately -- never waits until the very end. Returns True if this
    destination finished without an unresolved error (even if it posted
    nothing), False if it hit a stop condition (missing secret,
    corruption guard, an unresolved batch failure) that should make the
    overall run exit non-zero. Callers should also treat any exception
    raised here as equivalent to a False return for this destination
    only -- see main()'s try/except around this call.

    `sources_complete` is False when one or more configured sources
    failed to fetch this run. Bootstrap is deferred (not attempted) in
    that case: seeding a destination's backlog from a partial listing
    set would under-seed it, and everything from the missing source
    would then look "new" and flood that destination once it finally
    loads -- bootstrap retries automatically on a future run once all
    sources succeed.
    """
    resolved = resolved or {}
    auth = _resolve_auth(destination)
    if auth is None:
        print(f"[{name}] Missing required secret; skipping this destination.", file=sys.stderr)
        return False

    if name not in state["destinations"]:
        if not sources_complete:
            print(f"[{name}] Deferring bootstrap: not all sources fetched successfully this run.")
            return True
        backfill = select_backfill(source_listings, destination.get("backfill", 0), now=now, resolved=resolved)
        seen = bootstrap_seen(source_listings)
        # Also leave the other source's copy of each chosen job unmarked, or
        # the chosen one would look already posted.
        backfill_keys = {job_key(listing, resolved) for listing in backfill}
        for listing in source_listings:
            if job_key(listing, resolved) in backfill_keys:
                seen -= listing_fingerprints(listing)
        state["destinations"][name] = {"seen": seen}
        save_callback()
        if not backfill:
            print(f"[{name}] Bootstrap: marked existing listings as seen, posted nothing.")
            return True
        print(
            f"[{name}] Bootstrap: marked existing listings as seen; "
            f"posting the {len(backfill)} newest."
        )

    dest_state = state["destinations"][name]
    new_listings = find_new_listings(source_listings, dest_state["seen"], now=now)

    if not new_listings:
        print(f"[{name}] No new listings.")
        return True

    if len(new_listings) > CORRUPTION_GUARD_THRESHOLD:
        print(
            f"[{name}] Refusing to post: {len(new_listings)} new listings exceeds the "
            f"corruption guard of {CORRUPTION_GUARD_THRESHOLD}. posted.json may be "
            "corrupted or truncated. Nothing was posted and no state was written for "
            "this destination; investigate before rerunning.",
            file=sys.stderr,
        )
        return False

    if len(new_listings) > PER_RUN_LISTING_LIMIT:
        print(
            f"[{name}] Found {len(new_listings)} new listings; processing the oldest "
            f"{PER_RUN_LISTING_LIMIT} this run and leaving the rest for future runs."
        )
        new_listings = new_listings[:PER_RUN_LISTING_LIMIT]

    postable = []
    skipped = []
    for listing in new_listings:
        reason = validate_listing(listing)
        if reason is None:
            postable.append(listing)
            continue
        if isinstance(listing, dict):
            listing_id = listing.get("id")
            print(f"[{name}] Skipping listing {listing_id!r}: {reason}")
            if listing_id is not None:
                skipped.append(listing)
        else:
            print(f"[{name}] Skipping listing: {reason}")

    if skipped:
        for listing in skipped:
            dest_state["seen"] |= listing_fingerprints(listing)
        save_callback()

    try:
        postable, repeats = drop_known_jobs(postable, source_listings, dest_state["seen"], resolved)
    except Exception as exc:
        # Posting a repeat is better than posting nothing.
        print(f"[{name}] Could not match jobs across sources: {type(exc).__name__}", file=sys.stderr)
        repeats = []
    marks = {
        id(listing): listing_fingerprints(listing) | {fingerprint(job_key(listing, resolved))}
        for listing in postable
    }
    already_posted = set()
    for listing, kept in repeats:
        # A repeat of a job still waiting to go out is marked along with it.
        (already_posted if kept is None else marks[id(kept)]).update(listing_fingerprints(listing))
    if already_posted:
        dest_state["seen"] |= already_posted
        save_callback()
    # Link straight to the employer instead of through the short link.
    marks_by_id = {str(listing["id"]): marks[id(listing)] for listing in postable}
    postable = [{**listing, "url": resolved.get(str(listing["id"]), listing["url"])} for listing in postable]

    posted_count = 0
    dropped_count = 0
    had_client_error = False
    budget = {"waits": MAX_RATE_LIMIT_WAITS}

    # Each batch is one message: a list of groups, each group one embed.
    batches = pack_messages(group_listings(postable))
    first = True

    while batches:
        batch = batches.pop(0)
        if not first:
            time.sleep(SECONDS_BETWEEN_MESSAGES)
        first = False
        listings = [listing for group in batch for listing in group]
        batch_ids = [listing["id"] for listing in listings]
        batch_seen = set().union(*(marks_by_id[str(listing["id"])] for listing in listings))
        try:
            embeds = [format_embed(group) for group in batch]
            post_with_retry(name, destination, auth, embeds, budget)
        except requests.RequestException as exc:
            status = _status_code(exc)
            if status == 400 and len(listings) > 1:
                # One bad listing fails the whole message; resend one by one
                # so only the bad one is dropped.
                batches[:0] = [[[listing]] for listing in listings]
                continue
            if status == 400:
                print(
                    f"[{name}] Discord rejected a batch with HTTP {status}; dropping "
                    f"these listings without retry: {batch_ids}",
                    file=sys.stderr,
                )
                dest_state["seen"] |= batch_seen
                save_callback()
                dropped_count += len(batch_ids)
                had_client_error = True
                continue
            status_text = status if status is not None else "no response"
            print(
                f"[{name}] Failed to post batch to Discord (HTTP {status_text}); "
                f"listing IDs in failed batch: {batch_ids}. Stopping; these will be "
                f"retried on the next run. {posted_count} listing(s) posted and saved "
                "so far.",
                file=sys.stderr,
            )
            return False

        dest_state["seen"] |= batch_seen
        save_callback()
        posted_count += len(batch_ids)

    print(
        f"[{name}] Posted {posted_count} new listing(s); "
        f"skipped {len(skipped)} invalid; dropped {dropped_count} rejected; "
        f"left out {len(repeats)} already listed by the other source."
    )

    return not had_client_error


def allow_older_georgia_jobs(greenhouse_listings, days_text):
    """For a run started by hand: let older Georgia jobs from Greenhouse through.

    Only the age limit changes. Jobs already posted are still skipped.
    """
    if not days_text.strip():
        return
    try:
        days = int(days_text)
    except ValueError:
        days = 0
    if not 1 <= days <= MAX_CATCH_UP_DAYS:
        print(f"Ignoring the Georgia catch-up: days must be 1 to {MAX_CATCH_UP_DAYS}.", file=sys.stderr)
        return
    for listing in greenhouse_listings:
        if any(is_georgia(place) for place in listing["locations"]):
            listing["catch_up_seconds"] = days * 86400
    print(f"Including Georgia jobs on Greenhouse from the last {days} days.")


def short_links_needed(source_listings, state):
    """Short-linked listings that at least one server is about to handle."""
    seen_everywhere = set.intersection(
        *(state["destinations"].get(d["name"], {"seen": set()})["seen"] for d in DESTINATIONS)
    )
    return [
        listing
        for listing in find_new_listings(source_listings, seen_everywhere)
        if is_short_link(listing) and validate_listing(listing) is None
    ]


def main():
    source_listings, failed_sources = fetch_all_sources(SOURCES)
    if len(failed_sources) == len(SOURCES):
        print("Failed to fetch any source; nothing to do.", file=sys.stderr)
        sys.exit(1)
    if failed_sources:
        print(f"Warning: continuing without source(s): {failed_sources}", file=sys.stderr)

    state = load_state(STATE_PATH)
    if state is None:
        state = {"destinations": {}}

    def save_callback():
        save_state(STATE_PATH, state)

    # An extra source: its failures don't count as a failed source.
    greenhouse_listings = fetch_greenhouse(source_listings)
    allow_older_georgia_jobs(greenhouse_listings, os.environ.get("GEORGIA_DAYS", ""))
    source_listings = source_listings + greenhouse_listings

    sources_complete = not failed_sources

    try:
        resolved = resolve_short_links(short_links_needed(source_listings, state))
    except Exception as exc:
        # Matching jobs across sources is a nicety; posting must go on without.
        print(f"Could not resolve short links: {type(exc).__name__}", file=sys.stderr)
        resolved = {}

    all_ok = True
    for destination in DESTINATIONS:
        name = destination["name"]
        try:
            ok = process_destination(
                name,
                destination,
                source_listings,
                state,
                save_callback,
                sources_complete=sources_complete,
                resolved=resolved,
            )
        except Exception as exc:
            # Never let one destination's unexpected failure stop the others
            # from being attempted. Log only the exception type, not str(exc)
            # -- it could echo request details, same policy as _status_code.
            print(f"[{name}] Unexpected error: {type(exc).__name__}", file=sys.stderr)
            ok = False
        all_ok = all_ok and ok
        checkpoint()

    sys.exit(0 if all_ok else 1)


if __name__ == "__main__":
    main()
