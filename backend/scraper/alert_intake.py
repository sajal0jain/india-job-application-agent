"""Extract posting links from user-provided job alerts without visiting them."""

import re
from email import policy
from email.parser import Parser
from urllib.parse import parse_qs, urlsplit

from bs4 import BeautifulSoup

from backend.analyzer.location import parse

PORTALS = {
    "linkedin.com": ("LinkedIn", re.compile(r"^/(?:comm/)?jobs/view/[^/]+/?$")),
    "naukri.com": ("Naukri", re.compile(r"^/job-listings-[^/]+/?$")),
    "iimjobs.com": ("iimjobs", re.compile(r"^/j/[^/]+/?$")),
    "hirist.tech": ("Hirist", re.compile(r"^/j/[^/]+/?$")),
    "hirist.com": ("Hirist", re.compile(r"^/j/[^/]+/?$")),
    "indeed.com": ("Indeed", re.compile(r"^/viewjob/?$")),
    "indeed.co.in": ("Indeed", re.compile(r"^/viewjob/?$")),
    "foundit.in": ("Foundit", re.compile(r"^/(?:job|seeker/job-details)/[^/]+/?$")),
    "instahyre.com": ("Instahyre", re.compile(r"^/job-[^/]+/?$")),
}
URL = re.compile(r'https://[^\s<>"\]]+')


def portal(url):
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    if parsed.scheme != "https" or not parsed.hostname or parsed.netloc != parsed.hostname:
        return None
    for domain, (label, pattern) in PORTALS.items():
        if parsed.hostname in {domain, f"www.{domain}", f"in.{domain}"} and pattern.fullmatch(parsed.path):
            if label == "Indeed" and not any(re.fullmatch(r"[\da-fA-F]{16}", key)
                                             for key in parse_qs(parsed.query).get("jk", [])):
                return None
            return label
    return None


def employer_link(url):
    if len(url) > 2000 or not URL.fullmatch(url):
        return False
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    return bool(
        parsed.scheme == "https" and parsed.netloc == parsed.hostname
        and re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z]{2,}", parsed.hostname or "")
        and parsed.path.strip("/")
    )


POSTING_PATH = re.compile(r"/(?:comm/)?jobs/view/(?:[^/]+-)?([0-9]+)/?")


_LAYOUT_SUFFIX = r"(?:\s*\((?:remote|hybrid|on[ -]?site)\))?"
_LOCAL = re.compile(
    r"(?:gurugram|gurgaon|(?:new )?delhi(?:[ -]?ncr)?|(?:greater )?noida|ghaziabad|faridabad|haryana|harayana|mumbai|pune|kolkata|hyderabad|chennai)" + _LAYOUT_SUFFIX, re.I,
)
_REMOTE = re.compile(r"(?:remote|worldwide remote|remote worldwide|remote global|work from home)", re.I)


def linkedin_posting_id(url):
    if portal(url) == "LinkedIn":
        match = POSTING_PATH.fullmatch(urlsplit(url).path)
        if match:
            return match[1]
    return None


def _reported_location(line):
    explicit = re.fullmatch(r"(?:job )?location\s*:\s*(.+)", line, re.I)
    value = explicit[1] if explicit else re.split(r"\s+[·•|]\s+", line)[-1]
    if (not 2 <= len(value) <= 140 or "http" in value.lower()
            or value.casefold() in {"unknown", "not listed", "not specified", "multiple locations", "n/a", "tbd"}):
        return ""
    if explicit or _LOCAL.fullmatch(value) or _REMOTE.fullmatch(value):
        return value
    place = parse(value)
    # The general parser can treat free text as a city. Require a recognized
    # country/region and a geographic-looking metadata fragment here.
    if (place.get("country") or place.get("region")) and (
        not place.get("city") or "," in value
    ) and not re.search(r"\b(?:jobs?|alerts?|posted|applicants?)\b", value, re.I):
        return value
    return ""


def reported_location_from_text(text):
    """Use an unambiguous, explicitly labelled location in posting text."""
    candidates = {
        value for line in (text or "").splitlines()
        if re.match(r"(?:job )?location\s*:", line.strip(), re.I)
        if (value := _reported_location(" ".join(line.split())))
    }
    return next(iter(candidates)) if len(candidates) == 1 else ""


def _posting_key(url):
    source = portal(url)
    if source == "LinkedIn":
        return (source, linkedin_posting_id(url) or url)
    return (source, url) if source else None


def _card_locations(soup):
    locations = {}
    conflicts = set()
    for anchor in soup.find_all("a", href=True):
        posting_id = _posting_key(anchor["href"])
        if not posting_id or not anchor.get_text(" ", strip=True):
            continue
        for card in anchor.parents:
            if card.name in {"body", "html", "[document]"}:
                break
            texts = list(card.stripped_strings)
            if len(texts) > 12 or any(
                other_id != posting_id
                for link in card.find_all("a", href=True)
                if (other_id := _posting_key(link["href"]))
            ):
                break
            last_title = list(anchor.stripped_strings)[-1]
            try:
                after_title = texts[texts.index(last_title) + 1:]
            except ValueError:
                continue
            candidates = {
                location for text in after_title[:4]
                if (location := _reported_location(" ".join(text.split())))
            }
            if candidates:
                if len(candidates) == 1:
                    location, = candidates
                    if locations.setdefault(posting_id, location) != location:
                        conflicts.add(posting_id)
                else:
                    conflicts.add(posting_id)
                break
    return {key: value for key, value in locations.items() if key not in conflicts}


def extract_alert(text):
    direct = text.strip()
    if employer_link(direct):
        label = portal(direct)
        if label:
            return [{"url": direct, "title": "", "portal": label}]
        return [{"url": direct, "title": "", "portal": "Employer website", "direct_employer": True}]
    message = Parser(policy=policy.default).parsestr(text)
    body = message.get_body(preferencelist=("html", "plain"))
    if body is not None and any(name in message for name in
                                ("From", "Subject", "MIME-Version", "Content-Type")):
        text = body.get_content()
        if not isinstance(text, str):
            return []
    links = []
    locations = {}
    html = "<" in text
    if html:
        soup = BeautifulSoup(text, "html.parser")
        links = [(a["href"], a.get_text(" ", strip=True)) for a in soup.find_all("a", href=True)]
        locations = _card_locations(soup)
        text = soup.get_text("\n")
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    for index, line in enumerate(lines):
        matches = list(URL.finditer(line))
        for match in matches:
            url = match.group().rstrip(".,)>")
            links.append((url, line[:match.start()].strip(" -|:")))
            if not html and len(matches) == 1 and index + 1 < len(lines):
                key = _posting_key(url)
                if key and (location := reported_location_from_text(lines[index + 1])):
                    locations.setdefault(key, location)
    candidates = {}
    for url, title in links:
        label = portal(url)
        if label and url not in candidates:
            job = {"url": url, "title": title[:350], "portal": label}
            if location := locations.get(_posting_key(url)):
                job["location"] = location
            candidates[url] = job
    return list(candidates.values())[:30]
