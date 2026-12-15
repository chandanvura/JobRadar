import re
import json
from pathlib import Path
from datetime import datetime, timedelta, timezone
from .models import Job
from .requirements import candidate_text
from .experience import analyze_experience, experience_within_policy, RULES
from .posting import posting_current
from .source_ownership import correct_board_owner
from .roles import classify_role, NON_TECHNICAL
from .locations import TARGET_LOCATIONS, SHORTLIST_LOCATIONS, REMOTE_INDIA, OTHER_INDIA, explicit_remote_india, india_discovery_location

INTERNSHIP_ROLE_PATTERNS = {
    "DevOps": r"\bdev\s*ops\b|\bdev\s*sec\s*ops\b|\brelease\b|\bdeployment\b|\bci\s*[/ -]?\s*cd\b|\bkubernetes\b|\bterraform\b|\bansible\b",
    "Cloud": r"\bcloud\b|\baws\b|\bazure\b|\bgcp\b",
    "SRE": r"\bsite reliability\b|\bsre\b|\bproduction engineer\b|\breliability\b|\bobservability\b|\bmonitoring\b",
    "Platform": r"\bplatform\b",
    "Infrastructure / Operations": r"\binfrastructure\b|\blinux\b|\b(?:it|cloud|platform|systems?|network|production) operations\b|\boperations (?:engineering|engineer|infrastructure)\b|\bsysadmin\b|\bdatabase\b",
    "Java / Backend": r"\bjava\b|\bback[ -]?end\b|\bspring\b",
    "Software Engineering": r"\bsoftware\b|\bdeveloper\b|\bengineering\b|\bsde\b|\btechnology\b|\btechnical\b|\bfrontend\b|\bfull[ -]?stack\b|\bmobile\b|\bfirmware\b|\bqa\b|\btest\b",
}
SKILL_RULES=json.loads((Path(__file__).parents[1]/'config/skills.json').read_text())
SKILLS=list(SKILL_RULES)
MAX_JOB_AGE_HOURS = 24
# Kept for workflow compatibility; this caps the required minimum, not the ceiling.
MAX_EXPERIENCE_YEARS = RULES["max_minimum_experience_years"]
TARGET_CITIES = TARGET_LOCATIONS
INDIA_TZ = timezone(timedelta(hours=5, minutes=30))
LEADERSHIP_TITLE = re.compile(r"\b(?:architect|director|head|lead|manager|principal|staff|vice president|vp)\b", re.I)

def normalize_location(value: str):
    low=value.lower(); hybrid=" · Hybrid" if "hybrid" in low else ""
    if not india_discovery_location(value): return value.strip() or "Not specified",None
    if re.search(r"\bbangalore\b|\bbengaluru\b",low): return "Bengaluru"+hybrid,"Bengaluru"
    if re.search(r"\bhyderabad\b",low): return "Hyderabad"+hybrid,"Hyderabad"
    if explicit_remote_india(value): return REMOTE_INDIA,REMOTE_INDIA
    norm = "India" if value.strip().upper() in ("IN", "IND") else value.strip()
    if india_discovery_location(value): return norm,OTHER_INDIA
    return value.strip() or "Not specified",None

def classify_title(title: str, description: str=""):
    clean, category = classify_role(title, description)
    if category != "Other" or NON_TECHNICAL.search(clean):
        return clean, category
    if re.search(r"\b(?:intern|internship|co op|apprentice|apprenticeship)\b", clean):
        for category, pattern in INTERNSHIP_ROLE_PATTERNS.items():
            if re.search(pattern, clean, re.I):
                return clean, category
    return clean, "Other"

def classify_employment_type(title: str, description: str=""):
    """Keep internships out of full-time views without guessing from generic graduate wording."""
    corpus=f"{title}\n{description}"
    if re.search(r"\b(?:intern|internship|co[ -]?op|apprentice|apprenticeship)\b",title,re.I): return "Internship"
    if re.search(r"\b(?:this is an?|join us as an?|seeking an?|hiring an?)\s+(?:[a-z]+\s+){0,3}(?:intern|internship|apprentice|apprenticeship)\b",corpus,re.I): return "Internship"
    return "Full-time"

def extract_experience(text: str):
    analysis = analyze_experience(text)
    return analysis['min'], analysis['max'], analysis['label']

def skill_present(skill: str, corpus: str):
    return bool(re.search(SKILL_RULES.get(skill,rf"(?<![a-z0-9]){re.escape(skill.lower())}(?![a-z0-9])"),corpus,re.I))

def posted_age_hours(posted_at):
    if not posted_at:
        return None
    try:
        posted=datetime.fromisoformat(posted_at.replace("Z","+00:00"))
        if posted.tzinfo is None:
            posted=posted.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc)-posted.astimezone(timezone.utc)).total_seconds()/3600
    except (TypeError,ValueError):
        return None

def enrich(job: Job, company_priority: int=3):
    correct_board_owner(job)
    job.normalized_title,job.role_category=classify_title(job.title,job.description); job.normalized_location,job.city=normalize_location(job.location)
    if job.city == OTHER_INDIA:
        title_low = job.title.lower()
        if re.search(r"\bbangalore\b|\bbengaluru\b", title_low):
            job.city = "Bengaluru"
            job.normalized_location = "Bengaluru"
        elif re.search(r"\bhyderabad\b", title_low):
            job.city = "Hyderabad"
            job.normalized_location = "Hyderabad"
    job.employment_type=classify_employment_type(job.title,job.description)
    job.experience_min,job.experience_max,job.experience_label=extract_experience(job.description)
    corpus=f"{job.title} {candidate_text(job.description)}".lower(); job.skills=[s for s in SKILLS if skill_present(s,corpus)]
    age=posted_age_hours(job.posted_at)
    reported=job.reported_age_hours
    employer_says_today=bool(job.posted_label and re.search(r"\b(?:posted\s+)?today\b",job.posted_label,re.I))
    recent=posting_current(job)
    experience_ok=experience_within_policy(job.experience_min,job.experience_max)
    leadership_title=re.sub(r"\bmember of technical staff\b", "technical contributor", job.title, flags=re.I)
    leadership=bool(LEADERSHIP_TITLE.search(leadership_title))
    senior_title=bool(re.search(r"\b(?:senior|sr\.?|iii|iv|l3|l4|level\s*(?:3|4|iii|iv)|grade\s*(?:3|4))\b|\b(?:engineer|developer|analyst|consultant|specialist|scientist)\s+(?:3|4)\b",job.title,re.I))
    explicit_entry_title=not senior_title and bool(re.search(r"\b(?:associate|junior|graduate|trainee|fresher|new grad(?:uate)?|entry[- ]level|campus hire|university grad(?:uate)?)\b|\b(?:sde|swe|mts|software engineer|software developer|developer|engineer|analyst|qa engineer|qa analyst|sdet|test engineer|support engineer|technical support engineer|devops engineer|cloud engineer|platform engineer|sre|site reliability engineer|infrastructure engineer|systems engineer|backend engineer|frontend engineer|full[ -]?stack engineer|data engineer|ml engineer|machine learning engineer|security engineer|network engineer|observability engineer|monitoring engineer|ansible engineer|consultant)(?:[\s-]+(?:i|1|l1|l-1|level 1|level i|grade 1)\b|1\b|\s+l1\b)",job.title,re.I))
    jd_early_career=bool(re.search(r"\b(?:batch\s*(?:of\s*)?202[4-9]|class\s*of\s*202[4-9]|graduat(?:ing|ion)\s*(?:in\s*)?202[4-9]|freshers?\s*welcome|no\s*(?:prior\s*)?experience\s*required)\b",job.description,re.I))
    if job.experience_min is None and (explicit_entry_title or jd_early_career) and job.experience_label=="Unknown":
        job.experience_min=0.0
        job.experience_max=2.0
        job.experience_label="Entry-level title" if explicit_entry_title else "Fresher"
        experience_ok=True
    if job.city not in SHORTLIST_LOCATIONS: reason="Outside shortlist cities — Bengaluru and Hyderabad only"
    elif leadership: reason="Leadership-level title"
    elif job.role_category=="Other": reason="Role outside target list"
    # removed recent check for internship eligibility
    elif job.employment_type=="Internship": reason="Eligible"
    elif job.experience_label in ("Conditional experience — verify", "Conflicting experience — verify"): reason=job.experience_label
    elif job.experience_min is None and job.experience_max is None: reason="Experience not stated — verify"
    elif not experience_ok: reason="Required minimum exceeds 2 years or experience range is invalid"
    # Treat junior jobs labelled "Posted today" (with no timestamp) as eligible – they satisfy the freshness gate.
    elif employer_says_today: reason="Eligible"
    # ---- NEW LOGIC ---------------------------------------------------------
    # For all non‑internship jobs we enforce the 24‑hour freshness gate.
    #   * If a posting timestamp exists and is older than 24 h → ineligible.
    #   * If no timestamp is available → ineligible (cannot verify freshness).
    #   * Otherwise (timestamp present and recent) we continue with the
    #     remaining eligibility rules.
    elif job.posted_at is not None and not recent:
        reason="Posting date not verified within 24 hours"
    elif job.posted_at is None:
        reason="Posting date not verified within 24 hours"
    # ------------------------------------------------------------------------
    else: reason="Eligible"
    job.is_eligible=reason=="Eligible"; job.eligibility_reason=reason
    effective_age=age if age is not None else reported
    job.freshness_score=12 if employer_says_today else 0 if effective_age is None or effective_age > MAX_JOB_AGE_HOURS else 35 if effective_age<1 else 30 if effective_age<3 else 25 if effective_age<6 else 18 if effective_age<12 else 12
    exp=25 if experience_ok else 0
    title=20 if job.role_category!="Other" else 0; skill=min(10,len(job.skills)*2); priority=min(5,max(1,company_priority))
    signal=re.search(r"actively hiring|immediate join(?:er|ing)?|urgent hiring|multiple (?:openings|positions)|early applicant",corpus,re.I); hiring=5 if signal else 0
    job.hiring_signal=signal.group(0).title() if signal else None; job.relevance_score=min(100,job.freshness_score+exp+title+skill+priority+hiring); job.priority_score=priority
    return job
