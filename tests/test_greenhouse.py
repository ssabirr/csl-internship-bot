import pytest
import requests

import greenhouse
from greenhouse import GEORGIA_BOARDS, HOURS_PER_ROUND, board_names, boards_for_this_hour, fetch_greenhouse, to_listing
from job_match import job_key


@pytest.fixture(autouse=True)
def pauses(monkeypatch):
    recorded = []
    monkeypatch.setattr("greenhouse.time.sleep", recorded.append)
    return recorded


def gh_job(title="Data Intern - Summer 2027", place="Atlanta, GA; Austin, TX", id=1234567):
    return {
        "id": id,
        "title": title,
        "location": {"name": place},
        "company_name": "Cortland",
        "absolute_url": f"https://job-boards.greenhouse.io/cortland/jobs/{id}",
        "first_published": "2026-12-21T10:00:00-05:00",
        "updated_at": "2026-12-28T10:00:00-05:00",
    }


def _feeds(monkeypatch, handler):
    calls = []

    def fake_get(url, timeout):
        calls.append(url.split("/")[-2])
        status, body = handler(calls[-1])
        response = requests.Response()
        response.status_code = status
        response.json = lambda: body
        return response

    monkeypatch.setattr("greenhouse.requests.get", fake_get)
    return calls


def test_job_is_converted_to_a_listing():
    assert to_listing(gh_job(), "cortland") == {
        "id": "greenhouse-1234567",
        "company_name": "Cortland",
        "title": "Data Intern - Summer 2027",
        "url": "https://job-boards.greenhouse.io/cortland/jobs/1234567",
        "locations": ["Atlanta, GA", "Austin, TX"],
        "terms": ["Summer 2027"],
        "date_posted": 1797865200,
        "active": True,
        "source": "Greenhouse",
    }


@pytest.mark.parametrize(
    "title, wanted",
    [("Co-op, Finance", True), ("Internship", True), ("Internal Auditor", False), ("Internship Program Manager", False), ("SkillBridge Intern", False)],
)
def test_only_student_internships(title, wanted):
    assert bool(to_listing(gh_job(title=title), "x")) is wanted


@pytest.mark.parametrize(
    "place, wanted",
    [
        ("Atlanta, Georgia, United States", True),
        ("245 TownPark Drive, Kennesaw, Georgia 30144", True),
        ("Remote, Georgia, USA", True),
        ("Remote", True),
        ("Remote/Flexible - United States", True),
        ("US-Remote", True),
        ("Colombia, Remote", False),
        ("Remote - India", False),
        ("Remote/Hybrid - New York", False),
        ("Tbilisi, Georgia", False),
        ("1200 W Georgia St, Vancouver", False),
        ("Atlanta, TX", False),
        ("Atlanta, Texas", False),
        ("Georgia, Vermont", False),
        ("Gori, Georgia", False),
        ("ATLANTA, GEORGIA", True),
        ("Remote - Texas", True),
        ("Remote, NY", True),
        ("Remote; Austin, TX", True),
        ("London; Remote", False),
        ("Remote (non-US)", False),
        ("Remote - Ontario, CA", False),
        ("Remote (United States | Canada)", True),
        ("Portland, OR (Remote)", True),
        ("London OR Remote", False),
        ("Non-remote, United States", False),
        ("999 West Georgia, Vancouver, BC", False),
        ("Chicago, Remote", True),
        ("Austin, TX", False),
        ("", False),
    ],
)
def test_only_georgia_and_us_remote(place, wanted):
    assert bool(to_listing(gh_job(place=place), "x")) is wanted


def test_boards_are_found_in_links():
    urls = [
        "https://job-boards.greenhouse.io/Acme/jobs/1?utm=2",
        "https://boards.greenhouse.io/beta/jobs/2",
        "https://boards.greenhouse.io/embed/job_app?for=gamma&token=3",
        "https://boards.greenhouse.io/embed/job_app?token=3",
        "https://job-boards.eu.greenhouse.io/europe/jobs/4",
        "https://acme.com/?gh_jid=5",
        "https://[bad",
        None,
    ]
    assert board_names([{"url": url} for url in urls]) == {"acme", "beta", "gamma"}


def test_every_board_gets_a_turn_and_georgia_ones_go_every_hour():
    names = {f"board{n}" for n in range(300)}
    rounds = [boards_for_this_hour(names, hour * 3600) for hour in range(HOURS_PER_ROUND)]
    assert names <= set().union(*rounds)
    assert all(set(GEORGIA_BOARDS) <= set(boards) and len(boards) < 120 for boards in rounds)


def test_one_bad_job_or_missing_board_does_not_hide_others(monkeypatch, pauses):
    def handler(board):
        if board == GEORGIA_BOARDS[0]:
            return 404, None
        if board == GEORGIA_BOARDS[1]:
            return 200, {"jobs": [{"title": "Intern"}, None, {**gh_job(), "first_published": None}, gh_job()]}
        return 200, {"jobs": []}

    calls = _feeds(monkeypatch, handler)
    assert [listing["id"] for listing in fetch_greenhouse([])] == ["greenhouse-1234567"]
    assert calls == GEORGIA_BOARDS and len(pauses) == len(calls)


def test_stops_when_refused_and_keeps_what_it_has(monkeypatch):
    calls = _feeds(monkeypatch, lambda b: (200, {"jobs": [gh_job()]}) if b == GEORGIA_BOARDS[0] else (429, None))
    assert len(fetch_greenhouse([])) == 1
    assert len(calls) == 4


def test_never_raises(monkeypatch):
    monkeypatch.setattr(greenhouse, "boards_for_this_hour", lambda *a: 1 / 0)
    assert fetch_greenhouse([{}]) == []


@pytest.mark.parametrize(
    "url",
    [
        "https://job-boards.greenhouse.io/acme/jobs/1234567",
        "https://boards.greenhouse.io/acme/jobs/1234567?gh_src=x",
        "https://boards.greenhouse.io/embed/job_app?token=1234567",
        "https://acme.com/careers/open?gh_jid=1234567",
    ],
)
def test_all_greenhouse_links_to_a_job_match(url):
    assert job_key({"url": url}) == "job|greenhouse|1234567"


def test_expressions_of_interest_are_skipped():
    assert to_listing({**gh_job(), "internal_job_id": None}, "x") is None
    assert to_listing({**gh_job(), "internal_job_id": 5}, "x")


def test_company_falls_back_to_the_board_name():
    assert to_listing({**gh_job(), "company_name": None}, "acme")["company_name"] == "acme"


def test_one_opening_on_two_boards_is_kept_once(monkeypatch):
    feeds = {
        GEORGIA_BOARDS[0]: [{**gh_job(id=1111111), "internal_job_id": 7}],
        GEORGIA_BOARDS[1]: [
            {**gh_job(id=2222222), "internal_job_id": 7},
            {**gh_job(id=3333333, place="Macon, GA"), "internal_job_id": 7},
        ],
    }
    _feeds(monkeypatch, lambda board: (200, {"jobs": feeds.get(board, [])}))
    assert [item["id"] for item in fetch_greenhouse([])] == ["greenhouse-1111111", "greenhouse-3333333"]


def test_closed_boards_and_scattered_failures_do_not_stop_the_check(monkeypatch):
    state = {"n": 0}

    def handler(board):
        state["n"] += 1
        return [(404, None), (500, None), (200, {"jobs": 5}), (200, {"jobs": []})][state["n"] % 4]

    assert len(_feeds(monkeypatch, handler)) == 0
    calls = _feeds(monkeypatch, handler)
    fetch_greenhouse([])
    assert calls == GEORGIA_BOARDS


def test_stops_after_its_time_limit(monkeypatch):
    clock = iter(range(0, 10_000, 60))
    monkeypatch.setattr("greenhouse.time.monotonic", lambda: next(clock))
    calls = _feeds(monkeypatch, lambda board: (200, {"jobs": []}))
    fetch_greenhouse([])
    assert len(calls) == 2


def test_start_moves_so_no_board_is_always_last():
    names = {f"board{n}" for n in range(300)}
    firsts = {boards_for_this_hour(names, day * 86400)[len(GEORGIA_BOARDS)] for day in range(10)}
    assert len(firsts) > 5


def test_numbers_that_are_not_greenhouse_ids_are_ignored():
    assert "greenhouse|" not in job_key({"url": "https://acme.com/jobs/1234567?token=7654321"})
    assert "greenhouse|" not in job_key({"url": "https://acme.com/?gh_jid=abc"})
