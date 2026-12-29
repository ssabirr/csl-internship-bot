"""Turns internship listings into Discord embeds.

Listings are grouped so a channel isn't flooded with near-identical posts:
  - the same role at one company becomes one post with a link per location
  - a company with several different roles becomes one post listing them all
Nothing is ever left out: every listing keeps its own link.
"""

import re
from datetime import datetime, timezone

# Discord limits.
EMBEDS_PER_MESSAGE = 10
TITLE_MAX_LEN = 256
DESCRIPTION_MAX_LEN = 4096
# Discord allows 6000 characters across all embeds in one message.
MESSAGE_MAX_CHARS = 5800
# Split a grouped post before it gets this long, well inside Discord's limit.
SPLIT_ABOVE_CHARS = 3500

# A company needs this many different roles in one run to share one post.
COMPANY_POST_MIN_ROLES = 3
# Only a safety net: no real listing comes close.
MAX_LOCATION_CHARS = 2000

MARKDOWN_SPECIAL_CHARS = "*_~`|>[]()"

DEFAULT_COLOR = 0x95A5A6
# Label, emoji and side-bar color for each field the sources use.
FIELDS = {
    "software": ("Software", "💻", 0x3498DB),
    "ai/ml/data": ("AI/ML/Data", "🤖", 0x9B59B6),
    "hardware": ("Hardware", "🔧", 0xE67E22),
    "product": ("Product", "📦", 0x2ECC71),
    "quant": ("Quant", "📈", 0xF1C40F),
}
FIELD_ALIASES = {
    "software engineering": "software",
    "data science, ai & machine learning": "ai/ml/data",
    "product management": "product",
}

# The state, however it's written, but not the country, a street, or towns
# named Atlanta or Georgia in other states.
GEORGIA = re.compile(
    r"\bGA\b|(?i:\bAtlanta\b)(?!, (?:Texas\b|(?!GA\b)[A-Z]{2}\b))"
    r"|(?i:\bGeorgia\b(?!, (?:VT|Vermont)\b| (?:St|Street|Ave|Avenue|Rd|Road)\b))"
)
GEORGIA_COUNTRY = re.compile(r"\b(Tbilisi|Batumi|Kutaisi|Gori|Rustavi|Vancouver)\b", re.IGNORECASE)
REMOTE = re.compile(r"\bremote\b", re.IGNORECASE)


def escape_markdown(text, special=MARKDOWN_SPECIAL_CHARS):
    """Escape Discord/Markdown-significant characters in free text."""
    return "".join("\\" + c if c == "\\" or c in special else c for c in str(text))


def truncate(text, limit):
    """Shorten text to at most `limit` characters, marking the cut."""
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def _link(label, url):
    """A clickable link. Brackets and spaces would end it early, so swap them."""
    label = " ".join(str(label).split()).replace("[", "(").replace("]", ")")
    url = str(url).strip()
    for char, code in ((" ", "%20"), ("(", "%28"), (")", "%29")):
        url = url.replace(char, code)
    return f"[{escape_markdown(label, '*_~`|')}]({url})"


def _strings(value):
    """The non-empty strings in a list field, tolerating bad source data."""
    if not isinstance(value, list):
        return []
    return [str(item).strip() for item in value if item is not None and str(item).strip()]


def is_georgia(location):
    return bool(GEORGIA.search(location)) and not GEORGIA_COUNTRY.search(location)


def _is_local(location):
    return bool(is_georgia(location) or REMOTE.search(location))


def _locations(listing):
    """Locations as one line, Georgia and remote first."""
    locations = sorted(_strings(listing.get("locations")), key=lambda loc: not _is_local(loc))
    return truncate(" · ".join(truncate(loc, 80) for loc in locations), MAX_LOCATION_CHARS)


def _badges(listings):
    locations = [loc for listing in listings for loc in _strings(listing.get("locations"))]
    badges = []
    if any(is_georgia(loc) for loc in locations):
        badges.append("📍 **Georgia**")
    if any(REMOTE.search(loc) for loc in locations):
        badges.append("📍 **Remote**")
    return badges


def _field(listing):
    category = str(listing.get("category") or "").strip().lower()
    return FIELDS.get(FIELD_ALIASES.get(category, category))


def _color(listings):
    """Color of the most common field; gray if no field is known."""
    colors = [field[2] for field in map(_field, listings) if field]
    return max(colors, key=colors.count) if colors else DEFAULT_COLOR


def _detail_list(listing):
    """e.g. ["💻 Software", "Summer 2027", "Bachelor's"], without unknowns."""
    field = _field(listing)
    parts = [f"{field[1]} {field[0]}"] if field else []
    # vanshb03 has no terms, only a season such as "Summer".
    terms = _strings(listing.get("terms")) or _strings([listing.get("season")])
    for value in (*terms, *_strings(listing.get("degrees"))):
        if value not in ("N/A", "Incomplete"):
            parts.append(escape_markdown(truncate(value, 40)))
    return list(dict.fromkeys(parts))


def _shared_details(listings):
    """Details that every one of these listings states."""
    first, *others = map(_detail_list, listings)
    return [part for part in first if all(part in other for other in others)]


def _details(listings):
    return " · ".join(_shared_details(listings))


def _company(listing):
    return truncate(str(listing.get("company_name", "")).strip(), 150)


def _normalized(text):
    return " ".join(str(text).lower().split())


def _group_by(listings, field):
    groups = {}
    for listing in listings:
        groups.setdefault(_normalized(listing.get(field, "")), []).append(listing)
    return list(groups.values())


def _join_lines(lines):
    return "\n".join(line for line in lines if line)


def _location_links(listings):
    """One link per opening: in a row, or as a list if their details differ."""
    shared = _shared_details(listings)
    used = {}
    links = []
    differ = False
    for listing in listings:
        label = _locations(listing) or "Apply"
        used[label] = used.get(label, 0) + 1
        if used[label] > 1:
            label = f"{label} #{used[label]}"
        own = [part for part in _detail_list(listing) if part not in shared]
        differ = differ or bool(own)
        links.append(" · ".join([_link(label, listing.get("url", "")), *own]))
    if differ:
        return "".join(f"\n• {link}" for link in links)
    return " " + " · ".join(links)


def _role_block(role):
    """One role inside a company post."""
    title = truncate(str(role[0].get("title", "")).strip(), TITLE_MAX_LEN)
    details = " · ".join(filter(None, [*_badges(role), _details(role)]))
    if len(role) == 1:
        return _join_lines(
            [f"**{_link(title, role[0].get('url', ''))}**", escape_markdown(_locations(role[0])), details]
        )
    return _join_lines([f"**{escape_markdown(title)}**", f"Apply:{_location_links(role)}", details])


def format_embed(listings):
    """One embed for one listing, one role in several places, or one company."""
    roles = _group_by(listings, "title")
    first = listings[0]
    title = truncate(str(first.get("title", "")).strip(), TITLE_MAX_LEN)
    company = f"**{escape_markdown(_company(first))}**"
    embed = {}

    if len(roles) > 1:
        title = truncate(f"{_company(first)} · {len(roles)} new roles", TITLE_MAX_LEN)
        description = "\n\n".join(_role_block(role) for role in roles)
    else:
        if len(listings) == 1:
            embed["url"] = first.get("url", "")
            where = escape_markdown(_locations(first))
            apply = f"**{_link('Apply here', first.get('url', ''))}**"
        else:
            where = ""
            apply = f"**Apply:**{_location_links(listings)}"
        description = _join_lines(
            [company, where, " · ".join(_badges(listings)), _details(listings), apply]
        )

    newest = max(listing["date_posted"] for listing in listings)
    return {
        "title": title,
        **embed,
        "description": truncate(description, DESCRIPTION_MAX_LEN),
        "color": _color(listings),
        "timestamp": datetime.fromtimestamp(newest, tz=timezone.utc).isoformat(),
    }


def _split_to_fit(listings):
    if len(listings) == 1 or len(format_embed(listings)["description"]) <= SPLIT_ABOVE_CHARS:
        return [listings]
    middle = len(listings) // 2
    return _split_to_fit(listings[:middle]) + _split_to_fit(listings[middle:])


def group_listings(listings):
    """Split listings into groups, one embed each, newest group last."""
    groups = []
    for company in _group_by(listings, "company_name"):
        roles = _group_by(company, "title")
        if len(roles) >= COMPANY_POST_MIN_ROLES:
            # Keep each role's listings together, so splitting rarely cuts one.
            groups.extend(_split_to_fit([listing for role in roles for listing in role]))
        else:
            for role in roles:
                groups.extend(_split_to_fit(role))
    return sorted(groups, key=lambda group: max(listing["date_posted"] for listing in group))


def _discord_length(embed):
    # Discord counts UTF-16 units, so most emoji count as two.
    return len((embed["title"] + embed["description"]).encode("utf-16-le", "surrogatepass")) // 2


def pack_messages(groups):
    """Pack groups into messages within Discord's count and size limits."""
    messages = []
    size = 0
    for group in groups:
        length = _discord_length(format_embed(group))
        if not messages or len(messages[-1]) >= EMBEDS_PER_MESSAGE or size + length > MESSAGE_MAX_CHARS:
            messages.append([])
            size = 0
        messages[-1].append(group)
        size += length
    return messages
