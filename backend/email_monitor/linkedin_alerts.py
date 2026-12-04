"""Read LinkedIn job alerts through the existing read-only Gmail connection."""

import base64
import os
from email import policy
from email.parser import BytesParser
from email.utils import parseaddr
from urllib.parse import quote

import httpx

from backend.email_monitor.gmail_client import GMAIL_API_BASE, _get_access_token
from backend.scraper.alert_intake import extract_alert, linkedin_posting_id

SENDER = "jobalerts-noreply@linkedin.com"
QUERY = f"newer_than:14d from:{SENDER}"
MAX_MESSAGES = 100
MAX_MESSAGE_BYTES = 750_000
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
        posting_id = linkedin_posting_id(job["url"])
        if posting_id:
            url = f"https://www.linkedin.com/jobs/view/{posting_id}"
            previous = postings.setdefault(url, {**job, "url": url})
            if job.get("location") and not previous.get("location"):
                previous["location"] = job["location"]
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
