"""Read structured job details from a public posting without a browser session."""

import asyncio
import json
import re
from urllib.parse import urlsplit

import httpx
from bs4 import BeautifulSoup

from backend.scraper._shared.bot_wall import is_bot_wall
from backend.scraper._shared.html_text import html_to_text
from backend.scraper._shared.url_safety import UnsafeURLError, safe_get
from backend.scraper.alert_intake import _reported_location, portal, reported_location_from_text


def _text(value, limit):
    return " ".join(value.split())[:limit] if isinstance(value, str) else ""


def _nodes(value):
    if isinstance(value, list):
        for entry in value:
            yield from _nodes(entry)
    elif isinstance(value, dict):
        yield value
        yield from _nodes(value.get("@graph"))


def parse_posting(markup):
    soup = BeautifulSoup(markup[:1_000_000], "html.parser")
    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(tag.string or "")
            for node in _nodes(data):
                kind = node.get("@type")
                if kind == "JobPosting" or isinstance(kind, list) and "JobPosting" in kind:
                    return _details(node)
        except (ValueError, RecursionError):
            continue
    return {}


def _details(node):
    employer = node.get("hiringOrganization")
    places = node.get("jobLocation")
    locations = []
    for place in places if isinstance(places, list) else [places]:
        address = place.get("address") if isinstance(place, dict) else None
        if isinstance(address, dict):
            locations.append(", ".join(filter(None, (
                _text(address.get(key), 150)
                for key in ("addressLocality", "addressRegion", "addressCountry")
            ))))
        elif isinstance(address, str):
            locations.append(_text(address, 150))
    description = node.get("description")
    text = html_to_text(description[:100_000]).strip()[:16000] if isinstance(description, str) else ""
    if str(node.get("jobLocationType") or "").upper() == "TELECOMMUTE":
        areas = node.get("applicantLocationRequirements")
        areas = areas if isinstance(areas, list) else [areas]
        allowed = [_text(area.get("name") if isinstance(area, dict) else area, 150) for area in areas]
        locations = [f"Remote, {place}" for place in allowed if place] or ["Remote"]
    location = "; ".join(dict.fromkeys(filter(None, locations)))[:500] or reported_location_from_text(text)
    return {
        "title": _text(node.get("title"), 360),
        "company": _text(employer.get("name") if isinstance(employer, dict) else employer, 240),
        "location": location,
        "description": text,
    }


def parse_copied_posting(text):
    """Extract visible posting fields from text the applicant copied into the app."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    start = next((index for index, line in enumerate(lines)
                  if line.casefold() in {"about the job", "job description"}), None)
    if start is None:
        return {"description": text.strip()[:16000], "location": reported_location_from_text(text)}
    header = lines[:start]
    body = lines[start + 1:]
    end = next((index for index, line in enumerate(body)
                if line.casefold() in {"show more", "show less", "set alert for similar jobs",
                                       "about the company", "see more jobs"}), len(body))
    fields = {"description": "\n".join(body[:end])[:16000],
              "location": reported_location_from_text("\n".join(header))}
    for field, pattern in (("title", r"(?:job )?title"), ("company", r"company|employer")):
        values = {
            match[1].strip() for line in header
            if (match := re.fullmatch(rf"(?:{pattern})\s*:\s*(.+)", line, re.I))
        }
        if len(values) == 1:
            fields[field] = next(iter(values))[:360 if field == "title" else 240]
    metadata = []
    for index, line in enumerate(header):
        parts = re.split(r"\s+[·•]\s+", line, maxsplit=1)
        if len(parts) == 2 and re.match(r"(?:reposted\s+)?(?:\d+\s+\w+\s+ago|promoted|\d+\s+applicants)", parts[1], re.I):
            if place := _reported_location(parts[0]):
                metadata.append((index, place))
    places = {place for _, place in metadata}
    if len(places) == 1 and not fields["location"]:
        fields["location"] = places.pop()
    if len(metadata) == 1 and "company" not in fields and "title" not in fields:
        # LinkedIn's compact listing header normally puts the company and title
        # immediately before the location/date line, with optional UI controls.
        controls = {"share", "show more options", "company logo", "more actions"}
        names = list(dict.fromkeys(line for line in header[:metadata[0][0]]
                                  if line.casefold() not in controls and not line.casefold().endswith(" logo")))
        if (len(names) == 2
                and all(not re.match(r"https?://|(?:job )?(?:title|location|company|employer)\s*:", line, re.I) for line in names)
                and len(names[0]) <= 240 and len(names[1]) <= 360):
            fields["company"], fields["title"] = names
    return fields


async def preview_posting(url):
    host = urlsplit(url).hostname or ""
    if portal(url) or host == "linkedin.com" or host.endswith(".linkedin.com"):
        return {}, "Open this posting in your browser and paste the missing details."
    try:
        response = await asyncio.wait_for(safe_get(url, timeout=10), timeout=15)
        if response.status_code in {401, 403, 429} or is_bot_wall(response.text):
            return {}, "The site restricted access. Open the posting and paste the missing details."
        response.raise_for_status()
        if response.url.scheme != "https":
            return {}, "Open the posting and paste the missing details."
        details = parse_posting(response.text)
    except UnsafeURLError:
        return {}, "This link could not be read safely. Use a public posting URL."
    except (httpx.HTTPError, TimeoutError):
        return {}, "The posting could not be read. Open it and paste the missing details."
    note = "" if details.get("description") else "No structured description was available. Paste the posting text."
    return details, note
