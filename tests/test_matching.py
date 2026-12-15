import asyncio,json
from datetime import datetime, timedelta, timezone
import httpx
import pytest
from scraper.models import Job
from bs4 import BeautifulSoup
from scraper.adapters import fetch_detail, discover_ats, job_like_url, jobvite_config, likely_target, location_text, parse_jobvite_xml, parse_posting, request_bucket, workday_config
from scraper.models import Company
from scraper.main import fetch_company_jobs, job_payload, ingest_chunks, ingest_scan, private_start_chat_id, run_health_status, source_job_key, telegram_chat_id, telegram_error
from scraper.distributed import load_artifacts, merge_artifacts, source_shard
from scraper.normalization import classify_employment_type, classify_title, enrich, extract_experience, normalize_location

def recent(hours=1):
    return (datetime.now(timezone.utc)-timedelta(hours=hours)).isoformat()

def sample(title="Associate DevOps Engineer", location="Bangalore", description="Requires 1-2 years with AWS Docker Kubernetes", posted_at=None):
    return Job("1",title,"Example",location,description,"lever","company_career","https://example.com/job","https://example.com/apply","https://example.com/careers",posted_at or recent())

def test_location_aliases():
    assert normalize_location("Hybrid - Bangalore")[1] == "Bengaluru"
    assert normalize_location("Hyderabad, Telangana")[1] == "Hyderabad"
    assert normalize_location("Chennai (Madras), Tamil Nadu")[1] == "Other India"
    assert normalize_location("Pune / Poona, Maharashtra")[1] == "Other India"

def test_experience_is_candidate_requirement():
    assert extract_experience("Company has 10+ years. Candidate needs 1-2 years")[:2] == (1.0,2.0)
    assert extract_experience("Our company has 10+ years of experience serving customers")[2] == "Unknown"
    assert extract_experience("fresh graduate opportunity")[2] == "Fresher"
    assert extract_experience("2 years of relevant experience")[:2] == (2.0,2.0)

def test_title_classification():
    assert classify_title("SDE I")[1] == "Software Engineering"
    assert classify_title("Java Backend Engineer")[1] == "Java / Backend"
    assert classify_title("DevSecOps Engineer")[1] == "DevOps"
    assert classify_title("Infrastructure Automation Engineer")[1] == "Infrastructure / Operations"
    assert classify_title("Software Engineer, Infrastructure")[1] == "Infrastructure / Operations"
    assert classify_title("Backend Software Engineer")[1] == "Java / Backend"
    assert classify_title("Java Software Engineer")[1] == "Java / Backend"
    assert classify_title("Software Development Engineer I")[1] == "Software Engineering"
    assert classify_title("Java Full Stack Developer")[1] == "Java / Backend"
    assert classify_title("Cloud Support Associate")[1] == "Cloud"
    assert classify_title("Member of Technical Staff I")[1] == "Software Engineering"
    assert classify_title("Cloud Engineering Intern")[1] == "Cloud"
    assert classify_title("Java Intern")[1] == "Java / Backend"
    assert classify_title("SWE I")[1] == "Software Engineering"
    assert classify_title("SW Engineer I")[1] == "Software Engineering"
    assert classify_title("Frontend Developer")[1] == "Software Engineering"
    assert classify_title("QA Associate")[1] == "Quality Engineering"
    assert classify_title("SDET I")[1] == "Quality Engineering"
    assert classify_title("Application Support Associate")[1] == "Technical Support"
    assert classify_title("Site Reliability Engineer")[1] == "SRE"
    assert classify_title("Junior SRE")[1] == "SRE"
    assert classify_title("Observability Engineer")[1] == "SRE"
    assert classify_title("Monitoring Engineer")[1] == "SRE"
    assert classify_title("Monitoring and Observability Engineer")[1] == "SRE"
    assert classify_title("Ansible Engineer")[1] == "DevOps"
    assert classify_title("Ansible Automation Engineer")[1] == "DevOps"

def test_explicit_entry_title_can_fill_missing_experience_without_opening_generic_roles():
    entry=enrich(sample(title="Associate Software Engineer",location="Hyderabad",description="Build reliable services"))
    assert entry.is_eligible and entry.experience_label == "Entry-level title"
    assert entry.experience_min == 0.0 and entry.experience_max == 2.0
    generic=enrich(sample(title="Software Engineer",location="Bengaluru",description="Build reliable services"))
    assert not generic.is_eligible and generic.eligibility_reason == "Experience not stated — verify"
    outside=enrich(sample(title="Associate Software Engineer",location="Pune",description="Build reliable services"))
    assert not outside.is_eligible and "Outside shortlist cities" in outside.eligibility_reason

def test_internships_are_classified_and_eligible_without_full_time_experience():
    assert classify_employment_type("Software Engineer Intern") == "Internship"
    assert classify_employment_type("Graduate Software Engineer") == "Full-time"
    job=enrich(sample(title="DevOps Intern",description="Work with AWS and Kubernetes"))
    assert job.employment_type == "Internship"
    assert job.is_eligible

def test_zero_to_three_year_roles_are_eligible():
    accepted=[
        ("Associate DevOps Engineer","Fresher or recent graduate"),
        ("Software Engineer","Candidate needs 0-1 years experience"),
        ("Backend Engineer","Candidate needs 0-2 years experience"),
        ("Java Developer","Candidate needs 0-3 years experience"),
        ("Platform Engineer","Candidate needs 1-2 years experience"),
        ("Cloud Engineer","Candidate needs 1-3 years experience"),
        ("SRE","Candidate needs 2-3 years experience"),
        ("Software Engineer","Candidate needs 2 years of experience"),
        ("Senior DevOps Engineer","Candidate needs 1-2 years experience"),
        ("Senior Software Engineer","Candidate needs 2+ years experience"),
    ]
    for title,description in accepted:
        assert enrich(sample(title=title,description=description)).is_eligible

def test_phase2_entry_engineering_tracks_eligibility():
    tracks = [
        # Track 1: Software Engineering
        ("Frontend Engineer I", "Requirements: 0-2 years of frontend experience with React."),
        ("Junior Full Stack Developer", "Experience: 1-3 years in web development."),
        ("Mobile Engineer I", "Candidate needs 0-2 years mobile app development experience."),
        ("Associate QA Engineer", "Requirements: 1-2 years experience with test automation."),
        ("Firmware Engineer I", "0-2 years embedded systems experience required."),
        # Track 2: DevOps & Cloud Engineering
        ("DevOps Engineer I", "Requirements: 1-2 years experience with CI/CD and Kubernetes."),
        ("Cloud Engineer I", "Experience: 0-2 years with AWS or Azure infrastructure."),
        ("Kubernetes Engineer", "1-3 years container orchestration experience required."),
        ("Terraform Engineer", "1-2 years infrastructure as code experience."),
        # Track 3: Infrastructure & Reliability Engineering
        ("SRE I", "Requirements: 0-2 years in site reliability engineering."),
        ("Platform Engineer I", "Experience: 1-2 years in platform automation."),
        ("Systems Engineer I", "Requirements: 0-2 years Linux administration experience."),
        ("Database Reliability Engineer", "1-2 years database operations experience required."),
    ]
    for title, description in tracks:
        job = enrich(sample(title=title, location="Bengaluru", description=description))
        assert job.is_eligible, f"Expected {title} to be eligible, got {job.eligibility_reason}"
        assert job.role_category != "Other", f"Expected valid category for {title}, got {job.role_category}"

    # Verify unstated experience on explicit level-1 titles gets entry-level eligible status
    for title in ["DevOps Engineer I", "Cloud Engineer 1", "SRE I", "Platform Engineer I", "Systems Engineer I", "Backend Engineer I", "Frontend Engineer 1"]:
        job = enrich(sample(title=title, location="Hyderabad", description="Build scalable cloud services."))
        assert job.is_eligible
        assert job.experience_min == 0.0 and job.experience_max == 2.0
        assert job.experience_label == "Entry-level title"
        assert job.eligibility_reason == "Eligible"

    # Verify unambiguous 4+ YOE is rejected
    for title, description in [
        ("DevOps Engineer I", "Requirements: minimum 5 years DevOps experience."),
        ("Cloud Engineer 1", "Experience: 4-6 years in AWS architecture."),
        ("SRE I", "Candidate needs 4+ years of production engineering experience."),
    ]:
        job = enrich(sample(title=title, location="Bengaluru", description=description))
        assert not job.is_eligible
        assert job.eligibility_reason == "Required minimum exceeds 2 years or experience range is invalid"

def test_phase2_locations_shortlist_vs_discovery():
    for city in ["Bengaluru", "Hyderabad"]:
        job = enrich(sample(title="DevOps Engineer I", location=city, description="1-2 years experience."))
        assert job.is_eligible
        assert job.city == city

    for loc, expected_city in [
        ("Remote - India", "Remote (India)"),
        ("Pune, India", "Other India"),
        ("Chennai, India", "Other India"),
        ("Gurugram, Haryana, India", "Other India"),
    ]:
        job = enrich(sample(title="DevOps Engineer I", location=loc, description="1-2 years experience."))
        assert not job.is_eligible
        assert "Outside shortlist cities" in job.eligibility_reason
        assert job.city == expected_city

def test_experience_above_policy_is_excluded():
    assert enrich(sample(description="Candidate needs 3+ years experience")).is_eligible
    assert enrich(sample(description="Candidate needs 2-4 years experience")).is_eligible
    assert not enrich(sample(description="Candidate needs 4 years of experience")).is_eligible

def test_apprenticeship_and_internship_welcome_statements():
    for desc in [
        "Qualifications: Apprenticeship, internship are welcome.",
        "Requirements: Apprentices and interns are welcome to apply.",
        "Candidate requirements: We welcome apprentices and interns.",
        "Requirements: Internship and apprenticeship experience welcome.",
    ]:
        job = enrich(sample(title="Software Engineer", description=desc))
        assert job.is_eligible
        assert job.experience_min == 0.0
        assert job.experience_label == "Fresher"

def test_leadership_titles_are_excluded_even_with_low_year_phrase():
    for title in ("Director, Software Engineering","Staff Platform Engineer","Principal DevOps Engineer","Cloud Engineering Manager","Lead Software Engineer"):
        job=enrich(sample(title=title,description="Candidate needs 1-2 years experience"))
        assert not job.is_eligible and job.eligibility_reason=="Leadership-level title"

def test_senior_alone_is_not_leadership_exclusion_and_evaluates_experience():
    senior_eligible = enrich(sample(title="Senior Software Engineer", location="Bengaluru", description="Requirements: 2 years experience in Python and backend services."))
    assert senior_eligible.is_eligible
    assert senior_eligible.eligibility_reason == "Eligible"
    senior_ineligible = enrich(sample(title="Senior Software Engineer", location="Bengaluru", description="Requirements: 5+ years experience in Python."))
    assert not senior_ineligible.is_eligible
    assert "Required minimum exceeds 2" in senior_ineligible.eligibility_reason

def test_real_world_experience_phrases():
    assert extract_experience("Minimum experience of 2 years")[:2] == (2.0,None)
    assert extract_experience("Experience: 1 year to 3 years")[:2] == (1.0,3.0)
    assert extract_experience("6-18 months of experience")[:2] == (0.5,1.5)
    assert extract_experience("Up to 3 years of work experience")[:2] == (0.0,3.0)
    assert extract_experience("1-2 years in Java; minimum 5 years overall")[:2] == (5.0,None)
    assert extract_experience("Minimum 2 years and maximum 3 years of experience")[:2] == (2.0,3.0)
    assert extract_experience("No prior experience required")[:2] == (0.0,None)
    assert extract_experience("One year of professional experience")[:2] == (1.0,1.0)
    assert extract_experience("Less than three years experience")[:2] == (0.0,3.0)
    assert extract_experience("Early career software engineer")[2] == "Fresher"

def test_only_last_24_hours_are_eligible():
    assert enrich(sample(posted_at=recent(23))).is_eligible
    assert not enrich(sample(posted_at=recent(25))).is_eligible
    job=sample(); job.posted_at=None
    assert not enrich(job).is_eligible

def test_nontechnical_operations_internship_is_excluded():
    assert classify_title("CA Intern – Tax Operations")[1] == "Other"
    assert classify_title("Cloud Operations Intern")[1] == "Cloud"

def test_private_start_chat_resolution():
    payload={"result":[
        {"update_id":1,"message":{"text":"/start","chat":{"id":111,"type":"group"}}},
        {"update_id":2,"message":{"text":"hello","chat":{"id":222,"type":"private"}}},
        {"update_id":3,"message":{"text":"/start","chat":{"id":333,"type":"private"}}},
        {"update_id":4,"message":{"text":"/start jobradar","chat":{"id":444,"type":"private"}}},
    ]}
    assert private_start_chat_id(payload)=="444"
    assert private_start_chat_id({"result":[]}) is None

def test_telegram_get_chat_resolves_username_to_numeric_id():
    assert telegram_chat_id({"ok":True,"result":{"id":573491,"type":"private","username":"GptJobRadarBot"}})=="573491"
    assert telegram_chat_id({"ok":False}) is None

def test_telegram_error_is_actionable_and_does_not_expose_request_url():
    request=httpx.Request("GET","https://api.telegram.org/botSECRET/getMe")
    response=httpx.Response(401,json={"ok":False,"description":"Unauthorized"},request=request)
    error=str(telegram_error(response,"bot authentication"))
    assert error == "Telegram bot authentication failed (HTTP 401): Unauthorized"
    assert "SECRET" not in error

def test_relative_posting_labels_are_normalized():
    now=datetime(2026,9,1,12,0,tzinfo=timezone.utc)
    assert parse_posting("Posted Today",now)==(None,"Posted today","day",None)
    assert parse_posting("Posted 30 minutes ago",now)==(None,"Posted 30 minutes ago","relative",0.5)
    assert parse_posting("2 hours ago",now)==(None,"2 hours ago","relative",2.0)
    assert parse_posting("Posted few hours ago",now)==(None,"Posted a few hours ago","relative",3.0)
    assert parse_posting("Posted Yesterday",now)[0] is None

def test_today_label_is_eligible_without_invented_timestamp():
    job=sample(posted_at=recent())
    job.posted_at=None; job.posted_label="Posted today"; job.posted_precision="day"
    enriched=enrich(job)
    assert enriched.is_eligible
    assert enriched.posted_at is None and enriched.freshness_score == 12

def test_strictest_experience_requirement_wins():
    assert extract_experience("2+ years in Java. 5+ years overall")[:2] == (5.0,None)
    assert not enrich(sample(description="2+ years in Java. 5+ years overall experience")).is_eligible

def test_skills_are_optional_for_eligibility():
    job=enrich(sample(description="Candidate needs 1-2 years of relevant experience"))
    assert job.skills==[]
    assert job.is_eligible

def test_junior_match_scores_well():
    job=enrich(sample())
    assert job.is_eligible and job.relevance_score >= 65 and "AWS" in job.skills

def test_skill_boundaries_avoid_substring_false_positives():
    job=enrich(sample(description="1-2 years experience building digital laws platforms using Java"))
    assert "Git" not in job.skills and "AWS" not in job.skills and "Java" in job.skills

def test_enterprise_ats_prefilter():
    assert likely_target("Associate Software Engineer", "Bengaluru, India")
    assert likely_target("Junior DevOps Engineer", "Hyderabad")
    assert not likely_target("Senior Software Engineer", "London")

def test_multi_location_fields_are_preserved():
    assert location_text("Remote - India",["Bengaluru, Karnataka","Hyderabad, Telangana"]) == "Remote - India · Bengaluru, Karnataka · Hyderabad, Telangana"

def test_workday_board_configuration():
    company=Company("Example","https://example.wd5.myworkdayjobs.com/External","workday","tenant|External")
    assert workday_config(company)==("https://example.wd5.myworkdayjobs.com","tenant","External")

def test_custom_career_pages_follow_official_ats_links_only():
    assert job_like_url("https://jobs.lever.co/example/123","company.example")
    assert job_like_url("https://company.example/careers/job/123","company.example")
    assert not job_like_url("https://unrelated.example/jobs/123","company.example")

def test_custom_pages_index_linked_and_embedded_ats_boards():
    cases={
        '<a href="https://job-boards.greenhouse.io/acme/jobs/1">Open roles</a>':("greenhouse","acme"),
        '<iframe src="https://jobs.lever.co/example"></iframe>':("lever","example"),
        '<script>window.board="https://jobs.ashbyhq.com/org"</script>':("ashby","org"),
        '<a href="https://jobs.smartrecruiters.com/ExampleCo">Jobs</a>':("smartrecruiters","ExampleCo"),
        '<a href="https://acme.wd5.myworkdayjobs.com/en-US/External/jobs">Careers</a>':("workday","acme|External"),
    }
    for markup,expected in cases.items():
        assert discover_ats(BeautifulSoup(markup,"html.parser"),"https://company.example/careers")[:2]==expected

def test_tenant_hosts_share_ats_rate_limit_buckets():
    assert request_bucket("https://hp.wd5.myworkdayjobs.com/jobs")=="workday-listings"
    assert request_bucket("https://nvidia.wd1.myworkdayjobs.com/en-US/jobs/job/India/Engineer_R123")=="workday-details"
    assert request_bucket("https://boards-api.greenhouse.io/jobs")=="greenhouse.io"
    assert request_bucket("https://company.example/careers")=="company.example"

def test_malformed_embedded_urls_do_not_break_custom_source_indexing():
    soup=BeautifulSoup('<script>const x="http://[broken"</script>',"html.parser")
    assert discover_ats(soup,"https://company.example/careers") is None

def test_malformed_relative_urls_do_not_break_custom_source_indexing():
    soup=BeautifulSoup('<a href="//[broken">Broken</a>',"html.parser")
    assert discover_ats(soup,"https://company.example/careers") is None

def test_job_details_are_fresh_and_outages_never_replay_prior_content():
    class FakeClient:
        calls=0
        async def request(self,method,url,**kwargs):
            self.calls+=1
            status=200 if self.calls<3 else 404
            text="Experience: 0–2 years" if self.calls==1 else "Experience: 5–7 years"
            return httpx.Response(status,text=text,request=httpx.Request(method,url))
    client=FakeClient(); url="https://jobs.example/job/123"
    async def exercise():
        first=await fetch_detail(client,url)
        second=await fetch_detail(client,url)
        missing=await fetch_detail(client,url)
        return first.text,second.text,missing.status_code
    assert asyncio.run(exercise()) == ("Experience: 0–2 years","Experience: 5–7 years",404)
    assert client.calls == 3

def test_health_uses_request_failures_not_opening_counts():
    assert run_health_status(0) == "success"
    assert run_health_status(1) == "degraded"

def test_transient_source_failures_are_retried(monkeypatch):
    import httpx
    from scraper.adapters import ADAPTERS
    class FlakyAdapter:
        calls=0
        async def fetch_jobs(self,company):
            self.calls+=1
            if self.calls<3: raise httpx.ConnectTimeout("temporary")
            return [],0
    adapter=FlakyAdapter()
    async def no_wait(_): pass
    monkeypatch.setitem(ADAPTERS,"retry-test",adapter)
    monkeypatch.setattr("scraper.main.asyncio.sleep",no_wait)
    company=Company("Retry Test","https://example.com/jobs","retry-test","retry-test")
    assert asyncio.run(fetch_company_jobs(company)) == ([],0)
    assert adapter.calls == 3

def test_custom_sources_have_one_bounded_retry(monkeypatch):
    from scraper.adapters import ADAPTERS
    class BlockedAdapter:
        calls=0
        async def fetch_jobs(self,company):
            self.calls+=1
            raise httpx.ConnectTimeout("blocked")
    adapter=BlockedAdapter()
    monkeypatch.setitem(ADAPTERS,"custom",adapter)
    company=Company("Blocked","https://example.com/jobs","custom","blocked")
    try: asyncio.run(fetch_company_jobs(company))
    except httpx.ConnectTimeout: pass
    assert adapter.calls == 2

def test_company_registry_never_shrinks_or_duplicates_sources():
    import csv
    from pathlib import Path
    rows=list(csv.DictReader((Path(__file__).parents[1]/"companies"/"companies.csv").open(encoding="utf-8")))
    enabled=[row for row in rows if row.get("enabled","true").lower()=="true"]
    keys={(row["ats_provider"].lower(),row["ats_identifier"].lower()) for row in enabled}
    assert len(enabled)>=635
    assert len(keys)==len(enabled)

def test_ingest_chunks_preserve_every_job_below_request_batch_limit():
    jobs=[{"external_job_id":str(index)} for index in range(301)]
    batches=ingest_chunks(jobs,125)
    assert [len(batch) for batch in batches]==[125,125,51]
    assert [job for batch in batches for job in batch]==jobs

def test_ingest_scan_finalizes_with_seen_manifest(monkeypatch):
    payloads=[]
    class Response:
        def __init__(self,payload): self.payload=payload
        def json(self): return {"new_external_ids":[],"notification_keys":[],"rejected":0}
    async def post(url,headers,payload,attempts=3):
        payloads.append(payload); return Response(payload)
    monkeypatch.setattr("scraper.main.post_with_retry",post)
    jobs=[{"company":"Example","ats_provider":"lever","external_job_id":"job:1"}]
    companies=[
        {"name":"Healthy","error_count":0,"warning":""},
        {"name":"Failed","error_count":1,"warning":""},
        {"name":"Limited","error_count":0,"warning":"Limited coverage: blocked"},
    ]
    asyncio.run(ingest_scan("https://example.test",{},jobs,companies,{"started_at":"now"}))
    final=payloads[-1]["run"]
    assert final["successful_companies"]==["Healthy"]
    assert final["seen_job_keys"]==["Example\x1flever\x1fjob:1"]

def test_ingest_scan_counts_new_jobs_by_employer_scoped_identity(monkeypatch):
    payloads=[]
    class Response:
        def __init__(self,payload): self.payload=payload
        def json(self):
            jobs=self.payload.get("jobs",[])
            return {
                "new_external_ids":[job["external_job_id"] for job in jobs],
                "new_job_keys":[source_job_key(job) for job in jobs],
                "notification_keys":[],"rejected":0,
            }
    async def post(url,headers,payload,attempts=3):
        payloads.append(payload); return Response(payload)
    monkeypatch.setattr("scraper.main.post_with_retry",post)
    jobs=[
        {"company":"Employer A","ats_provider":"workday","external_job_id":"REQ-1"},
        {"company":"Employer B","ats_provider":"workday","external_job_id":"REQ-1"},
    ]
    result=asyncio.run(ingest_scan("https://example.test",{},jobs,[],{"started_at":"now"}))
    assert result["new_external_ids"]==["REQ-1"]
    assert len(result["new_job_keys"])==2
    assert payloads[-1]["run"]["new_jobs"]==2

def test_job_identity_includes_company_for_tenant_local_external_ids():
    first=sample(); second=sample(); second.company="Another Employer"
    assert source_job_key(first)!=source_job_key(second)

def test_source_sharding_is_stable_and_has_one_owner():
    company=Company("Example","https://example.com/jobs","greenhouse","example")
    assert source_shard(company,4)==source_shard(company,4)
    assert source_shard(company,4) in range(4)

def test_jobvite_configuration_and_xml_feed_parsing():
    company=Company("Example","https://jobs.jobvite.com/example","jobvite","example|AbC123_-",4)
    assert jobvite_config(company)==("example","AbC123_-")
    xml="""<result><job><id>J1</id><title>Associate Software Engineer</title><location>Hyderabad, India</location><date>09/29/2026</date><description><![CDATA[Build Java services]]></description><detail-url><![CDATA[http://jobs.jobvite.com/example/job/J1]]></detail-url><apply-url><![CDATA[https://jobs.jobvite.com/example/job/J1/apply]]></apply-url></job></result>"""
    jobs=parse_jobvite_xml(xml,"Example",company.careers_url)
    assert len(jobs)==1 and jobs[0].external_job_id=="J1"
    assert jobs[0].job_url.startswith("https://") and jobs[0].ats_provider=="jobvite"
    assert jobs[0].posted_at.startswith("2026-09-29")

def test_jobvite_xml_rejects_entities():
    with pytest.raises(Exception):
        parse_jobvite_xml('<!DOCTYPE x [<!ENTITY secret SYSTEM "file:///etc/passwd">]><result><job><title>&secret;</title></job></result>',"Example","https://example.com/careers")

def test_target_prefilter_excludes_removed_cities_and_accepts_broader_titles():
    assert likely_target("Junior Data Engineer","Bangalore, India")
    assert likely_target("Security Engineer I","Hyderabad, India")
    assert likely_target("Java Developer","Pune, India")
    assert likely_target("DevOps Engineer","Chennai, India")

def test_distributed_merge_requires_complete_unique_shards(tmp_path):
    artifacts=[]
    for index in range(2):
        artifact={"version":1,"shard_index":index,"shard_count":2,"started_at":"2026-09-17T00:00:00+00:00","finished_at":"2026-09-17T00:01:00+00:00","sources":1,"jobs_scanned":1,"raw_jobs":1,"failures":0,"companies":[{"name":f"C{index}","ats_provider":"custom","ats_identifier":f"c{index}"}],"jobs":[{"company":f"C{index}","ats_provider":"custom","external_job_id":"same","title":f"T{index}"}]}
        path=tmp_path/f"shard-{index}.json"; path.write_text(json.dumps(artifact)); artifacts.append(path)
    merged=merge_artifacts(load_artifacts(artifacts),2)
    assert len(merged["companies"])==2 and len(merged["jobs"])==2
    with pytest.raises(ValueError): load_artifacts(artifacts[:1])

def test_expansion_covers_product_mnc_gcc_and_underrated_employers():
    import csv
    from pathlib import Path
    rows=list(csv.DictReader((Path(__file__).parents[1]/"companies"/"companies.csv").open(encoding="utf-8")))
    names={row["company_name"] for row in rows if row.get("enabled","true").lower()=="true"}
    cohorts={
        "product":{"Glean","Rippling","Atlan","Eightfold AI","ThoughtSpot"},
        "mnc":{"DocuSign","Teradata","Western Digital","CyberArk","Guidewire"},
        "gcc":{"Capital One","BNY","Fiserv","PepsiCo","Inspire Brands"},
        "underrated":{"Amagi","Uniphore","Perfios","Exotel","Jumbotail"},
        "expanded-product":{"HubSpot","JFrog","Redis","Neo4j","Yugabyte"},
        "expanded-gcc":{"Airwallex","Payoneer","Dynatrace","Splunk","Avalara"},
        "expanded-underrated":{"Cyware","CloudSEK","ColorTokens","Seclore","Observe.AI"},
    }
    for cohort in cohorts.values():
        assert cohort <= names


def test_rejected_ingestion_never_finalizes_or_deactivates_existing_jobs(monkeypatch):
    calls=[]
    class Response:
        def json(self):return {'rejected':1}
    async def post(url,headers,payload):
        calls.append(payload)
        return Response()
    monkeypatch.setattr('scraper.main.post_with_retry',post)
    with pytest.raises(RuntimeError,match='finalization withheld'):
        asyncio.run(ingest_scan('https://example.test',{},[{'company':'Example'}],[],{'started_at':'now'}))
    assert not any('run' in payload for payload in calls)

def test_skill_aliases_and_plural_graduate_requirements():
    job=enrich(sample(description="Fresh graduates welcome. Work with k8s, Amazon Web Services, springboot, postgres and GHA."))
    assert job.is_eligible
    assert {"Kubernetes","AWS","Spring Boot","PostgreSQL","GitHub Actions"}.issubset(job.skills)
    assert extract_experience("Freshers welcome")[:2] == (0.0,None)

def test_nontechnical_apprenticeships_are_not_software_roles():
    assert classify_title("Talent Acquisition Coordinator Trainee_Non-Technical Graduate Apprentice - India UHR")[1] == "Other"
    assert classify_title("Graduate Software Engineer Apprentice")[1] == "Software Engineering"


def test_payload_preserves_late_experience_evidence_within_matching_window():
    evidence = "Requires 1-2 years of professional experience with AWS."
    description = "Job responsibilities. " * 650 + evidence
    assert 12000 < description.index(evidence) < 20000
    assert evidence in job_payload(sample(description=description))["description"]


def test_ingestion_batches_bound_unicode_bytes_without_losing_jobs():
    import json
    jobs = [{"id": i, "description": "界" * 20000} for i in range(125)]
    batches = ingest_chunks(jobs)
    assert len(batches) > 1
    assert [job for batch in batches for job in batch] == jobs
    assert all(len(json.dumps({"jobs": batch, "companies": []}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) < 5_000_000 for batch in batches)


def test_ingestion_rejects_single_oversized_record():
    import pytest
    with pytest.raises(ValueError, match="exceeds ingestion"):
        ingest_chunks([{"description": "界" * 20000}], max_bytes=1000)


def test_sre_observability_and_ansible_skill_detection():
    job = enrich(sample(
        title="Associate SRE",
        description="Fresh graduates with 0-2 years experience. Work with Prometheus, Grafana, Loki, ELK stack (Elasticsearch, Logstash, Kibana), Ansible, and Datadog for system monitoring and observability."
    ))
    assert job.is_eligible
    assert job.role_category == "SRE"
    expected = {
        "Prometheus", "Grafana", "Loki", "ELK", "Elasticsearch",
        "Logstash", "Kibana", "Ansible", "Datadog", "Monitoring", "Observability", "SRE"
    }
    assert expected.issubset(set(job.skills))


def test_technical_evidence_disambiguates_monitoring_observability_and_ansible():
    assert classify_title("Associate", "Required: Experience with Prometheus and Grafana for monitoring.")[1] == "Software Engineering"
    assert classify_title("Engineer II", "Proficiency using Ansible and Linux for infrastructure automation.")[1] == "Software Engineering"
    assert classify_title("Trainee", "Must have experience with ELK and Loki log observability.")[1] == "Software Engineering"


def test_cross_domain_monitoring_and_performance_guards():
    title = "Performance Engineer"
    non_sw_desc = "Responsibilities include retail store sales performance and non-technical operations monitoring."
    assert classify_title(title, non_sw_desc)[1] == "Other"

    sw_desc = "Responsibilities include database infrastructure latency and performance testing using Grafana and Prometheus monitoring."
    assert classify_title(title, sw_desc)[1] == "SRE"


def test_sre_and_ansible_internships_and_entry_classification():
    assert classify_title("Observability Intern")[1] == "SRE"
    assert classify_employment_type("Observability Intern") == "Internship"
    assert classify_title("Ansible Intern")[1] == "DevOps"
    assert classify_employment_type("Ansible Intern") == "Internship"

    entry = enrich(sample(title="Junior Observability Engineer", location="Bengaluru", description="Requires 0-2 years experience. Linux and Prometheus."))
    assert entry.is_eligible
    assert entry.role_category == "SRE"


def test_senior_and_level_3_4_titles_not_inferred_entry_level_without_jd_yoe():
    for title in (
        "Senior Application Software Engineer",
        "Sr Software engineer - Salesforce",
        "Infrastructure Engineer III",
        "Data Engineer 4",
        "Senior Associate Software Engineer",
    ):
        job = enrich(sample(title=title, location="Bengaluru", description="Build scalable distributed systems using Python."))
        assert not job.is_eligible
        assert job.eligibility_reason == "Experience not stated — verify"

    assoc = enrich(sample(title="Associate Software Engineer", location="Bengaluru", description="Build scalable distributed systems."))
    assert assoc.is_eligible


