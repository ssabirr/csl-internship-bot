import pytest

from post_format import (
    DEFAULT_COLOR,
    DESCRIPTION_MAX_LEN,
    EMBEDS_PER_MESSAGE,
    FIELDS,
    MESSAGE_MAX_CHARS,
    _discord_length,
    format_embed,
    group_listings,
    pack_messages,
)


def job(n, company="Acme", title="Intern", locations=("Austin, TX",), **extra):
    return {
        "id": f"id{n}",
        "company_name": company,
        "title": title,
        "url": f"https://example.com/{n}",
        "locations": list(locations),
        "date_posted": 1_798_000_000 + n,
        **extra,
    }


def ids(groups):
    return [[listing["id"] for listing in group] for group in groups]


def test_same_role_in_several_places_is_one_post_with_a_link_each():
    groups = group_listings([job(1), job(2, title=" intern ", locations=["Boston, MA"])])
    assert ids(groups) == [["id1", "id2"]]
    embed = format_embed(groups[0])
    assert "url" not in embed
    assert "[Austin, TX](https://example.com/1) · [Boston, MA](https://example.com/2)" in embed["description"]


def test_company_with_three_roles_shares_one_post_but_two_roles_do_not():
    assert ids(group_listings([job(1, title="A"), job(2, title="B")])) == [["id1"], ["id2"]]
    groups = group_listings([job(1, title="A"), job(2, title="B"), job(3, title="C")])
    assert ids(groups) == [["id1", "id2", "id3"]]
    embed = format_embed(groups[0])
    assert embed["title"] == "Acme · 3 new roles"
    assert all(f"[{t}](https://example.com/{n})" in embed["description"] for n, t in enumerate("ABC", 1))


def test_different_companies_are_never_mixed():
    assert len(group_listings([job(n, company=f"C{n}") for n in range(5)])) == 5


def test_newest_group_comes_last():
    groups = group_listings([job(9, company="New"), job(1, company="Old"), job(5, company="Mid")])
    assert [group[0]["company_name"] for group in groups] == ["Old", "Mid", "New"]


def test_big_batch_keeps_every_link_within_discord_limits():
    long = "https://example.com/" + "x" * 230 + "/"
    listings = [job(n, title=f"Role {n % 40}", url=f"{long}{n}") for n in range(150)]
    messages = pack_messages(group_listings(listings))
    embeds = [[format_embed(group) for group in message] for message in messages]
    text = "".join(e["description"] for message in embeds for e in message)
    assert all(f"/{n})" in text for n in range(150))
    assert sorted(l["id"] for m in messages for g in m for l in g) == sorted(l["id"] for l in listings)
    for message in embeds:
        assert len(message) <= EMBEDS_PER_MESSAGE
        assert sum(map(_discord_length, message)) <= MESSAGE_MAX_CHARS
        assert all("…" not in e["description"] for e in message)


def test_details_color_and_georgia_badge():
    embed = format_embed(
        [job(1, locations=["Austin, TX", "Atlanta, GA"], category="Software", terms=["Summer 2027"], degrees=["PhD"])]
    )
    assert embed["color"] == FIELDS["software"][2]
    assert "Atlanta, GA · Austin, TX\n📍 **Georgia**\n💻 Software · Summer 2027 · PhD" in embed["description"]


@pytest.mark.parametrize(
    "location, badge",
    [
        ("Alpharetta, GA", "Georgia"),
        ("Remote in USA", "Remote"),
        ("Tbilisi, Georgia", None),
        ("Gaithersburg, MD", None),
        ("Austin, TX", None),
    ],
)
def test_badges(location, badge):
    description = format_embed([job(1, locations=[location])])["description"]
    assert ("📍" in description) == bool(badge)
    assert badge is None or f"📍 **{badge}**" in description


def test_unknown_or_broken_details_are_left_out():
    for extra in ({}, {"category": None, "terms": "x", "degrees": 5}, {"category": "??", "terms": ["N/A", None]}):
        embed = format_embed([job(1, **extra)])
        assert embed["color"] == DEFAULT_COLOR
        assert embed["description"] == "**Acme**\nAustin, TX\n**[Apply here](https://example.com/1)**"


def test_links_survive_brackets_spaces_and_parentheses():
    listings = [job(n, title=t, url="https://e.com/a b(1)") for n, t in enumerate(["X [Y]", "B", "C"])]
    assert "[X (Y)](https://e.com/a%20b%281%29)" in format_embed(listings)["description"]


def test_all_locations_are_shown_with_georgia_first():
    embed = format_embed([job(1, locations=[f"City {n}" for n in range(52)] + ["Atlanta, GA"])])
    assert "Atlanta, GA · City 0" in embed["description"]
    assert all(f"City {n}" in embed["description"] for n in range(52))
    assert len(embed["description"]) < DESCRIPTION_MAX_LEN


def test_details_that_differ_are_shown_on_their_own_link():
    listings = [
        job(1, category="Quant", terms=["Summer 2027"], degrees=["PhD"]),
        job(2, category="Quant", terms=["Summer 2027"], degrees=["Master's"]),
    ]
    description = format_embed(listings)["description"]
    assert "📈 Quant · Summer 2027\n" in description
    assert (
        "**Apply:**\n• [Austin, TX](https://example.com/1) · PhD\n"
        "• [Austin, TX #2](https://example.com/2) · Master's" in description
    )
    # An opening that states nothing must not seem to share the others' details.
    description = format_embed([*listings, job(3)])["description"]
    assert "• [Austin, TX](https://example.com/1) · 📈 Quant · Summer 2027 · PhD\n" in description
    assert description.endswith("• [Austin, TX #3](https://example.com/3)")


def test_group_uses_its_newest_date_and_most_common_color():
    listings = [job(1, category="Hardware"), job(50, category="Software Engineering"), job(9, category="Software")]
    groups = group_listings([job(30, company="Other"), *listings])
    assert [group[0]["company_name"] for group in groups] == ["Other", "Acme"]
    embed = format_embed(listings)
    assert embed["color"] == FIELDS["software"][2]
    assert embed["timestamp"] == format_embed([listings[1]])["timestamp"]


def test_markdown_in_labels_is_escaped_and_emoji_count_double():
    listings = [job(n, title=t) for n, t in enumerate(["C_D*", "B", "E"])]
    assert "[C\\_D\\*](" in format_embed(listings)["description"]
    assert _discord_length({"title": "💻", "description": "a"}) == 3


def test_season_is_shown_when_there_are_no_terms():
    assert "Summer\n" in format_embed([job(1, season="Summer")])["description"]
