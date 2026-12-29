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
    [("Co-op, Finance", True), ("Internship", True), ("Internal Auditor", False), ("SkillBridge Intern", False)],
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
