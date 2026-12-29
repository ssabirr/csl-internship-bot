import pytest
import requests

from job_match import job_key, resolve_short_links


def job(url, title="Intern", id="a"):
    return {"id": id, "title": title, "url": url}


@pytest.mark.parametrize(
    "one, other, same",
    [
        ("https://www.x.co/jobs/12345/apply?utm_source=a", "http://x.co/jobs/12345?ref=b", True),
        ("https://x.co/job?b=2&id=12345", "https://x.co/job?id=12345&b=2", True),
        ("https://x.co/jobs/12345", "https://x.co/jobs/12346", False),
        ("https://x.co/job?id=12345", "https://x.co/job?id=99999", False),
        ("https://x.co/careers#12345", "https://x.co/careers#99999", False),
    ],
)
def test_job_key_compares_addresses(one, other, same):
    # Titles differ on purpose: with a job number, the address decides.
    assert (job_key(job(one, "A")) == job_key(job(other, "B"))) is same


def test_general_careers_page_needs_the_same_title():
    assert job_key(job("https://x.co/careers", "A")) != job_key(job("https://x.co/careers", "B"))
    assert job_key(job("https://x.co/careers", "A")) == job_key(job("https://x.co/careers/", " a"))


def _redirects(monkeypatch, handler):
    calls = []

    def fake_get(url, allow_redirects, timeout):
        assert allow_redirects is False
        calls.append(url)
        response = requests.Response()
        response.status_code = 302
        target = handler(url)
        if target:
            response.headers["Location"] = target
        return response

    monkeypatch.setattr("job_match.requests.get", fake_get)
    return calls


def test_only_short_links_are_followed(monkeypatch):
    calls = _redirects(monkeypatch, lambda url: "https://x.co/12345")
    listings = [job("https://go.vansh.nyc/q", id="s"), job("https://x.co/1", id="d"), job("http://[bad", id="b")]
    assert resolve_short_links(listings) == {"s": "https://x.co/12345"}
    assert calls == ["https://go.vansh.nyc/q"]


@pytest.mark.parametrize("target", [None, "javascript:alert(1)"])
def test_bad_redirects_are_ignored_and_an_outage_stops_early(monkeypatch, target):
    calls = _redirects(monkeypatch, lambda url: target)
    assert resolve_short_links([job("https://go.vansh.nyc/q", id=str(n)) for n in range(50)]) == {}
    assert len(calls) == 3
