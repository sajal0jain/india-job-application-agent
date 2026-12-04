"""Read LinkedIn job alerts through the existing read-only Gmail connection."""

import base64
import os
import re
from email import policy
from email.parser import BytesParser
from email.utils import parseaddr
from urllib.parse import quote, urlsplit

import httpx
from bs4 import BeautifulSoup

from backend.email_monitor.gmail_client import GMAIL_API_BASE, _get_access_token
from backend.analyzer.location import parse
from backend.scraper.alert_intake import extract_alert, portal

SENDER = "jobalerts-noreply@linkedin.com"
QUERY = f"newer_than:14d from:{SENDER}"
MAX_MESSAGES = 100
MAX_MESSAGE_BYTES = 750_000
POSTING_PATH = re.compile(r"/(?:comm/)?jobs/view/(?:[^/]+-)?([0-9]+)/?")


_LAYOUT_SUFFIX = r"(?:\s*\((?:remote|hybrid|on[ -]?site)\))?"
_LOCAL = re.compile(
    r"(?:gurugram|gurgaon|(?:new )?delhi(?:[ -]?ncr)?|(?:greater )?noida|ghaziabad|faridabad)" + _LAYOUT_SUFFIX, re.I,
)
_REMOTE = re.compile(r"(?:remote|worldwide remote|remote worldwide|remote global|work from home)", re.I)


def _posting_id(url):
    if portal(url) == "LinkedIn":
        match = POSTING_PATH.fullmatch(urlsplit(url).path)
        if match:
            return match[1]
    return None


def _reported_location(line):
    explicit = re.fullmatch(r"(?:job )?location\s*:\s*(.+)", line, re.I)
    value = explicit[1] if explicit else re.split(r"\s+[·•|]\s+", line)[-1]
    if not 2 <= len(value) <= 140 or "http" in value.lower():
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


def _card_locations(content):
    soup = BeautifulSoup(content, "html.parser")
    locations = {}
    conflicts = set()
    for anchor in soup.find_all("a", href=True):
        posting_id = _posting_id(anchor["href"])
        if not posting_id or not anchor.get_text(" ", strip=True):
            continue
        for card in anchor.parents:
            if card.name in {"body", "html", "[document]"}:
                break
            texts = list(card.stripped_strings)
            if len(texts) > 12 or any(
                other_id != posting_id
                for link in card.find_all("a", href=True)
                if (other_id := _posting_id(link["href"]))
            ):
                break
            last_title = next(anchor.stripped_strings, "")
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


def alert_postings(raw, *, linkedin_only=True):
    """Use the email's visible job title and keep only direct LinkedIn job IDs."""
    if not isinstance(raw, str) or len(raw) > MAX_MESSAGE_BYTES:
        return []
    message = BytesParser(policy=policy.default).parsebytes(
        base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
    )
    sender = parseaddr(str(message.get("From", "")))[1].casefold()
    if linkedin_only and sender != SENDER:
        return []
    body = message.get_body(preferencelist=("html", "plain"))
    if body is None:
        return []
    content = body.get_content()
    if not isinstance(content, str):
        return []
    locations = _card_locations(content) if body.get_content_type() == "text/html" else {}
    postings = {}
    for job in extract_alert(content):
        if not job["title"]:
            continue
        if job["portal"] != "LinkedIn":
            if not linkedin_only and not job.get("direct_employer"):
                postings.setdefault(job["url"], job)
            continue
        if sender != SENDER:
            continue
        posting_id = _posting_id(job["url"])
        if posting_id:
            url = f"https://www.linkedin.com/jobs/view/{posting_id}"
            location = locations.get(posting_id)
            candidate = {**job, "url": url}
            if location:
                candidate["location"] = location
            postings.setdefault(url, candidate)
    return list(postings.values())


def gmail_label():
    return os.getenv("JN_INDIA_LINKEDIN_GMAIL_LABEL", "").strip()


async def _user_labels(client):
    response = await client.get(f"{GMAIL_API_BASE}/users/me/labels")
    response.raise_for_status()
    return {row["name"]: row["id"] for row in response.json().get("labels", [])
            if row.get("type") == "user" and row.get("name") and row.get("id")}


async def list_gmail_labels():
    token = await _get_access_token()
    if not token:
        raise ValueError("Connect or reconnect Gmail in Settings to list your labels.")
    async with httpx.AsyncClient(timeout=15, headers={"Authorization": f"Bearer {token}"}) as client:
        return sorted(await _user_labels(client), key=str.casefold)


async def linkedin_alerts():
    return await scan_gmail_alerts(gmail_label(), linkedin_only=True)


async def scan_gmail_alerts(label, *, linkedin_only=False):
    """Read recent alert messages. All cross-portal scans require a specific user label."""
    if not label and not linkedin_only:
        return [], {"error": "Choose a Gmail label before scanning."}
    token = await _get_access_token()
    if not token:
        return [], {"error": "Connect or reconnect Gmail in Settings to scan job alerts."}
    postings = []
    report = {"emails": 0, "unreadable_emails": 0}
    async with httpx.AsyncClient(timeout=15, headers={"Authorization": f"Bearer {token}"}) as client:
        base = f"{GMAIL_API_BASE}/users/me/messages"
        params = {"q": QUERY if linkedin_only else "newer_than:14d", "maxResults": MAX_MESSAGES}
        if label:
            label_id = (await _user_labels(client)).get(label)
            if not label_id:
                return [], {**report, "label": label, "error": "Gmail label not found. Check its exact name and the connected account."}
            params["labelIds"] = label_id
            report["label"] = label
        response = await client.get(base, params=params)
        response.raise_for_status()
        page = response.json()
        if page.get("nextPageToken"):
            report["note"] = f"Scanned the latest {MAX_MESSAGES} messages in scope."
        for row in page.get("messages", [])[:MAX_MESSAGES]:
            message_id = quote(row["id"], safe="")
            response = await client.get(f"{base}/{message_id}", params={"format": "raw"})
            if response.status_code == 404:
                continue
            response.raise_for_status()
            report["emails"] += 1
            try:
                postings.extend(alert_postings(response.json().get("raw"), linkedin_only=linkedin_only))
            except (ValueError, LookupError):
                report["unreadable_emails"] += 1
    return postings, report
