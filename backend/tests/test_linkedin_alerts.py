import base64
from contextlib import nullcontext
from email.message import EmailMessage
from unittest.mock import AsyncMock

import httpx
import pytest

from backend.email_monitor import linkedin_alerts as gmail
from backend.models.db import Job
from backend.scraper import india_sweep as discovery


def sample_alert(sender=gmail.SENDER):
    message = EmailMessage()
    message["From"] = f"LinkedIn <{sender}>"
    message["Subject"] = "New jobs from your saved search"
    message.set_content("Your job alert")
    message.add_alternative("""
        <a href="https://www.linkedin.com/comm/jobs/view/director-ai-123/?trackingId=x">Director of AI</a>
        <a href="https://in.linkedin.com/jobs/view/123?trk=y">Director of AI</a>
        <a href="https://www.linkedin.com/jobs/view/456">Marketing Intern</a>
        <a href="https://example.org/jobs/view/789">Director of Analytics</a>
        <a href="https://www.linkedin.com/jobs/search/?currentJobId=890">See all jobs</a>
        """, subtype="html")
    return base64.urlsafe_b64encode(message.as_bytes()).decode().rstrip("=")


def test_alert_only_uses_direct_linkedin_posting_ids():
    jobs = gmail.alert_postings(sample_alert())
    assert [(job["url"], job["title"]) for job in jobs] == [
        ("https://www.linkedin.com/jobs/view/123", "Director of AI"),
        ("https://www.linkedin.com/jobs/view/456", "Marketing Intern"),
    ]
    assert gmail.alert_postings(sample_alert("alerts@example.org")) == []


@pytest.mark.asyncio
async def test_sweep_reads_gmail_and_imports_only_leadership_jobs(test_db, monkeypatch):
    def respond(request):
        assert request.url.host == "www.googleapis.com"
        assert request.method == "GET"
        path = request.url.path
        if path.endswith("/messages"):
            assert request.url.params["q"] == gmail.QUERY
            return httpx.Response(200, json={"messages": [{"id": "example"}]})
        assert path.endswith("/messages/example")
        assert request.url.params["format"] == "raw"
        return httpx.Response(200, json={"raw": sample_alert()})

    client = httpx.AsyncClient
    monkeypatch.setattr(gmail.httpx, "AsyncClient",
                        lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    monkeypatch.setattr(gmail, "_get_access_token", AsyncMock(return_value="sample-token"))
    monkeypatch.setattr(discovery, "SessionLocal", lambda: nullcontext(test_db))
    monkeypatch.setattr(discovery, "employer_boards", lambda: [])
    monkeypatch.setattr(discovery, "portal_credentials", lambda: {})
    monkeypatch.setattr(discovery, "remotive_enabled", lambda: False)
    monkeypatch.setenv("JN_INDIA_LINKEDIN_ALERTS", "1")

    assert discovery.IndiaSweep().configured()
    assert "LinkedIn job alerts" in discovery.IndiaSweep().status()["portals"]
    first, = await discovery.sweep()
    second, = await discovery.sweep()
    assert first["emails"] == 1 and first["received"] == 2 and first["added"] == 1
    assert second["duplicate"] == 1 and second["added"] == 0
    job = test_db.query(Job).one()
    assert job.title == "Director of AI" and job.source == "india_linkedin_alert_review"
    assert job.status == "new" and not job.location


@pytest.mark.asyncio
async def test_unconnected_gmail_gives_setup_message(monkeypatch):
    monkeypatch.setattr(gmail, "_get_access_token", AsyncMock(return_value=""))
    postings, report = await gmail.linkedin_alerts()
    assert postings == []
    assert "Connect or reconnect Gmail" in report["error"]


@pytest.mark.asyncio
@pytest.mark.parametrize("found", [True, False])
async def test_linkedin_only_sweep_filters_by_exact_gmail_label(monkeypatch, found):
    label = "Career/LinkedIn Alerts"
    monkeypatch.setenv("JN_INDIA_LINKEDIN_GMAIL_LABEL", label)
    monkeypatch.setattr(gmail, "_get_access_token", AsyncMock(return_value="sample-token"))
    monkeypatch.setattr(discovery, "employer_boards", lambda: pytest.fail("Employer sweep should not run"))
    queries = []

    def respond(request):
        queries.append(request.url.path)
        if request.url.path.endswith("/labels"):
            return httpx.Response(200, json={"labels": [
                {"name": label if found else label.lower(), "id": "Label_15", "type": "user"},
            ]})
        assert request.url.path.endswith("/messages")
        assert request.url.params["labelIds"] == "Label_15"
        assert request.url.params["q"] == gmail.QUERY
        return httpx.Response(200, json={})

    client = httpx.AsyncClient
    monkeypatch.setattr(gmail.httpx, "AsyncClient",
                        lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    monkeypatch.setattr(discovery, "import_candidates", lambda rows, source: {"added": 0})
    report, = await discovery.sweep(linkedin_only=True)
    assert report["label"] == label and report["emails"] == 0
    assert len(queries) == (2 if found else 1)
    assert ("error" in report) is not found


def test_locations_are_taken_from_each_email_card():
    message = EmailMessage()
    message["From"] = gmail.SENDER
    message.set_content("""
    <html><body><h2>Job alert for India</h2>
    <div><a href="https://www.linkedin.com/jobs/view/123">Director of AI</a>
        <p>Example · Gurugram, Haryana, India (Hybrid)</p></div>
    <div><a href="https://www.linkedin.com/jobs/view/456">Head of Analytics</a>
        <p>Example Two</p><p>India (Remote)</p></div>
    <div><a href="https://www.linkedin.com/jobs/view/789">Director of Data Science</a>
        <p>Example Three</p></div>
    <footer>Jobs in India</footer></body></html>
    """, subtype="html")
    jobs = gmail.alert_postings(base64.urlsafe_b64encode(message.as_bytes()).decode())
    assert [(job["title"], job.get("location")) for job in jobs] == [
        ("Director of AI", "Gurugram, Haryana, India (Hybrid)"),
        ("Head of Analytics", "India (Remote)"),
        ("Director of Data Science", None),
    ]


def test_rescan_backfills_only_missing_linkedin_locations(test_db, monkeypatch):
    monkeypatch.setattr(discovery, "SessionLocal", lambda: nullcontext(test_db))
    posting = {"title": "Director of Analytics", "url": "https://www.linkedin.com/jobs/view/100"}
    discovery.import_candidates([posting], "india_linkedin_alert")
    job = test_db.query(Job).one()
    job.status, job.saved = "saved", True
    test_db.commit()

    posting["location"] = "Gurugram, Haryana, India (Hybrid)"
    result = discovery.import_candidates([posting], "india_linkedin_alert")
    assert result["locations_updated"] == 1 and result["added"] == 0
    assert job.location == posting["location"] and job.arr_hybrid and job.loc_country == "IN"
    assert job.status == "saved" and job.saved and job.source == "india_linkedin_alert"

    posting["location"] = "Delhi, India"
    assert discovery.import_candidates([posting], "india_linkedin_alert")["locations_updated"] == 0
    assert job.location == "Gurugram, Haryana, India (Hybrid)"


@pytest.mark.asyncio
async def test_selected_label_imports_titled_alerts_from_multiple_portals(test_db, monkeypatch):
    alert = EmailMessage()
    alert["From"] = "alerts@example.invalid"
    alert.set_content("""
      <a href="https://www.naukri.com/job-listings-director-of-ai-123">Director of AI</a>
      <a href="https://www.iimjobs.com/j/head-of-analytics-456">Head of Analytics</a>
      <a href="https://example.invalid/job/999">Director of AI</a>
    """, subtype="html")
    raw = base64.urlsafe_b64encode(alert.as_bytes()).decode()

    def respond(request):
        path = request.url.path
        if path.endswith("/labels"):
            return httpx.Response(200, json={"labels": [
                {"name": "Career/Naukri", "id": "Label_7", "type": "user"},
                {"name": "INBOX", "id": "INBOX", "type": "system"},
            ]})
        if path.endswith("/messages"):
            assert request.url.params["labelIds"] == "Label_7"
            assert request.url.params["q"] == "newer_than:14d"
            return httpx.Response(200, json={"messages": [{"id": "naukri-message"}]})
        assert path.endswith("/messages/naukri-message")
        return httpx.Response(200, json={"raw": raw})

    client = httpx.AsyncClient
    monkeypatch.setattr(gmail.httpx, "AsyncClient",
                        lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    monkeypatch.setattr(gmail, "_get_access_token", AsyncMock(return_value="sample-token"))
    monkeypatch.setattr(discovery, "SessionLocal", lambda: nullcontext(test_db))
    assert await gmail.list_gmail_labels() == ["Career/Naukri"]
    report, = await discovery.sweep(label="Career/Naukri")
    assert report["added"] == 2 and report["label"] == "Career/Naukri"
    assert {row["title"] for row in report["jobs"]} == {"Director of AI", "Head of Analytics"}
    assert {job.source for job in test_db.query(Job)} == {"india_gmail_alert_review"}
    report, = await discovery.sweep(label="Career/Naukri")
    assert report["added"] == 0 and report["duplicate"] == 2 and len(report["jobs"]) == 2


@pytest.mark.asyncio
async def test_gmail_scan_reads_up_to_100_messages(monkeypatch):
    def respond(request):
        path = request.url.path
        if path.endswith("/labels"):
            return httpx.Response(200, json={"labels": [
                {"name": "linked_jobs", "id": "Label_1", "type": "user"},
            ]})
        if path.endswith("/messages"):
            assert request.url.params["maxResults"] == "100"
            assert request.url.params["labelIds"] == "Label_1"
            return httpx.Response(200, json={
                "messages": [{"id": str(index)} for index in range(100)],
                "nextPageToken": "older-messages",
            })
        assert 0 <= int(path.rsplit("/", 1)[-1]) < 100
        return httpx.Response(200, json={})

    client = httpx.AsyncClient
    monkeypatch.setattr(gmail.httpx, "AsyncClient",
                        lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    monkeypatch.setattr(gmail, "_get_access_token", AsyncMock(return_value="sample-token"))
    _, report = await gmail.scan_gmail_alerts("linked_jobs")
    assert report["emails"] == 100
    assert report["note"] == "Scanned the latest 100 messages in scope."


def test_extract_locations_across_portals_and_keep_unknown_jobs_unassigned():
    from backend.scraper.alert_intake import extract_alert

    jobs = extract_alert("""
      <div><a href="https://www.naukri.com/job-listings-director-123">Director of AI</a>
        <div>Example • Gurugram, Haryana, India (Hybrid)</div></div>
      <div><a href="https://in.indeed.com/viewjob?jk=abcdef1234567890">Head of Data Science</a>
        <div>Location: Remote, India</div></div>
      <div><a href="https://www.hirist.tech/j/director-456">Director of Analytics</a></div>
    """)
    assert [(job["portal"], job.get("location")) for job in jobs] == [
        ("Naukri", "Gurugram, Haryana, India (Hybrid)"), ("Indeed", "Remote, India"), ("Hirist", None),
    ]
    plain, = extract_alert("Head of AI https://www.iimjobs.com/j/head-of-ai-123\nLocation: Delhi NCR")
    assert plain["location"] == "Delhi NCR"


def test_gmail_rescan_can_backfill_naukri_location(test_db, monkeypatch):
    monkeypatch.setattr(discovery, "SessionLocal", lambda: nullcontext(test_db))
    posting = {"title": "Director of Analytics", "url": "https://www.naukri.com/job-listings-director-000"}
    discovery.import_candidates([posting], "india_gmail_alert")
    posting["location"] = "Delhi, India"
    result = discovery.import_candidates([posting], "india_gmail_alert")
    assert result["added"] == 0 and result["locations_updated"] == 1
    assert test_db.query(Job).one().loc_country == "IN"
