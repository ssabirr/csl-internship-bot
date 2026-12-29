from datetime import datetime, timezone
import json
import os
import sys
import time
import requests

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

# Discord limits.
EMBEDS_PER_MESSAGE = 10
TITLE_MAX_LEN = 256
DESCRIPTION_MAX_LEN = 4096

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

REQUIRED_FIELDS = ("id", "title", "url", "date_posted", "company_name")
MARKDOWN_SPECIAL_CHARS = "*_~`|>[]()"

# Sane epoch bounds for date_posted (year 2000 - year 2100). Rejects values
# datetime.fromtimestamp can't handle (e.g. upstream emitting milliseconds
# instead of seconds), which would otherwise raise unguarded in format_embed
# and permanently wedge that listing.
MIN_VALID_EPOCH = 946684800  # 2000-01-01T00:00:00Z
MAX_VALID_EPOCH = 4102444800  # 2100-01-01T00:00:00Z


def escape_markdown(text):
    """Escape Discord/Markdown-significant characters in free text."""
    out = []
    for char in str(text):
        if char == "\\" or char in MARKDOWN_SPECIAL_CHARS:
            out.append("\\")
        out.append(char)
    return "".join(out)


def truncate(text, limit):
    """Shorten text to at most `limit` characters, marking the cut."""
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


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
    return None


def chunked(items, size):
    """Split a list into consecutive chunks of at most `size` items."""
    if size < 1:
        raise ValueError("size must be at least 1")
    return [items[i : i + size] for i in range(0, len(items), size)]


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


def _is_recent(listing, now, max_age_seconds):
    """True unless date_posted is a valid timestamp older than the cutoff.

    A missing/malformed date_posted is left alone here -- validate_listing
    is what rejects those, keeping this function's only job "is it fresh."
    """
    date_posted = listing.get("date_posted")
    if not isinstance(date_posted, (int, float)) or isinstance(date_posted, bool):
        return True
    return (now - date_posted) <= max_age_seconds


def find_new_listings(source_listings, posted_ids, posted_keys=(), now=None):
    if now is None:
        now = time.time()
    posted_ids = set(posted_ids)
    posted_keys = set(posted_keys)
    new = [
        listing
        for listing in source_listings
        if _is_postable(listing)
        and listing.get("id") not in posted_ids
        and dedup_key(listing) not in posted_keys
        and _is_recent(listing, now, MAX_LISTING_AGE_SECONDS)
    ]
    new.sort(key=_sort_key)
    return new


def bootstrap_posted_ids(source_listings):
    return [listing["id"] for listing in source_listings if _is_postable(listing)]


def bootstrap_posted_keys(source_listings):
    return list(
        {dedup_key(listing) for listing in source_listings if _is_postable(listing)}
    )


def select_backfill(source_listings, count, now=None):
    """The `count` newest postable listings, one per distinct job.

    Drawn from the same rules as a normal run (recent, open, valid), so
    leaving these unseeded at bootstrap is enough for them to be posted --
    and retried on the next run if posting fails partway.
    """
    chosen = []
    seen_keys = set()
    for listing in reversed(find_new_listings(source_listings, [], now=now)):
        if len(chosen) >= count:
            break
        key = dedup_key(listing)
        if key in seen_keys or validate_listing(listing) is not None:
            continue
        seen_keys.add(key)
        chosen.append(listing)
    return chosen


def format_embed(listing):
    locations = listing.get("locations") or []
    if not isinstance(locations, list):
        locations = []
    location_text = ", ".join(str(loc) for loc in locations)

    company = escape_markdown(listing.get("company_name", ""))
    description = f"**{company}**"
    if location_text:
        description += f"\n{escape_markdown(location_text)}"

    timestamp = datetime.fromtimestamp(
        listing["date_posted"], tz=timezone.utc
    ).isoformat()

    return {
        "title": truncate(listing.get("title", ""), TITLE_MAX_LEN),
        "url": listing.get("url", ""),
        "description": truncate(description, DESCRIPTION_MAX_LEN),
        "fields": [],
        "timestamp": timestamp,
    }


def fetch_source_listings(url):
    response = requests.get(url, timeout=30)
    response.raise_for_status()
    return response.json()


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


def load_state(path):
    """Load per-destination state, migrating older formats.

    Returns {"destinations": {name: {"ids": [...], "keys": [...]}, ...}},
    or None if the file doesn't exist (first run ever). Pre-existing
    posted.json files from before this format existed are migrated into
    destinations.gsu: either a plain JSON array of ID strings (the oldest
    format), or the flat {"ids": [...], "keys": [...]} format (used
    before multi-destination support). Neither loses any tracked data.
    """
    if not os.path.exists(path):
        return None
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if isinstance(data, list):
        return {"destinations": {"gsu": {"ids": data, "keys": []}}}
    if "destinations" in data:
        return data
    return {
        "destinations": {
            "gsu": {"ids": data.get("ids", []), "keys": data.get("keys", [])}
        }
    }


def save_state(path, state):
    serializable = {"destinations": {}}
    for name, dest_state in state["destinations"].items():
        serializable["destinations"][name] = {
            "ids": sorted(dest_state["ids"]),
            "keys": sorted(dest_state["keys"]),
        }
    with open(path, "w", encoding="utf-8") as f:
        json.dump(serializable, f, indent=2)
        f.write("\n")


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
            url, headers={"Authorization": f"Bot {auth}"}, json={"embeds": embeds}, timeout=30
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


def process_destination(name, destination, source_listings, state, save_callback, now=None, sources_complete=True):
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
    auth = _resolve_auth(destination)
    if auth is None:
        print(f"[{name}] Missing required secret; skipping this destination.", file=sys.stderr)
        return False

    if name not in state["destinations"]:
        if not sources_complete:
            print(f"[{name}] Deferring bootstrap: not all sources fetched successfully this run.")
            return True
        backfill = select_backfill(source_listings, destination.get("backfill", 0), now=now)
        backfill_ids = {listing["id"] for listing in backfill}
        backfill_keys = {dedup_key(listing) for listing in backfill}
        seeded_ids = [i for i in bootstrap_posted_ids(source_listings) if i not in backfill_ids]
        seeded_keys = [k for k in bootstrap_posted_keys(source_listings) if k not in backfill_keys]
        state["destinations"][name] = {"ids": seeded_ids, "keys": seeded_keys}
        save_callback()
        if not backfill:
            print(f"[{name}] Bootstrap: seeded {len(seeded_ids)} active listing IDs, posted nothing.")
            return True
        print(
            f"[{name}] Bootstrap: seeded {len(seeded_ids)} active listing IDs; "
            f"posting the {len(backfill)} newest."
        )

    dest_state = state["destinations"][name]
    new_listings = find_new_listings(source_listings, dest_state["ids"], dest_state["keys"], now=now)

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

    posted_ids = list(dest_state["ids"])
    posted_keys = list(dest_state["keys"])

    postable = []
    skipped_ids = []
    skipped_keys = []
    for listing in new_listings:
        reason = validate_listing(listing)
        if reason is None:
            postable.append(listing)
            continue
        if isinstance(listing, dict):
            listing_id = listing.get("id")
            print(f"[{name}] Skipping listing {listing_id!r}: {reason}")
            if listing_id is not None:
                skipped_ids.append(listing_id)
                skipped_keys.append(dedup_key(listing))
        else:
            print(f"[{name}] Skipping listing: {reason}")

    if skipped_ids:
        posted_ids.extend(skipped_ids)
        posted_keys.extend(skipped_keys)
        dest_state["ids"] = posted_ids
        dest_state["keys"] = posted_keys
        save_callback()

    posted_count = 0
    dropped_count = 0
    had_client_error = False

    for batch in chunked(postable, EMBEDS_PER_MESSAGE):
        batch_ids = [listing["id"] for listing in batch]
        batch_keys = [dedup_key(listing) for listing in batch]
        try:
            post_embeds(destination, auth, [format_embed(listing) for listing in batch])
        except requests.RequestException as exc:
            status = _status_code(exc)
            if status == 400:
                print(
                    f"[{name}] Discord rejected a batch with HTTP {status}; dropping "
                    f"these listings without retry: {batch_ids}",
                    file=sys.stderr,
                )
                posted_ids.extend(batch_ids)
                posted_keys.extend(batch_keys)
                dest_state["ids"] = posted_ids
                dest_state["keys"] = posted_keys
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

        posted_ids.extend(batch_ids)
        posted_keys.extend(batch_keys)
        dest_state["ids"] = posted_ids
        dest_state["keys"] = posted_keys
        save_callback()
        posted_count += len(batch_ids)

    print(
        f"[{name}] Posted {posted_count} new listing(s); "
        f"skipped {len(skipped_ids)} invalid; dropped {dropped_count} rejected."
    )

    return not had_client_error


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

    sources_complete = not failed_sources

    all_ok = True
    for destination in DESTINATIONS:
        name = destination["name"]
        try:
            ok = process_destination(
                name, destination, source_listings, state, save_callback, sources_complete=sources_complete
            )
        except Exception as exc:
            # Never let one destination's unexpected failure stop the others
            # from being attempted. Log only the exception type, not str(exc)
            # -- it could echo request details, same policy as _status_code.
            print(f"[{name}] Unexpected error: {type(exc).__name__}", file=sys.stderr)
            ok = False
        all_ok = all_ok and ok

    sys.exit(0 if all_ok else 1)


if __name__ == "__main__":
    main()
