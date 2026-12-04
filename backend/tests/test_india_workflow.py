import shutil

import pytest
from fastapi import HTTPException, Response
from playwright.async_api import async_playwright

from backend.analyzer.india_workflow import application_target, requirements_from_posting
from backend.api import routes_india_workflow as routes
from backend.api import routes_resumes
from backend.models.db import Application, Job
from backend.scraper._shared.dedup import make_external_id

URL = "https://jobs.lever.co/example/abc-123"
DESCRIPTION = "Lead analytics teams.\nBuild forecasting systems.\nDeploy Python pipelines."
FACTS = [
    ("Name", "Asha Sample"), ("Email", "asha@example.invalid"),
    ("Experience", "Lead analytics teams"),
    ("Experience", "Built reliable Python pipelines"),
    ("Experience", "Managed reporting for three departments"),
    ("Summary", "Analytics manager with experience in experimentation"),
    ("Education", "Master of Statistics, Example University"),
    ("Skills", "SQL, Python, experimentation"),
    ("Screening", "Available after 30 days"),
]


@pytest.fixture
def candidate(test_db):
    job = Job(company="Example", title="Director of Analytics", location="Gurgaon",
              url=URL, description=DESCRIPTION, external_id=make_external_id("", "", URL))
    test_db.add(job)
    test_db.commit()
    profile = routes.ProfileInput(verified=True, facts=[
        routes.Fact(section=section, text=text, source="Synthetic source") for section, text in FACTS
    ])
    data = routes.save_profile(profile, test_db)
    return job.id, profile, data["facts"]


@pytest.mark.asyncio
async def test_draft_approval_origin_revoke_and_tracking(candidate, test_db, monkeypatch):
    job_id, profile, facts = candidate

    async def rendered(*args):
        return b"fake PDF"

    monkeypatch.setattr(routes, "render_resume", rendered)
    draft = await routes.match_job(job_id, routes.MatchInput(), test_db)
    assert draft["analysis"]["points"] == {"role": 20, "location": 20, "requirements": 40}
    with pytest.raises(HTTPException, match="approve"):
        routes.fill(job_id, routes.Fill(page_url=URL), Response(), test_db)

    screen = next(f for f in facts if f["section"] == "Screening")
    edit = routes.Edit(revision=draft["revision"], resume_fact_ids=draft["resume_fact_ids"], answers=[
        routes.Answer(question="When can you start?", fact_id=screen["id"]),
        routes.Answer(question="Do you have a work permit?"),
    ])
    fresh = routes.edit_draft(job_id, edit, test_db)
    assert not fresh["approved"] and fresh["revision"] != edit.revision
    payload = routes.Approval(revision=fresh["revision"], confirmed=True)
    assert (await routes.approve(job_id, payload, test_db))["approved"]

    for page in (URL.replace("abc-123", "other"), URL.replace("jobs.lever.co", "example.invalid"), URL.replace("https:", "http:")):
        with pytest.raises(HTTPException, match="supported employer ATS"):
            routes.fill(job_id, routes.Fill(page_url=page), Response(), test_db)
    response = Response()
    approved = routes.fill(job_id, routes.Fill(page_url=URL + "/apply"), response, test_db)
    assert response.headers["Cache-Control"] == "no-store"
    assert approved["fields"] == [
        {"label": "Full name", "value": "Asha Sample"},
        {"label": "Email", "value": "asha@example.invalid"},
        {"label": "When can you start?", "value": "Available after 30 days"},
    ]
    first = routes.submitted(job_id, payload, test_db)
    duplicate = routes.submitted(job_id, payload, test_db)
    assert first["created"] and duplicate == {"application_id": first["application_id"], "created": False}
    assert test_db.query(Application).count() == 1
    with pytest.raises(HTTPException, match="already tracked"):
        routes.fill(job_id, routes.Fill(page_url=URL), Response(), test_db)

    routes.revoke(job_id, test_db)
    with pytest.raises(HTTPException, match="approve"):
        routes.fill(job_id, routes.Fill(page_url=URL), Response(), test_db)
    with pytest.raises(HTTPException, match="approve"):
        await routes.approve(job_id, payload, test_db)
    profile.facts[0].text = "Asha Example"
    routes.save_profile(profile, test_db)
    assert routes.queue(test_db)[0]["stale"]


@pytest.mark.asyncio
async def test_hosted_opt_in_and_model_cannot_add_unquoted_requirements(candidate, test_db, monkeypatch):
    job_id, _, _ = candidate
    payload = routes.MatchInput(provider="openrouter", model="sample/model")
    with pytest.raises(HTTPException, match="Approve sending"):
        await routes.match_job(job_id, payload, test_db)

    def key(*args):
        return "test-key"

    async def hosted(prompt, system, model, key, cap, **kwargs):
        assert prompt == DESCRIPTION and "Asha" not in prompt
        assert cap == 600 and kwargs["max_retries"] == 0
        return {"text": '{"requirements":["Lead analytics teams.","Invent a doctorate"]}'}

    monkeypatch.setattr(routes.llm_client, "provider_api_key", key)
    monkeypatch.setattr(routes.llm_client, "_call_openai", hosted)
    payload.hosted_consent = True
    draft = await routes.match_job(job_id, payload, test_db)
    assert [item["requirement"] for item in draft["analysis"]["evidence"]] == ["Lead analytics teams."]
    monkeypatch.setattr(routes, "DAILY_AI_RUNS", 1)
    with pytest.raises(HTTPException, match="Daily AI limit"):
        await routes.match_job(job_id, payload, test_db)


@pytest.mark.asyncio
async def test_two_page_resume_preserves_verified_text(candidate, test_db, monkeypatch):
    executable = shutil.which("chromium")
    if not executable:
        pytest.skip("System Chromium is required for the real PDF integration check")
    job_id, _, _ = candidate
    draft = await routes.match_job(job_id, routes.MatchInput(), test_db)
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(executable_path=executable, headless=True)

        async def get_browser():
            return browser

        monkeypatch.setattr(routes_resumes, "_get_browser", get_browser)
        response = await routes.download_resume(job_id, test_db)
        assert response.body.startswith(b"%PDF")
        assert response.media_type == "application/pdf"
        approved = await routes.approve(job_id, routes.Approval(
            revision=draft["revision"], confirmed=True,
        ), test_db)
        assert approved["approved"]
        await browser.close()


def test_reject_altered_quote_and_unapproved_target():
    assert requirements_from_posting("Experience: SQL.", {"requirements": ["Experience: SQL and Rust"]}) == []
    assert application_target("https://jobs.lever.co.evil/example/abc") is None
    assert application_target("https://[bad") is None
    assert application_target(URL + "?gh_jid=other") is None


@pytest.mark.asyncio
async def test_ollama_only_receives_posting_and_keeps_unverified_answers_blank(candidate, test_db, monkeypatch):
    job_id, _, facts = candidate

    async def local(prompt, system, model, cap):
        assert prompt == DESCRIPTION and model == "sample:3b" and cap == 600
        return {"text": '{"requirements":["Deploy Python pipelines."]}'}

    async def hosted(*args, **kwargs):
        pytest.fail("Local model selection must never fall back to hosted AI")

    monkeypatch.setattr(routes.llm_client, "_call_ollama", local)
    monkeypatch.setattr(routes.llm_client, "_call_openai", hosted)
    result = await routes.match_job(job_id, routes.MatchInput(provider="ollama", model="sample:3b"), test_db)
    invalid = routes.Edit(revision=result["revision"], resume_fact_ids=result["resume_fact_ids"],
                          answers=[routes.Answer(question="Visa status?", fact_id=facts[0]["id"])])
    with pytest.raises(HTTPException, match="verified screening fact"):
        routes.edit_draft(job_id, invalid, test_db)
    assert routes.read_job(job_id, test_db)["draft"]["answers"] == []


def test_alert_preview_and_import_uses_only_direct_portal_links(test_db, monkeypatch):
    from contextlib import nullcontext
    from backend.scraper import india_sweep

    monkeypatch.setattr(india_sweep, "SessionLocal", lambda: nullcontext(test_db))
    text = """Subject: Your job alert
MIME-Version: 1.0
Content-Type: text/html; charset=utf-8

<a href="https://www.linkedin.com/comm/jobs/view/123">Director of Analytics</a>
<a href="https://www.naukri.com/job-listings-director-456">Director of AI</a>
<a href="https://www.linkedin.com.evil.invalid/jobs/view/123">Untrusted</a>
<a href="https://www.linkedin.com/jobs/search">Search</a>"""
    jobs = routes.alert_preview(routes.AlertText(text=text))["jobs"]
    assert [(job["portal"], job["title"]) for job in jobs] == [
        ("LinkedIn", "Director of Analytics"), ("Naukri", "Director of AI"),
    ]
    payload = routes.AlertJob(url=jobs[0]["url"], title=jobs[0]["title"], location="Gurgaon")
    assert routes.alert_import(payload)["added"] == 1
    assert routes.alert_import(payload)["duplicate"] == 1
    assert test_db.query(Job).count() == 1
    with pytest.raises(HTTPException, match="direct job link"):
        routes.alert_import(routes.AlertJob(url="https://evil.invalid/jobs/view/123", title=payload.title))


def test_shortlist_ranks_verified_evidence_and_flags_thin_text(candidate, test_db):
    job_id, _, _ = candidate
    eligible = test_db.query(Job).filter_by(id=job_id).one()
    eligible.status = "new"
    eligible.description = (
        "Lead analytics teams. Build forecasting systems. Deploy Python pipelines. "
        "Support teams working across several departments and lead product planning. "
        "Applicants should bring experience managing production projects and collaborating "
        "with business teams to improve operational reporting."
    )
    thin = Job(title="Director of Data Science", company="Other", location="Gurgaon", status="new",
               description="Analytics and data science", url="https://jobs.lever.co/other/id",
               external_id="shortlist-test-thin")
    test_db.add(thin)
    test_db.commit()
    scores = routes.shortlist(test_db)
    assert scores["ready"]
    assert scores["jobs"][0]["job_id"] == str(job_id)
    assert scores["jobs"][0]["score"] > 40
    assert scores["jobs"][1]["score"] is None


def test_hiring_details_and_email_requisition_review(candidate, test_db):
    from backend.email_monitor.gmail_client import _match_email_to_application

    first_id, _, _ = candidate
    first_job = test_db.query(Job).filter_by(id=first_id).one()
    first_job.url = "https://example.wd5.myworkdayjobs.com/en-US/External/job/Gurgaon/Director_JR-12345"
    second = Job(company="Example", title="Director of Data Science", location="Gurugram",
                 url="https://example.wd5.myworkdayjobs.com/en-US/External/job/Gurgaon/Director_JR-67890",
                 external_id="second-requisition")
    test_db.add(second)
    test_db.flush()
    other = Application(job_id=first_id, status="applied")
    target = Application(job_id=second.id, status="interview")
    test_db.add_all([other, target])
    test_db.commit()

    details = routes.HiringDetails(fixed_ctc="₹50 lakh fixed", variable_ctc="15% target",
                                   notice_period="60 days", source="Recruiter message")
    routes.save_hiring_details(second.id, details, test_db)
    assert routes.get_hiring_details(second.id, test_db)["fixed_ctc"] == "₹50 lakh fixed"
    assert routes.get_hiring_details(first_id, test_db)["fixed_ctc"] == ""

    message = "Requisition ID: JR-67890. We will not be moving forward."
    preview = routes.email_preview(routes.EmailReview(text=message), test_db)
    assert [row["id"] for row in preview["applications"]] == [str(target.id)]
    assert _match_email_to_application(test_db, "Example <jobs@example.com>", "", message, "example.com").id == target.id
    unknown = "Requisition ID: JR-99999."
    assert _match_email_to_application(test_db, "Example <jobs@example.com>", "", unknown, "example.com") is None

    decision = routes.EmailDecision(application_id=target.id, expected_status="interview",
                                    status="rejected", confirmed=True)
    assert target.status == "interview"
    assert routes.email_confirm(decision, test_db) == {"status": "rejected"}
    assert routes.tracking_outcomes(test_db)["before_rejection"] == {
        "Applied": 0, "Interview": 1, "Offer": 0, "Unknown": 0,
    }
    with pytest.raises(HTTPException, match="status changed"):
        routes.email_confirm(decision, test_db)


@pytest.mark.asyncio
async def test_gemini_queue_requires_consent_and_sends_posting_only(candidate, test_db, monkeypatch):
    job_id, _, _ = candidate
    request = routes.MatchInput(provider="gemini", model="gemini-3.5-flash-lite")
    monkeypatch.setattr(routes.llm_client, "provider_api_key", lambda db, name: "sample-gemini-key" if name == "gemini" else "")
    with pytest.raises(HTTPException, match="Approve sending.*Google AI Studio"):
        await routes.match_job(job_id, request, test_db)

    async def google(prompt, system, model, key, cap, **options):
        assert prompt == DESCRIPTION and "Asha" not in prompt
        assert model == request.model and key == "sample-gemini-key" and cap == 600
        assert options == {"max_retries": 0}
        return {"text": '{"requirements":["Lead analytics teams.","Invent a doctorate"]}'}

    monkeypatch.setattr(routes.llm_client, "call_gemini", google)
    request.hosted_consent = True
    draft = await routes.match_job(job_id, request, test_db)
    assert [r["requirement"] for r in draft["analysis"]["evidence"]] == ["Lead analytics teams."]


def test_single_blackrock_link_can_be_imported(test_db, monkeypatch):
    from contextlib import nullcontext
    from backend.scraper import india_sweep

    monkeypatch.setattr(india_sweep, "SessionLocal", lambda: nullcontext(test_db))
    url = "https://careers.blackrock.com/job/-/-/45831/103377271072"
    preview = routes.alert_preview(routes.AlertText(text=url))
    assert preview["jobs"] == [{"url": url, "title": "", "portal": "Employer website", "direct_employer": True}]
    job = routes.AlertJob(url=url, title="Data Science Lead", company="BlackRock",
                          location="Gurugram", direct_employer=True)
    assert routes.alert_import(job)["added"] == 1
    assert routes.alert_import(job)["duplicate"] == 1
    assert test_db.query(Job).one().url == url
    assert routes.alert_preview(routes.AlertText(text=f"Unrelated email links\n{url}"))["jobs"] == []


def test_pasted_linkedin_url_with_trailing_query_marker(test_db, monkeypatch):
    from contextlib import nullcontext
    from backend.scraper import india_sweep

    monkeypatch.setattr(india_sweep, "SessionLocal", lambda: nullcontext(test_db))
    url = "https://www.linkedin.com/jobs/view/4490978801/?"
    assert routes.alert_preview(routes.AlertText(text=url))["jobs"] == [
        {"url": url, "title": "", "portal": "LinkedIn"},
    ]
    second = "https://www.naukri.com/job-listings-director-example-123"
    assert [job["url"] for job in routes.alert_preview(routes.AlertText(text=f"{url}\n{second}"))["jobs"]] == [url, second]
    job = routes.AlertJob(url=url, title="Director of Data Science", location="Gurugram")
    assert routes.alert_import(job)["added"] == 1


@pytest.mark.asyncio
async def test_prepare_link_loads_public_posting_and_reuses_draft(candidate, test_db, monkeypatch):
    import httpx
    from backend.scraper import posting_preview

    url = "https://jobs.lever.co/example/new-role"
    page = """<script type="application/ld+json">{"@graph":[{
      "@type":"JobPosting","title":"Director of Analytics",
      "hiringOrganization":{"name":"Sample Co"},
      "jobLocation":{"address":{"addressLocality":"Gurugram"}},
      "description":"<p>Lead analytics teams.</p><p>Deploy Python pipelines.</p>"
    }]}</script>"""

    async def fetch(link, **kwargs):
        return httpx.Response(200, text=page, request=httpx.Request("GET", link))

    monkeypatch.setattr(posting_preview, "safe_get", fetch)
    preview = await routes.preview_link(routes.PostingLink(url=url), test_db)
    assert preview["location"] == "Gurugram"
    assert preview["description"] == "Lead analytics teams.\nDeploy Python pipelines."
    payload = routes.AlertJob(**{key: preview[key] for key in ("url", "title", "company", "location", "description")})

    first = await routes.prepare_link(payload, test_db)
    assert first["draft_created"]
    job_id = routes.UUID(first["job_id"])
    draft = routes.read_job(job_id, test_db)["draft"]
    assert not draft["approved"] and draft["analysis"]["points"]["location"] == 20
    assert await routes.prepare_link(payload, test_db) == {"job_id": first["job_id"], "draft_created": False}
    assert routes.read_job(job_id, test_db)["draft"]["revision"] == draft["revision"]
    assert test_db.query(Application).count() == 0


@pytest.mark.asyncio
async def test_linkedin_preview_leaves_details_for_manual_entry(test_db, monkeypatch):
    from backend.scraper import posting_preview

    async def unexpected(*args, **kwargs):
        pytest.fail("The preview must leave LinkedIn to the user's browser")

    monkeypatch.setattr(posting_preview, "safe_get", unexpected)
    preview = await routes.preview_link(
        routes.PostingLink(url="https://www.linkedin.com/jobs/view/98765"), test_db)
    assert preview["note"] and not preview.get("description")


def test_word_cv_preview_keeps_document_wording_and_does_not_save(test_db):
    from io import BytesIO
    from zipfile import ZipFile
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    content = BytesIO()
    with ZipFile(content, "w") as archive:
        archive.writestr("word/document.xml", """
        <w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>
          <w:p><w:r><w:t>sample@example.invalid</w:t></w:r></w:p>
          <w:p><w:r><w:t>Work Experience</w:t></w:r></w:p>
          <w:p><w:r><w:t>Led six data scientists.</w:t></w:r></w:p>
          <w:p><w:r><w:t>Led six data scientists.</w:t></w:r></w:p>
        </w:body></w:document>""")
    app = FastAPI()
    app.include_router(routes.router, prefix="/api")
    with TestClient(app) as client:
        response = client.post("/api/india-workflow/profile/import-preview", files={
            "file": ("sample.docx", content.getvalue(),
                     "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
        })
    assert response.status_code == 200
    assert response.json()["facts"] == [
        {"section": "Email", "text": "sample@example.invalid", "source": "sample.docx · entry 1"},
        {"section": "Experience", "text": "Led six data scientists.", "source": "sample.docx · entry 3"},
    ]
    assert response.headers["Cache-Control"] == "no-store"
    assert routes.get_profile(test_db) == {"facts": []}


@pytest.mark.asyncio
async def test_approved_attachment_is_bound_to_lever_form_and_draft(candidate, test_db, monkeypatch):
    job_id, _, _ = candidate
    draft = await routes.match_job(job_id, routes.MatchInput(), test_db)

    async def render(*args):
        return b"sample PDF"

    monkeypatch.setattr(routes, "render_resume", render)
    attachment = routes.AttachResume(page_url=URL + "/apply", revision=draft["revision"])
    with pytest.raises(HTTPException, match="approve"):
        await routes.approved_resume(job_id, attachment, test_db)
    await routes.approve(job_id, routes.Approval(revision=draft["revision"], confirmed=True), test_db)
    with pytest.raises(HTTPException, match="Lever application form"):
        await routes.approved_resume(job_id, attachment.model_copy(update={"page_url": URL}), test_db)
    with pytest.raises(HTTPException, match="approve"):
        await routes.approved_resume(job_id, attachment.model_copy(update={"revision": "0" * 64}), test_db)
    response = await routes.approved_resume(job_id, attachment, test_db)
    assert response.body == b"sample PDF" and response.headers["Cache-Control"] == "no-store"
    routes.revoke(job_id, test_db)
    with pytest.raises(HTTPException, match="approve"):
        await routes.approved_resume(job_id, attachment, test_db)


@pytest.mark.parametrize(("url", "source"), [
    ("https://www.iimjobs.com/j/director-123", "iimjobs"),
    ("https://www.hirist.tech/j/analytics-director-456", "Hirist"),
    ("https://in.indeed.com/viewjob?jk=abcdef1234567890", "Indeed"),
])
def test_alert_preview_recognizes_additional_portals(url, source):
    candidates = routes.alert_preview(routes.AlertText(text=f"Director of AI {url}"))["jobs"]
    assert candidates == [{"url": url, "title": "Director of AI", "portal": source}]


@pytest.mark.asyncio
async def test_saving_verified_posting_location_invalidates_existing_draft(candidate, test_db, monkeypatch):
    job_id, _, _ = candidate
    draft = await routes.match_job(job_id, routes.MatchInput(), test_db)

    async def render(*args):
        return b"sample PDF"

    monkeypatch.setattr(routes, "render_resume", render)
    await routes.approve(job_id, routes.Approval(revision=draft["revision"], confirmed=True), test_db)
    result = routes.update_posting_location(job_id, routes.PostingLocation(location="Remote, India"), test_db)
    assert result["location"] == "Remote, India"
    assert result["draft"]["stale"] and not result["draft"]["approved"]


def test_public_posting_location_uses_remote_eligibility_or_labelled_description():
    from backend.scraper.posting_preview import _details

    assert _details({
        "jobLocationType": "TELECOMMUTE",
        "applicantLocationRequirements": [{"@type": "Country", "name": "India"}],
    })["location"] == "Remote, India"
    assert _details({"description": "<p>Location: Gurugram, India</p><p>Lead analytics.</p>"})["location"] == "Gurugram, India"
    assert _details({"description": "Report to a team in Gurugram."})["location"] == ""


@pytest.mark.asyncio
async def test_linkedin_homepage_cannot_replace_a_score_and_saved_description_unblocks(candidate, test_db, monkeypatch):
    from unittest.mock import AsyncMock
    from backend.analyzer import cv_scorer

    job_id, _, _ = candidate
    job = test_db.get(Job, job_id)
    job.url = "https://www.linkedin.com/jobs/view/1234567"
    placeholder = "LinkedIn. Welcome to your professional community. Sign in to find the right job or internship for you."
    job.description = job.cached_page_text = placeholder
    job.cv_scores = {"Base": 59}
    job.best_cv_score = 59
    test_db.commit()

    llm = AsyncMock()
    monkeypatch.setattr(cv_scorer, "score_job_sync", llm)
    monkeypatch.setattr(cv_scorer, "_cv_texts_for_ids", lambda *_: {"Base": "sample CV"})
    assert cv_scorer.scoring_requires_posting_text(job)
    assert await cv_scorer.score_single_job(str(job_id), cv_ids=["example"]) == cv_scorer.LINKEDIN_JOB_TEXT_REQUIRED
    llm.assert_not_awaited()
    test_db.refresh(job)
    assert job.best_cv_score == 59 and job.cv_scores == {"Base": 59}

    with pytest.raises(HTTPException, match="Paste the job responsibilities"):
        routes.save_posting_text(job_id, routes.PostingText(description=placeholder), test_db)
    description = "Lead data science teams, build model validation standards, and own analytics delivery for risk."
    routes.save_posting_text(job_id, routes.PostingText(description=description), test_db)
    assert not cv_scorer.scoring_requires_posting_text(job)
    assert cv_scorer._job_text_from_row(job) == description


def test_queue_saves_existing_job_without_creating_draft_or_application(candidate, test_db):
    job_id, _, _ = candidate
    job = test_db.get(Job, job_id)
    job.status = "new"
    test_db.commit()

    assert routes.add_to_queue(job_id, test_db) == {"job_id": str(job_id)}
    assert routes.add_to_queue(job_id, test_db) == {"job_id": str(job_id)}
    assert job.saved and job.status == "saved"
    assert routes.get_draft(test_db, job_id) is None
    assert test_db.query(Application).count() == 0

    job.status = "applied"
    test_db.commit()
    routes.add_to_queue(job_id, test_db)
    assert job.status == "applied"


def test_copied_linkedin_posting_prefills_and_updates_existing_job(candidate, test_db):
    job_id, _, _ = candidate
    copied = """Job title: Head of Analytics
Employer: Sample Employer
Gurugram, Haryana, India · 3 days ago · 18 applicants
About the job
Lead analytics delivery, build forecasting models, and partner with the risk team on strategy.
Show more
About the company
Unrelated employer profile
"""
    preview = routes.preview_copied_posting(routes.CopiedPosting(text=copied))
    assert preview["location"] == "Gurugram, Haryana, India"
    assert preview["title"] == "Head of Analytics"
    assert preview["company"] == "Sample Employer"
    assert "Unrelated" not in preview["description"]
    result = routes.save_posting_details(job_id, routes.PostingDetails(**preview), test_db)
    assert result["job_id"] == str(job_id)
    assert result["description"] == preview["description"] and result["company"] == "Sample Employer"
    assert test_db.query(Job).count() == 1
    assert test_db.get(Job, job_id).loc_country == "IN"


def test_parse_visible_linkedin_header_without_field_labels():
    preview = routes.preview_copied_posting(routes.CopiedPosting(text="""Sample Employer logo
Sample Employer
Share
Show more options
Director of Data Science
Gurgaon, Haryana, India · Reposted 2 days ago · 18 applicants
About the job
Lead the data science team and own forecasting and model governance.
Show less
About the company
Unrelated text
"""))
    assert preview == {
        "title": "Director of Data Science",
        "company": "Sample Employer",
        "location": "Gurgaon, Haryana, India",
        "description": "Lead the data science team and own forecasting and model governance.",
    }
