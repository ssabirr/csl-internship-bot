import json
import time

import pytest
import requests

from check_internships import (
    MAX_LISTING_AGE_SECONDS,
    bootstrap_seen,
    dedup_key,
    find_new_listings,
    fingerprint,
    listing_fingerprints,
    post_with_retry,
    _resolve_auth,
    load_state,
    process_destination,
    save_state,
    validate_listing,
)
from post_format import DESCRIPTION_MAX_LEN, TITLE_MAX_LEN, escape_markdown, format_embed, truncate


@pytest.fixture(autouse=True)
def sleeps(monkeypatch):
    """No test really sleeps; tests can inspect what would have been slept."""
    monkeypatch.setattr("check_internships.fetch_greenhouse", lambda listings: [])
    recorded = []
    monkeypatch.setattr("check_internships.time.sleep", recorded.append)
    return recorded


def _listing(id_, active=True, date_posted=None):
    if date_posted is None:
        date_posted = int(time.time()) - 3600  # 1 hour ago -- always "recent"
    return {
        "id": id_,
        "active": active,
        "date_posted": date_posted,
        "company_name": "Acme",
        "title": "Intern",
        "locations": ["Remote"],
        "url": "https://example.com/job",
    }


def test_no_listings_returns_empty():
    assert find_new_listings([], []) == []


def test_all_already_posted_returns_empty():
    listings = [_listing("a"), _listing("b")]
    assert find_new_listings(listings, {fingerprint("a"), fingerprint("b")}) == []


def test_inactive_listings_excluded():
    listings = [_listing("a", active=False)]
    assert find_new_listings(listings, []) == []


def test_new_active_listing_included():
    listings = [_listing("a")]
    result = find_new_listings(listings, [])
    assert len(result) == 1
    assert result[0]["id"] == "a"


def test_sorted_oldest_first_by_date_posted():
    listings = [
        _listing("newer", date_posted=200),
        _listing("older", date_posted=100),
    ]
    # now=1000 keeps these tiny fixture timestamps "recent" -- this test is
    # about sort order, not the freshness filter (covered separately below).
    result = find_new_listings(listings, [], now=1000)
    assert [l["id"] for l in result] == ["older", "newer"]


def test_mix_of_posted_inactive_and_new():
    listings = [
        _listing("already-posted", date_posted=50),
        _listing("inactive", active=False, date_posted=60),
        _listing("new-one", date_posted=70),
    ]
    result = find_new_listings(listings, {fingerprint("already-posted")}, now=1000)
    assert [l["id"] for l in result] == ["new-one"]


# --- freshness filter -------------------------------------------------------


def test_excludes_listing_older_than_max_age():
    listing = _listing("a", date_posted=1000)
    now = 1000 + MAX_LISTING_AGE_SECONDS + 1
    assert find_new_listings([listing], [], now=now) == []


def test_includes_listing_at_exactly_max_age():
    listing = _listing("a", date_posted=1000)
    now = 1000 + MAX_LISTING_AGE_SECONDS
    assert [l["id"] for l in find_new_listings([listing], [], now=now)] == ["a"]


def test_includes_listing_within_max_age():
    listing = _listing("a", date_posted=1000)
    now = 1000 + MAX_LISTING_AGE_SECONDS - 1
    assert [l["id"] for l in find_new_listings([listing], [], now=now)] == ["a"]


def test_freshness_filter_does_not_reject_malformed_date_posted():
    # Not this filter's job -- validate_listing rejects malformed dates later.
    listing = _listing("a")
    listing["date_posted"] = "not a number"
    assert [l["id"] for l in find_new_listings([listing], [], now=1_000_000_000)] == ["a"]


def test_bootstrap_returns_only_active_ids():
    listings = [
        _listing("a", active=True),
        _listing("b", active=False),
        _listing("c", active=True),
    ]
    assert bootstrap_seen(listings) == listing_fingerprints(listings[0]) | listing_fingerprints(listings[2])


def test_bootstrap_empty_source_returns_empty():
    assert bootstrap_seen([]) == set()


def test_format_embed_contains_key_fields():
    listing = _listing("a", date_posted=1700000000)
    listing["company_name"] = "Acme Corp"
    listing["title"] = "Software Intern"
    listing["locations"] = ["Atlanta, GA", "Remote"]
    listing["url"] = "https://example.com/apply"

    embed = format_embed([listing])

    assert embed["title"] == "Software Intern"
    assert embed["url"] == "https://example.com/apply"
    assert "Acme Corp" in embed["description"]
    assert "Atlanta, GA · Remote" in embed["description"]
    assert isinstance(embed["timestamp"], str)


# --- is_visible filtering -------------------------------------------------


def test_is_visible_false_excluded_from_new_listings():
    listing = _listing("a")
    listing["is_visible"] = False
    assert find_new_listings([listing], []) == []


def test_is_visible_true_included_in_new_listings():
    listing = _listing("a")
    listing["is_visible"] = True
    assert [l["id"] for l in find_new_listings([listing], [])] == ["a"]


def test_missing_is_visible_treated_as_visible():
    listing = _listing("a")
    assert "is_visible" not in listing
    assert [l["id"] for l in find_new_listings([listing], [])] == ["a"]


def test_bootstrap_excludes_is_visible_false():
    a = _listing("a")
    b = _listing("b")
    b["is_visible"] = False
    c = _listing("c")
    c["is_visible"] = True
    assert fingerprint("b") not in bootstrap_seen([a, b, c])
    assert {fingerprint("a"), fingerprint("c")} <= bootstrap_seen([a, b, c])


# --- cross-source dedup ----------------------------------------------------


def test_dedup_key_normalizes_case_and_whitespace():
    a = _listing("a")
    a["company_name"] = "  Acme Corp  "
    a["title"] = "Software Intern"
    a["url"] = "https://example.com/Job"
    b = _listing("b")
    b["company_name"] = "acme corp"
    b["title"] = "SOFTWARE INTERN"
    b["url"] = "HTTPS://EXAMPLE.COM/JOB"
    assert dedup_key(a) == dedup_key(b)


def test_dedup_key_differs_for_different_jobs():
    a = _listing("a")
    b = _listing("b")
    b["company_name"] = "Different Co"
    assert dedup_key(a) != dedup_key(b)


def test_find_new_listings_excludes_by_posted_key_even_with_new_id():
    listing = _listing("brand-new-id")
    key = dedup_key(listing)
    assert find_new_listings([listing], {fingerprint(key)}) == []


# --- state load/save (migration from older formats) --------------------------


def test_load_state_returns_none_when_missing(tmp_path):
    assert load_state(str(tmp_path / "missing.json")) is None


@pytest.mark.parametrize(
    "old, name, values",
    [
        (["a", "b"], "gsu", ["a", "b"]),
        ({"ids": ["a"], "keys": ["k1"]}, "gsu", ["a", "k1"]),
        ({"destinations": {"icna": {"ids": ["a"], "keys": ["k1"]}}}, "icna", ["a", "k1"]),
    ],
)
def test_load_state_migrates_older_formats(tmp_path, old, name, values):
    path = tmp_path / "posted.json"
    path.write_text(json.dumps(old), encoding="utf-8")
    expected = {"seen": {fingerprint(v) for v in values}}
    assert load_state(str(path)) == {"destinations": {name: expected}}


def test_save_then_load_round_trips_multiple_destinations(tmp_path):
    path = str(tmp_path / "posted.json")
    state = {
        "destinations": {
            "gsu": {"seen": {"f2", "f1"}},
            "icna": {"seen": set()},
        }
    }
    save_state(path, state)
    assert load_state(path) == state
    assert [p.name for p in tmp_path.iterdir()] == ["posted.json"]


def test_lone_surrogate_in_a_listing_does_not_crash():
    listing = _listing("a")
    listing["title"] = "Intern \ud83d"
    assert find_new_listings([listing], set()) == [listing]


# --- rate limiting -----------------------------------------------------------


BOT = {"name": "gsu", "type": "bot", "channel_id": "1"}


def _http_error(status, retry_after=None):
    response = requests.Response()
    response.status_code = status
    if retry_after is not None:
        response.headers["Retry-After"] = str(retry_after)
    return requests.HTTPError(response=response)


def _post_failing_with(monkeypatch, errors):
    """Fake post_embeds that raises each queued error, then succeeds."""
    sent = []

    def fake(destination, auth, embeds):
        if errors:
            raise errors.pop(0)
        sent.append(embeds)

    monkeypatch.setattr("check_internships.post_embeds", fake)
    return sent


def test_429_waits_five_minutes_then_retries_same_batch(monkeypatch, sleeps):
    sent = _post_failing_with(monkeypatch, [_http_error(429, 2)])
    budget = {"waits": 3}
    post_with_retry("gsu", BOT, "t", ["batch"], budget)
    assert budget == {"waits": 2}
    assert sleeps == [300]
    assert sent == [["batch"]]


def test_429_waits_longer_when_discord_asks_for_longer(monkeypatch, sleeps):
    _post_failing_with(monkeypatch, [_http_error(429, 320)])
    post_with_retry("gsu", BOT, "t", ["batch"], {"waits": 3})
    assert sleeps == [320]


@pytest.mark.parametrize(
    "errors, waits",
    [
        ([_http_error(429) for _ in range(9)], [300, 300, 300]),
        ([_http_error(429, 3600)], []),
        ([_http_error(403)], []),
        ([_http_error(500) for _ in range(9)], [2, 5, 10]),
        ([requests.ConnectionError() for _ in range(9)], [2, 5, 10]),
    ],
)
def test_gives_up_after_three_waits_a_long_ban_or_other_errors(monkeypatch, sleeps, errors, waits):
    sent = _post_failing_with(monkeypatch, errors)
    with pytest.raises(requests.RequestException):
        post_with_retry("gsu", BOT, "t", ["batch"], {"waits": 3})
    assert sleeps == waits
    assert sent == []


def test_rate_limited_run_succeeds_and_posts_each_listing_once(monkeypatch, sleeps):
    now = int(time.time())
    listings = [_distinct_listing(n, now) for n in range(1, 26)]
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "fake")
    sent = _post_failing_with(monkeypatch, [_http_error(429, 1)])
    state = {"destinations": {"gsu": {"seen": set()}}}
    destination = {"name": "gsu", "type": "bot", "channel_id": "1"}

    assert process_destination("gsu", destination, listings, state, lambda: None, now=now) is True
    urls = [e["url"] for batch in sent for e in batch]
    assert len(urls) == len(set(urls)) == 25
    assert sleeps == [300, 1.5, 1.5]


def test_validate_accepts_complete_listing():
    assert validate_listing(_listing("a")) is None


def test_validate_rejects_each_missing_required_field():
    for field in ("id", "title", "url", "date_posted", "company_name"):
        listing = _listing("a")
        del listing[field]
        reason = validate_listing(listing)
        assert reason is not None, f"{field} should be required"
        assert field in reason


def test_validate_rejects_empty_string_field():
    listing = _listing("a")
    listing["title"] = "   "
    assert "title" in validate_listing(listing)


def test_validate_rejects_non_numeric_date_posted():
    listing = _listing("a")
    listing["date_posted"] = "yesterday"
    assert "date_posted" in validate_listing(listing)


def test_validate_rejects_out_of_range_date_posted():
    listing = _listing("a")
    listing["date_posted"] = 1700000000000  # milliseconds, not seconds
    assert "date_posted" in validate_listing(listing)


def test_validate_rejects_negative_date_posted():
    listing = _listing("a")
    listing["date_posted"] = -1
    assert "date_posted" in validate_listing(listing)


def test_validate_accepts_date_posted_at_range_boundaries():
    listing = _listing("a")
    listing["date_posted"] = 946684800  # 2000-01-01
    assert validate_listing(listing) is None
    listing["date_posted"] = 4102444800  # 2100-01-01
    assert validate_listing(listing) is None


def test_validate_rejects_non_dict():
    assert validate_listing("not a listing") is not None


def test_validate_accepts_oversized_title_and_description():
    # Length alone is never a rejection -- format_embed truncates.
    listing = _listing("a")
    listing["title"] = "x" * (TITLE_MAX_LEN + 50)
    listing["company_name"] = "y" * (DESCRIPTION_MAX_LEN + 50)
    assert validate_listing(listing) is None


def test_validate_allows_missing_locations():
    listing = _listing("a")
    del listing["locations"]
    assert validate_listing(listing) is None


# --- truncation / formatting fallbacks ------------------------------------


def test_truncate_leaves_short_text_alone():
    assert truncate("hello", 10) == "hello"


def test_truncate_shortens_long_text_to_limit():
    assert len(truncate("x" * 500, 256)) == 256


def test_format_embed_truncates_oversized_title():
    listing = _listing("a")
    listing["title"] = "x" * (TITLE_MAX_LEN + 50)
    assert len(format_embed([listing])["title"]) == TITLE_MAX_LEN


def test_format_embed_truncates_oversized_description():
    listing = _listing("a")
    listing["company_name"] = "y" * (DESCRIPTION_MAX_LEN + 500)
    description = format_embed([listing])["description"]
    assert len(description) < DESCRIPTION_MAX_LEN and "[Apply here](" in description


def test_format_embed_handles_missing_locations():
    listing = _listing("a")
    del listing["locations"]
    embed = format_embed([listing])
    assert "Acme" in embed["description"]


def test_format_embed_handles_non_list_locations():
    listing = _listing("a")
    listing["locations"] = None
    assert "Acme" in format_embed([listing])["description"]


# --- markdown escaping ----------------------------------------------------


def test_escape_markdown_escapes_special_characters():
    assert escape_markdown("[x](y)") == "\\[x\\]\\(y\\)"
    assert escape_markdown("a*b_c~d`e|f>g") == "a\\*b\\_c\\~d\\`e\\|f\\>g"


def test_escape_markdown_escapes_backslash():
    assert escape_markdown("a\\b") == "a\\\\b"


def test_escape_markdown_leaves_plain_text_alone():
    assert escape_markdown("Acme Corp, Inc.") == "Acme Corp, Inc."


def test_format_embed_escapes_company_name():
    listing = _listing("a")
    listing["company_name"] = "[Evil](https://phish.example)"
    description = format_embed([listing])["description"]
    assert "[Evil](https://phish.example)" not in description
    assert "\\[Evil\\]" in description


# --- multi-destination posting dispatch -------------------------------------


def test_resolve_auth_bot_type_reads_bot_token(monkeypatch):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "fake-token")
    destination = {"name": "gsu", "type": "bot", "channel_id": "123"}
    assert _resolve_auth(destination) == "fake-token"


def test_resolve_auth_webhook_type_reads_its_own_secret_env(monkeypatch):
    # Fixture name/secret are illustrative only -- no currently-configured
    # destination is type: "webhook"; this covers the dispatcher's generic
    # fallback path for a possible future server lacking "Manage Server".
    monkeypatch.setenv("DISCORD_SOME_OTHER_SERVER_WEBHOOK_URL", "https://discord.com/api/webhooks/fake")
    destination = {
        "name": "some_other_server",
        "type": "webhook",
        "secret_env": "DISCORD_SOME_OTHER_SERVER_WEBHOOK_URL",
    }
    assert _resolve_auth(destination) == "https://discord.com/api/webhooks/fake"


def test_resolve_auth_missing_env_var_returns_none(monkeypatch):
    monkeypatch.delenv("DISCORD_BOT_TOKEN", raising=False)
    destination = {"name": "gsu", "type": "bot", "channel_id": "123"}
    assert _resolve_auth(destination) is None


def test_resolve_auth_empty_string_env_var_returns_none(monkeypatch):
    monkeypatch.setenv("DISCORD_SOME_OTHER_SERVER_WEBHOOK_URL", "")
    destination = {
        "name": "some_other_server",
        "type": "webhook",
        "secret_env": "DISCORD_SOME_OTHER_SERVER_WEBHOOK_URL",
    }
    assert _resolve_auth(destination) is None


def test_resolve_auth_unknown_type_raises():
    destination = {"name": "bad", "type": "carrier_pigeon"}
    with pytest.raises(ValueError):
        _resolve_auth(destination)


# --- destination independence under unexpected errors -----------------------


def test_main_continues_other_destinations_if_one_raises_unexpectedly(monkeypatch, tmp_path):
    import check_internships as ci

    monkeypatch.setenv("DISCORD_BOT_TOKEN", "fake-token")
    monkeypatch.setattr(ci, "SOURCES", [("fake", "http://fake")])
    monkeypatch.setattr(ci, "fetch_all_sources", lambda sources: ([], []))
    monkeypatch.setattr(
        ci,
        "DESTINATIONS",
        [
            {"name": "bad", "type": "bot", "channel_id": "1"},
            {"name": "good", "type": "bot", "channel_id": "2"},
        ],
    )
    monkeypatch.setattr(ci, "STATE_PATH", str(tmp_path / "posted.json"))

    calls = []

    def fake_process_destination(name, destination, source_listings, state, save_callback, **kwargs):
        calls.append(name)
        if name == "bad":
            raise RuntimeError("boom")
        return True

    monkeypatch.setattr(ci, "process_destination", fake_process_destination)

    with pytest.raises(SystemExit) as exc_info:
        ci.main()

    assert calls == ["bad", "good"]
    assert exc_info.value.code == 1


# --- deferred bootstrap when a source failed to fetch ------------------------


def test_process_destination_defers_bootstrap_when_sources_incomplete(monkeypatch):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "fake-token")
    destination = {"name": "icna", "type": "bot", "channel_id": "123"}
    state = {"destinations": {}}
    calls = []

    ok = process_destination(
        "icna", destination, [], state, lambda: calls.append(1), sources_complete=False
    )

    assert ok is True
    assert "icna" not in state["destinations"]
    assert calls == []


def test_process_destination_bootstraps_when_sources_complete(monkeypatch):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "fake-token")
    destination = {"name": "icna", "type": "bot", "channel_id": "123"}
    listing = _listing("a")
    state = {"destinations": {}}
    calls = []

    ok = process_destination(
        "icna", destination, [listing], state, lambda: calls.append(1), sources_complete=True
    )

    assert ok is True
    assert state["destinations"]["icna"]["seen"] == listing_fingerprints(listing)
    assert len(calls) == 1


# --- first-run backfill -----------------------------------------------------


def _distinct_listing(n, now):
    listing = _listing(f"id{n}", date_posted=now - n * 60)
    listing["url"] = f"https://example.com/job/{n}"
    listing["company_name"] = f"Company {n}"  # so each one is its own post
    return listing


def _run_backfill(monkeypatch, listings, state, now, post):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "fake")
    monkeypatch.setattr("check_internships.post_embeds", post)
    destination = {"name": "hub", "type": "bot", "channel_id": "1", "backfill": 30}
    return process_destination("hub", destination, listings, state, lambda: None, now=now)


def test_backfill_posts_newest_30_oldest_first_then_nothing_on_next_run(monkeypatch):
    now = int(time.time())
    listings = [_distinct_listing(n, now) for n in range(1, 51)]
    duplicate = dict(listings[0], id="same-job-other-source")
    listings.append(duplicate)
    batches = []
    post = lambda dest, auth, embeds: batches.append([e["url"] for e in embeds])
    state = {"destinations": {}}

    assert _run_backfill(monkeypatch, listings, state, now, post) is True
    assert [len(b) for b in batches] == [10, 10, 10]
    posted = [url for batch in batches for url in batch]
    assert posted == [f"https://example.com/job/{n}" for n in range(30, 0, -1)]

    batches.clear()
    assert _run_backfill(monkeypatch, listings, state, now, post) is True
    assert batches == []


def test_backfill_failure_retries_only_unposted_listings(monkeypatch):
    now = int(time.time())
    listings = [_distinct_listing(n, now) for n in range(1, 51)]
    calls = []

    def fail_second(dest, auth, embeds):
        calls.append(len(embeds))
        if len(calls) == 2:
            raise _http_error(403)

    state = {"destinations": {}}
    assert _run_backfill(monkeypatch, listings, state, now, fail_second) is False
    assert _run_backfill(monkeypatch, listings, state, now, fail_second) is True
    assert calls == [10, 10, 10, 10]


# --- resilience --------------------------------------------------------------


def _run_gsu(listings, state, now, save=lambda: None):
    return process_destination("gsu", BOT, listings, state, save, now=now)


def _setup(monkeypatch, count, errors):
    now = int(time.time())
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "fake")
    sent = _post_failing_with(monkeypatch, errors)
    listings = [_distinct_listing(n, now) for n in range(1, count + 1)]
    return now, listings, sent, {"destinations": {"gsu": {"seen": set()}}}


def test_state_is_saved_after_every_message(monkeypatch):
    now, listings, sent, state = _setup(monkeypatch, 25, [])
    saved = []
    _run_gsu(listings, state, now, lambda: saved.append(len(state["destinations"]["gsu"]["seen"])))
    assert saved == [30, 60, 75]  # id, dedup key and job key for each listing


def test_wait_cap_is_shared_by_all_messages_to_a_server(monkeypatch, sleeps):
    now, listings, sent, state = _setup(monkeypatch, 30, [])
    calls = []

    def limited_every_other_call(dest, auth, embeds):
        calls.append(1)
        if len(calls) % 2:
            raise _http_error(429)

    monkeypatch.setattr("check_internships.post_embeds", limited_every_other_call)
    monkeypatch.setattr("check_internships.MAX_RATE_LIMIT_WAITS", 2)
    assert _run_gsu(listings, state, now) is False
    assert sleeps.count(300) == 2


def test_rejected_message_drops_only_the_bad_listing(monkeypatch):
    now, listings, sent, state = _setup(monkeypatch, 10, [])
    posted = []

    def reject_job_5(dest, auth, embeds):
        urls = [e["url"] for e in embeds]
        if "https://example.com/job/5" in urls:
            raise _http_error(400)
        posted.extend(urls)

    monkeypatch.setattr("check_internships.post_embeds", reject_job_5)
    assert _run_gsu(listings, state, now) is False
    assert posted == [f"https://example.com/job/{n}" for n in range(10, 0, -1) if n != 5]
    posted.clear()
    assert _run_gsu(listings, state, now) is True
    assert posted == []


def test_bot_messages_carry_a_stable_nonce_per_channel(monkeypatch):
    import check_internships as ci

    bodies = []

    def fake_post(url, **kwargs):
        bodies.append(kwargs["json"])
        response = requests.Response()
        response.status_code = 200
        return response

    monkeypatch.setattr("check_internships.requests.post", fake_post)
    for channel in ("1", "1", "2"):
        ci.post_embeds({"type": "bot", "channel_id": channel}, "t", [{"title": "x"}])
    nonces = [b["nonce"] for b in bodies]
    assert nonces[0] == nonces[1] != nonces[2]
    assert len(nonces[0]) == 25 and all(b["enforce_nonce"] is True for b in bodies)


def test_webhook_is_not_retried_after_an_ambiguous_failure(monkeypatch, sleeps):
    _post_failing_with(monkeypatch, [requests.Timeout()])
    with pytest.raises(requests.Timeout):
        post_with_retry("w", {"type": "webhook"}, "url", ["batch"], {"waits": 3})
    assert sleeps == []


@pytest.mark.parametrize("payload, ok", [([], False), ({}, False), ([{"id": "a"}, "junk", None], True)])
def test_source_payload_is_checked(monkeypatch, payload, ok):
    import check_internships as ci

    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return payload

    monkeypatch.setattr("check_internships.requests.get", lambda url, timeout: Response())
    listings, failed = ci.fetch_all_sources([("s", "http://s")])
    assert (listings, failed) == (([{"id": "a"}], []) if ok else ([], ["s"]))


def test_checkpoint_runs_before_a_long_wait_and_never_raises(monkeypatch, sleeps):
    order = []
    monkeypatch.setattr("check_internships.time.sleep", lambda s: order.append(s))

    def fake_run(command, **kwargs):
        order.append(command)
        raise OSError()

    monkeypatch.setenv("CHECKPOINT_COMMAND", "bash save_state.sh")
    monkeypatch.setattr("check_internships.subprocess.run", fake_run)
    _post_failing_with(monkeypatch, [_http_error(429)])
    post_with_retry("gsu", BOT, "t", ["batch"], {"waits": 3})
    assert order == [["bash", "save_state.sh"], 300]


def test_waits_are_spent_even_if_the_message_is_then_rejected(monkeypatch, sleeps):
    now, listings, sent, state = _setup(monkeypatch, 10, [])
    attempts = {}

    def limited_then_rejected(dest, auth, embeds):
        key = json.dumps(embeds)
        attempts[key] = attempts.get(key, 0) + 1
        raise _http_error(429 if attempts[key] <= 3 else 400)

    monkeypatch.setattr("check_internships.post_embeds", limited_then_rejected)
    assert _run_gsu(listings, state, now) is False
    assert sleeps.count(300) == 3


def test_no_wait_is_started_that_would_overrun_the_job(monkeypatch, sleeps):
    monkeypatch.setattr("check_internships.RUN_STARTED", time.monotonic() - 44 * 60)
    _post_failing_with(monkeypatch, [_http_error(429)])
    with pytest.raises(requests.HTTPError):
        post_with_retry("gsu", BOT, "t", ["batch"], {"waits": 3})
    assert sleeps == []


def test_main_checkpoints_after_every_server_with_a_timeout(monkeypatch, tmp_path):
    import check_internships as ci

    events = []
    monkeypatch.setenv("CHECKPOINT_COMMAND", "bash save_state.sh")
    monkeypatch.setattr(ci, "STATE_PATH", str(tmp_path / "posted.json"))
    monkeypatch.setattr(ci, "fetch_all_sources", lambda sources: ([], []))
    monkeypatch.setattr(ci, "process_destination", lambda name, *a, **k: events.append(name) or True)
    monkeypatch.setattr(ci.subprocess, "run", lambda cmd, **k: events.append(("save", k["timeout"] > 0)))
    with pytest.raises(SystemExit):
        ci.main()
    assert events == ["gsu", ("save", True), "icna", ("save", True), "hub", ("save", True)]


def test_source_fetch_is_retried_after_a_brief_outage(monkeypatch, sleeps):
    import check_internships as ci

    outcomes = [requests.Timeout(), [{"id": "a"}]]

    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return [{"id": "a"}]

    def fake_get(url, timeout):
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return Response()

    monkeypatch.setattr("check_internships.requests.get", fake_get)
    assert ci.fetch_all_sources([("s", "http://s")]) == ([{"id": "a"}], [])
    assert sleeps == [2]


# --- the same job in both sources --------------------------------------------


def _pair(now, n=1):
    """One job as each source lists it, and the resolved short link."""
    direct = _distinct_listing(n, now)
    direct.update(category="Software", title="Intern - Data", url=f"https://jobs.co/apply/12345{n}?utm_source=S")
    short = {**direct, "id": f"short{n}", "title": "Intern, Data", "url": f"https://go.vansh.nyc/x{n}"}
    del short["category"]
    return direct, short, {f"short{n}": f"https://www.jobs.co/apply/12345{n}?ref=v"}


def _post_all(monkeypatch, listings, state, now, resolved, errors=()):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "fake")
    sent = _post_failing_with(monkeypatch, list(errors))
    ok = process_destination("gsu", BOT, listings, state, lambda: None, now=now, resolved=resolved)
    return ok, "".join(e["description"] + e.get("url", "") for batch in sent for e in batch)


def test_job_in_both_sources_is_posted_once_with_the_detailed_copy(monkeypatch):
    now = int(time.time())
    direct, short, resolved = _pair(now)
    state = {"destinations": {"gsu": {"seen": set()}}}
    ok, text = _post_all(monkeypatch, [short, direct], state, now, resolved)
    assert ok and "Software" in text and "www.jobs.co" not in text
    # Alone, the short-linked copy links straight to the employer.
    alone = _post_all(monkeypatch, [short], {"destinations": {"gsu": {"seen": set()}}}, now, resolved)[1]
    assert "https://www.jobs.co/apply/123451" in alone and "go.vansh.nyc" not in alone
    assert listing_fingerprints(short) | listing_fingerprints(direct) <= state["destinations"]["gsu"]["seen"]


@pytest.mark.parametrize("first", ["direct", "short"])
def test_job_arriving_later_from_the_other_source_is_not_reposted(monkeypatch, first):
    now = int(time.time())
    direct, short, resolved = _pair(now)
    early = direct if first == "direct" else short
    state = {"destinations": {"gsu": {"seen": set()}}}
    assert _post_all(monkeypatch, [early], state, now, resolved)[1]
    # The first copy may even be gone from its source, and its link unresolved.
    later = short if early is direct else direct
    assert _post_all(monkeypatch, [later], state, now, resolved if later is short else {}) == (True, "")


def test_job_posted_before_this_feature_is_recognised_from_its_source(monkeypatch):
    now = int(time.time())
    direct, short, resolved = _pair(now)
    state = {"destinations": {"gsu": {"seen": listing_fingerprints(direct)}}}
    assert _post_all(monkeypatch, [direct, short], state, now, resolved) == (True, "")


def test_both_copies_are_retried_if_posting_fails(monkeypatch):
    now = int(time.time())
    direct, short, resolved = _pair(now)
    state = {"destinations": {"gsu": {"seen": set()}}}
    assert _post_all(monkeypatch, [direct, short], state, now, resolved, [_http_error(403)]) == (False, "")
    assert state["destinations"]["gsu"]["seen"] == set()
    assert _post_all(monkeypatch, [direct, short], state, now, resolved)[1]


def test_backfill_of_a_job_in_both_sources_survives_a_failed_first_run(monkeypatch):
    now = int(time.time())
    direct, short, resolved = _pair(now)
    monkeypatch.setitem(BOT, "backfill", 1)
    state = {"destinations": {}}
    assert _post_all(monkeypatch, [direct, short], state, now, resolved, [_http_error(403)]) == (False, "")
    assert _post_all(monkeypatch, [direct, short], state, now, resolved)[1]
    assert _post_all(monkeypatch, [direct, short], state, now, resolved) == (True, "")


def test_unresolved_short_link_is_still_posted(monkeypatch):
    now = int(time.time())
    _, short, _ = _pair(now)
    state = {"destinations": {"gsu": {"seen": set()}}}
    assert "https://go.vansh.nyc/x1" in _post_all(monkeypatch, [short], state, now, {})[1]


# --- grouped messages --------------------------------------------------------


def _same_company(now, count):
    listings = [_distinct_listing(n, now) for n in range(1, count + 1)]
    for n, listing in enumerate(listings):
        listing.update(company_name="Acme", title=f"Role {n}")
    return listings


def test_one_bad_listing_inside_a_single_group_drops_only_itself(monkeypatch):
    now, _, _, state = _setup(monkeypatch, 0, [])
    listings = _same_company(now, 5)
    posted = []

    def reject_job_3(dest, auth, embeds):
        text = json.dumps(embeds)
        if "job/3" in text:
            raise _http_error(400)
        posted.extend(n for n in range(1, 6) if f"job/{n}" in text)

    monkeypatch.setattr("check_internships.post_embeds", reject_job_3)
    assert _run_gsu(listings, state, now) is False
    assert sorted(posted) == [1, 2, 4, 5]


def test_every_listing_in_a_group_is_marked_seen(monkeypatch):
    now, _, sent, state = _setup(monkeypatch, 0, [])
    listings = _same_company(now, 5)
    assert _run_gsu(listings, state, now) is True
    assert len(sent) == 1 and len(sent[0]) == 1
    for listing in listings:
        assert listing_fingerprints(listing) <= state["destinations"]["gsu"]["seen"]


@pytest.mark.parametrize("bad", [{"id": ["x"]}, {"id": {"a": 1}}, {"url": "https://x.co/?q=\ud83d"}])
def test_one_odd_listing_does_not_stop_the_others(monkeypatch, bad):
    now = int(time.time())
    good = _distinct_listing(1, now)
    state = {"destinations": {"gsu": {"seen": listing_fingerprints(bad)}}}
    ok, text = _post_all(monkeypatch, [{**_distinct_listing(2, now), **bad}, good], state, now, {})
    assert ok and "https://example.com/job/1" in text


def test_posting_continues_if_matching_breaks(monkeypatch):
    now = int(time.time())

    def broken(*args):
        raise RuntimeError()

    monkeypatch.setattr("check_internships.drop_known_jobs", broken)
    state = {"destinations": {"gsu": {"seen": set()}}}
    assert "job/1" in _post_all(monkeypatch, [_distinct_listing(1, now)], state, now, {})[1]


def test_invalid_copy_does_not_hide_the_valid_one(monkeypatch):
    now = int(time.time())
    direct, short, resolved = _pair(now)
    direct["title"] = " "
    state = {"destinations": {"gsu": {"seen": listing_fingerprints(direct)}}}
    assert _post_all(monkeypatch, [direct, short], state, now, resolved)[1]


def test_backfill_counts_jobs_not_copies(monkeypatch):
    now = int(time.time())
    listings, resolved = [], {}
    for n in range(1, 41):
        direct, short, link = _pair(now, n)
        listings += [direct, short]
        resolved.update(link)
    monkeypatch.setitem(BOT, "backfill", 30)
    text = _post_all(monkeypatch, listings, {"destinations": {}}, now, resolved)[1]
    assert text.count("Apply here") == 30


def test_listing_without_a_web_address_is_rejected():
    assert validate_listing({**_listing("a"), "url": "www.example.com"}) is not None


def test_run_survives_a_crash_while_resolving_links(monkeypatch, tmp_path):
    import check_internships as ci

    called = []
    monkeypatch.setattr(ci, "STATE_PATH", str(tmp_path / "posted.json"))
    monkeypatch.setattr(ci, "fetch_all_sources", lambda sources: ([], []))
    monkeypatch.setattr(ci, "resolve_short_links", lambda listings: 1 / 0)
    monkeypatch.setattr(ci, "process_destination", lambda name, *a, **k: called.append(name) or True)
    with pytest.raises(SystemExit) as result:
        ci.main()
    assert result.value.code == 0 and called == ["gsu", "icna", "hub"]


# --- Greenhouse as an extra source -------------------------------------------


def test_main_posts_greenhouse_jobs_with_the_main_sources(monkeypatch, tmp_path):
    import check_internships as ci

    received = []
    monkeypatch.setattr(ci, "STATE_PATH", str(tmp_path / "posted.json"))
    monkeypatch.setattr(ci, "fetch_all_sources", lambda sources: ([_listing("a")], []))
    monkeypatch.setattr(ci, "fetch_greenhouse", lambda listings: [_listing("greenhouse-1")])
    monkeypatch.setattr(ci, "process_destination", lambda name, dest, src, *a, **k: received.append(src) or True)
    with pytest.raises(SystemExit):
        ci.main()
    assert [[item["id"] for item in src] for src in received] == [["a", "greenhouse-1"]] * 3


def test_greenhouse_job_posted_under_the_old_key_is_not_reposted(monkeypatch):
    now = int(time.time())
    job = _distinct_listing(1, now)
    job["url"] = "https://job-boards.greenhouse.io/acme/jobs/1234567"
    old = "job|job-boards.greenhouse.io/acme/jobs/1234567?#"
    state = {"destinations": {"gsu": {"seen": {fingerprint(old)}}}}
    assert _post_all(monkeypatch, [job], state, now, {}) == (True, "")


def _greenhouse_job(number, now, days_old, place="Atlanta, GA", **extra):
    job = _distinct_listing(number, now - days_old * 86400)
    job.update(id=f"greenhouse-{number}", locations=[place], **extra)
    return job


def test_catch_up_only_relaxes_age_for_georgia_jobs(monkeypatch):
    from check_internships import allow_older_georgia_jobs

    now = int(time.time())
    jobs = [
        _greenhouse_job(1, now, 12),
        _greenhouse_job(2, now, 16),
        _greenhouse_job(3, now, 12, place="Remote"),
        _greenhouse_job(4, now, 1, place="Remote"),
    ]
    main_source = _distinct_listing(5, now - 12 * 86400)
    main_source["locations"] = ["Atlanta, GA"]
    allow_older_georgia_jobs(jobs, "14")
    found = find_new_listings(jobs + [main_source], set(), now=now)
    assert {job["id"] for job in found} == {"greenhouse-1", "greenhouse-4"}
    # Posted once: running it again finds nothing.
    state = {"destinations": {"gsu": {"seen": set()}}}
    assert _post_all(monkeypatch, jobs, state, now, {})[1]
    assert _post_all(monkeypatch, jobs, state, now, {}) == (True, "")


@pytest.mark.parametrize("days", ["", " ", "0", "-3", "61", "abc", "1e3"])
def test_catch_up_ignores_unusable_days(days):
    from check_internships import allow_older_georgia_jobs

    now = int(time.time())
    jobs = [_greenhouse_job(1, now, 12)]
    allow_older_georgia_jobs(jobs, days)
    assert find_new_listings(jobs, set(), now=now) == []


def test_opening_seen_on_one_board_is_not_reposted_from_another(monkeypatch):
    now = int(time.time())
    state = {"destinations": {"gsu": {"seen": set()}}}
    first = _greenhouse_job(1, now, 1, opening="greenhouse-opening|7|x|y")
    second = _greenhouse_job(2, now, 1, opening="greenhouse-opening|7|x|y")
    assert _post_all(monkeypatch, [first], state, now, {})[1]
    assert _post_all(monkeypatch, [second], state, now, {}) == (True, "")

def test_main_applies_the_catch_up_days(monkeypatch, tmp_path):
    import check_internships as ci

    received = []
    job = _greenhouse_job(1, int(time.time()), 12)
    monkeypatch.setenv("GEORGIA_DAYS", "14")
    monkeypatch.setattr(ci, "STATE_PATH", str(tmp_path / "posted.json"))
    monkeypatch.setattr(ci, "fetch_all_sources", lambda sources: ([], []))
    monkeypatch.setattr(ci, "fetch_greenhouse", lambda listings: [job])
    monkeypatch.setattr(ci, "process_destination", lambda name, dest, src, *a, **k: received.append(src) or True)
    with pytest.raises(SystemExit):
        ci.main()
    assert received[0][0]["catch_up_seconds"] == 14 * 86400
