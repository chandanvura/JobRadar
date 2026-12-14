from abc import ABC, abstractmethod
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qs, urlencode, urljoin, urlparse
import asyncio, html, json, os, random, re
import httpx
from bs4 import BeautifulSoup
from defusedxml import ElementTree as ET
try:
    from curl_cffi.requests import AsyncSession as CurlAsyncSession
    from curl_cffi.requests.errors import RequestsError as CurlRequestsError
except ImportError:
    CurlAsyncSession = None
    CurlRequestsError = ()
from .models import Company, Job, JobBatch
from .snapshot import SnapshotChanged
from .roles import likely_technical_title
from .locations import explicit_remote_india, india_discovery_location

HEADERS={"User-Agent":"JobRadar/1.2 (+personal job monitor; responsible hourly polling)","Accept":"application/json,text/html;q=0.9"}
_DOMAIN_LIMITERS={}
_DOMAIN_PACING_LOCKS={}
_DOMAIN_LAST_REQUEST={}
_DOMAIN_DELAYS={}
_BLOCK_HTML_TAGS=re.compile(r"<(?:br\b[^>]*|/?(?:p|div|li|ul|ol|tr|h[1-6]|section|article)\b[^>]*)>",re.I)
def clean(value):
    """Strip HTML to normalized plain text while keeping block and list boundaries separate."""
    text=_BLOCK_HTML_TAGS.sub("\n",value or "")
    text=html.unescape(re.sub(r"<[^>]+>"," ",text))
    lines=[re.sub(r"[^\S\n]+"," ",line).strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line)
def client(timeout=20):
    return httpx.AsyncClient(timeout=httpx.Timeout(timeout,connect=min(timeout,8)),follow_redirects=True,headers=HEADERS,limits=httpx.Limits(max_connections=24,max_keepalive_connections=12),transport=httpx.AsyncHTTPTransport(retries=1))

class WorkdayBrowserClient:
    """Browser TLS/JA3 impersonation client for Workday portals protected by Cloudflare."""
    def __init__(self, timeout=20):
        self.timeout = timeout
        self.session = None

    async def __aenter__(self):
        if CurlAsyncSession is not None:
            proxy = os.getenv("JOBRADAR_HTTP_PROXY") or os.getenv("HTTP_PROXY") or os.getenv("HTTPS_PROXY")
            proxies = {"http": proxy, "https": proxy} if proxy else None
            self.session = CurlAsyncSession(impersonate="chrome124", proxies=proxies, timeout=self.timeout)
        else:
            self.session = client(self.timeout)
            await self.session.__aenter__()
        return self

    async def __aexit__(self, *args):
        if self.session is not None:
            if hasattr(self.session, "close"):
                res = self.session.close()
                if asyncio.iscoroutine(res):
                    await res
            elif hasattr(self.session, "__aexit__"):
                await self.session.__aexit__(*args)

    async def request(self, method, url, **kwargs):
        if hasattr(self.session, "request"):
            return await self.session.request(method, url, **kwargs)
        raise RuntimeError("No active Workday session")

def workday_client(timeout=20):
    return WorkdayBrowserClient(timeout=timeout)

def request_bucket(url):
    """Group tenant hosts by ATS family so one provider cannot be flooded."""
    parsed=urlparse(url); host=(parsed.hostname or "").lower()
    if host=="myworkdayjobs.com" or host.endswith(".myworkdayjobs.com"):
        return "workday-listings" if parsed.path.rstrip("/").endswith("/jobs") else "workday-details"
    for family in ("myworkdayjobs.com","greenhouse.io","lever.co","ashbyhq.com","smartrecruiters.com","jobvite.com","turbohire.co"):
        if host==family or host.endswith("."+family): return family
    return host

def _is_workday_url(url):
    host=(urlparse(url).hostname or "").lower()
    return host=="myworkdayjobs.com" or host.endswith(".myworkdayjobs.com")

async def wait_domain_pacing(url):
    """Pace consecutive requests per Workday domain to prevent Cloudflare 429 rate limiting."""
    if not _is_workday_url(url): return
    parsed=urlparse(url); host=(parsed.hostname or "").lower()
    loop=asyncio.get_running_loop(); key=(id(loop),host)
    if key not in _DOMAIN_PACING_LOCKS:
        _DOMAIN_PACING_LOCKS[key]=asyncio.Lock()
        _DOMAIN_LAST_REQUEST[key]=0.0
        is_listing=url.rstrip("/").endswith("/jobs")
        default_delay=float(os.getenv("JOBRADAR_WORKDAY_LISTING_DELAY","0.35") if is_listing else os.getenv("JOBRADAR_WORKDAY_DETAIL_DELAY","0.2"))
        _DOMAIN_DELAYS[key]=default_delay
    async with _DOMAIN_PACING_LOCKS[key]:
        now=loop.time(); delay=_DOMAIN_DELAYS.get(key,0.3)
        last=_DOMAIN_LAST_REQUEST.get(key,0.0); elapsed=now-last
        if elapsed<delay and last>0.0:
            await asyncio.sleep(delay-elapsed)
        _DOMAIN_LAST_REQUEST[key]=loop.time()

def record_domain_rate_limit(url, delay=None):
    if not _is_workday_url(url): return
    parsed=urlparse(url); host=(parsed.hostname or "").lower()
    loop=asyncio.get_running_loop(); key=(id(loop),host)
    current=_DOMAIN_DELAYS.get(key,0.35)
    _DOMAIN_DELAYS[key]=min(5.0,max(current*1.5,float(delay or 2.0)))

def record_domain_success(url):
    if not _is_workday_url(url): return
    parsed=urlparse(url); host=(parsed.hostname or "").lower()
    loop=asyncio.get_running_loop(); key=(id(loop),host)
    if key in _DOMAIN_DELAYS:
        is_listing=url.rstrip("/").endswith("/jobs")
        base=float(os.getenv("JOBRADAR_WORKDAY_LISTING_DELAY","0.35") if is_listing else os.getenv("JOBRADAR_WORKDAY_DETAIL_DELAY","0.2"))
        _DOMAIN_DELAYS[key]=max(base,_DOMAIN_DELAYS[key]*0.95)

def domain_limiter(url):
    """Bound requests per ATS family while allowing unrelated employers to overlap."""
    loop=asyncio.get_running_loop(); bucket=request_bucket(url)
    # Keep each employer bounded without serializing unrelated Workday tenants.
    host=(urlparse(url).hostname or "").lower()
    key=(id(loop),bucket,host if bucket.startswith("workday-") else "")
    if key not in _DOMAIN_LIMITERS:
        if bucket=="workday-listings": setting,default="JOBRADAR_WORKDAY_LISTING_CONCURRENCY","2"
        elif bucket=="workday-details": setting,default="JOBRADAR_WORKDAY_DETAIL_CONCURRENCY","3"
        elif bucket=="jobvite.com": setting,default="JOBRADAR_JOBVITE_CONCURRENCY","1"
        else: setting,default="JOBRADAR_DOMAIN_CONCURRENCY","6"
        _DOMAIN_LIMITERS[key]=asyncio.Semaphore(int(os.getenv(setting,default)))
    return _DOMAIN_LIMITERS[key]

async def request(x,method,url,**kwargs):
    # Only read operations may be replayed: Workday's search is a POST.
    parsed=urlparse(url)
    is_workday=_is_workday_url(url)
    replayable=method.upper() in {"GET","HEAD"} or (
        method.upper()=="POST" and is_workday
        and parsed.path.startswith("/wday/cxs/") and parsed.path.endswith("/jobs"))
    max_attempts=4 if is_workday else (3 if replayable else 1)
    for attempt in range(max_attempts):
        try:
            if is_workday and attempt==0:
                await wait_domain_pacing(url)
            async with domain_limiter(url):
                response=await x.request(method,url,**kwargs)
        except (httpx.TimeoutException, httpx.NetworkError, CurlRequestsError):
            if not replayable or attempt+1>=max_attempts: raise
            await asyncio.sleep(0.5 * 2**attempt)
            continue
        status=response.status_code
        if status==200:
            if is_workday: record_domain_success(url)
            return response
        if not is_workday and status in {403,404,429}:
            return response
        if is_workday and status==429:
            raw_retry=response.headers.get("Retry-After","").strip()
            delay=None
            if raw_retry:
                try: delay=float(raw_retry)
                except ValueError:
                    try:
                        delay=(parsedate_to_datetime(raw_retry)-datetime.now(timezone.utc)).total_seconds()
                    except (ValueError, TypeError, OverflowError):
                        delay=None
            if delay is None or delay<=0 or delay>60:
                delay=min(20.0,(2.0*(2**attempt))+random.uniform(0.2,0.8))  # nosec B311 - non-cryptographic jitter
            else:
                delay=delay+random.uniform(0.1,0.5)  # nosec B311 - non-cryptographic jitter
            record_domain_rate_limit(url,delay)
            if attempt+1>=max_attempts:
                return response
            await response.aclose()
            await asyncio.sleep(delay)
            continue
        if status not in {500,502,503,504,520,521,522,523,524,525} or not replayable or attempt+1>=max_attempts:
            return response
        await response.aclose()
        # Release the provider semaphore while backing off
        await asyncio.sleep(0.5 * 2**attempt)

async def fetch_detail(x,url):
    """Read current employer details; JDs and posting labels can change."""
    return await request(x,"GET",url)

def epoch_ms(value):
    try: return datetime.fromtimestamp(int(value)/1000,tz=timezone.utc).isoformat()
    except (TypeError,ValueError,OSError): return None
def likely_role(title):
    return likely_technical_title(title)

def likely_target(title, location):
    return bool(likely_role(title) and india_discovery_location(location))

def location_text(*values):
    """Flatten ATS primary and secondary locations without guessing a city."""
    found=[]
    def add(value):
        if isinstance(value,str) and value.strip(): found.append(value.strip())
        elif isinstance(value,list):
            for item in value: add(item)
        elif isinstance(value,dict):
            for key in ("name","Name","location","city","region","country","addressLocality"):
                if key in value:
                    raw=value.get(key)
                    add('India' if key=='country' and str(raw).upper() in ('IN','IND') else raw)
    for value in values: add(value)
    return " · ".join(dict.fromkeys(found))

def iso_date(value):
    if not value: return None
    try:
        parsed=datetime.fromisoformat(str(value).replace("Z","+00:00"))
        if parsed.tzinfo is None: parsed=parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc).isoformat()
    except (TypeError,ValueError): return None

def parse_posting(value, now=None):
    """Return exact timestamps separately from employer-reported relative labels.

    "Posted today" must never become "posted just now". Relative labels carry an
    age estimate for policy evaluation while the UI preserves the original label.
    """
    if not value: return None,None,"unknown",None
    raw=clean(str(value)); exact=iso_date(raw)
    if exact:
        precision="day" if re.fullmatch(r"\d{4}-\d{2}-\d{2}",raw) else "exact"
        return exact,None,precision,None
    label=raw.lower()
    if re.search(r"\b(posted\s+)?today\b",label):
        return None,"Posted today","day",None
    match=re.search(r"\b(\d+)\s*(seconds?|secs?|minutes?|mins?|hours?|hrs?)\s+ago\b",label)
    if match:
        amount=int(match.group(1)); unit=match.group(2)
        if unit.startswith(("second","sec")): hours=amount/3600
        elif unit.startswith(("minute","min")): hours=amount/60
        else: hours=float(amount)
        return None,raw,"relative",hours
    if re.search(r"\bfew\s+hours?\s+ago\b",label):
        return None,"Posted a few hours ago","relative",3.0
    return None,raw,"unknown",None

def make_job(*args, posting=None, **kwargs):
    job=Job(*args,**kwargs)
    job.posted_at,job.posted_label,job.posted_precision,job.reported_age_hours=parse_posting(posting)
    return job

class JobSource(ABC):
    @abstractmethod
    async def fetch_jobs(self, company: Company) -> list[Job]: ...

class GreenhouseAdapter(JobSource):
    async def fetch_jobs(self,c):
        async with client() as x:
            response=await request(x,"GET",f"https://boards-api.greenhouse.io/v1/boards/{c.ats_identifier}/jobs",params={"content":"true"}); response.raise_for_status(); data=response.json()
            async def convert(j):
                url=j.get("absolute_url",c.careers_url); posting=None
                location=location_text(j.get("location"),j.get("offices"))
                # The list omits posting dates; the public detail API provides
                # first_published, including boards with JavaScript-only job pages.
                if likely_target(j.get("title",""),location):
                    try:
                        detail=await fetch_detail(x,f"https://boards-api.greenhouse.io/v1/boards/{c.ats_identifier}/jobs/{j['id']}")
                        if detail.status_code==200:
                            posting=detail.json().get("first_published")
                        if not posting:
                            page=await fetch_detail(x,url)
                            if page.status_code==200:
                                item=next(jsonld_objects(BeautifulSoup(page.text,"html.parser")),None)
                                if item: posting=item.get("datePosted")
                    except (httpx.HTTPError,ValueError):
                        pass
                return make_job(str(j["id"]),j["title"],c.name,location,clean(j.get("content","")),"greenhouse","company_career",url,url,c.careers_url,posting=posting)
            jobs=list(await asyncio.gather(*(convert(j) for j in data.get("jobs",[]))))
            return jobs,len(data.get("jobs",[]))

class LeverAdapter(JobSource):
    async def fetch_jobs(self,c):
        parts=c.ats_identifier.split("|")
        slug=parts[-1]
        region="eu." if len(parts)==2 and parts[0]=="eu" else ""
        if not re.fullmatch(r"[\w.-]+",slug) or (len(parts)>1 and not region):
            raise ValueError("Invalid public Lever board identifier")
        async with client() as x:
            response=await request(x,"GET",f"https://api.{region}lever.co/v0/postings/{slug}",params={"mode":"json"})
            if response.status_code == 404:
                return [], 0
            response.raise_for_status(); data=response.json()
        if not isinstance(data,list): raise ValueError("Lever public board returned an unexpected schema")
        identifiers=[j.get('id') for j in data]
        if any(not isinstance(i,str) or not i for i in identifiers) or len(set(identifiers))!=len(data):
            raise ValueError('Lever public board omitted or repeated job identifiers')
        def description(j):
            sections=[j.get('descriptionPlain') or j.get('description','')]
            for section in j.get('lists') or []:
                sections.extend([section.get('text',''),section.get('content','')])
            sections.append(j.get('additionalPlain') or j.get('additional',''))
            return clean(' '.join(sections))
        def location(j):
            categories=j.get('categories') or {}
            secondary=categories.get('allLocations') or []
            values=[categories.get('location',''),*(secondary if isinstance(secondary,list) else [secondary])]
            text=location_text(*values)
            if j.get('workplaceType')=='remote':
                # The employer's structured flag applies to its published locations.
                # A missing country or a different country cannot imply India.
                india=any(isinstance(value,str) and value.strip().casefold()=='india' for value in values)
                text=location_text(text,'Remote - India' if india else 'Remote')
            return text
        jobs=[make_job(str(j["id"]),j["text"],c.name,location(j),description(j),"lever","company_career",j.get("hostedUrl",c.careers_url),j.get("applyUrl") or j.get("hostedUrl",c.careers_url),c.careers_url,posting=epoch_ms(j.get("createdAt"))) for j in data]
        missing=sum(likely_role(job.title) and not job.description for job in jobs)
        warning=f'Limited coverage: {missing} relevant Lever jobs lack full requirements' if missing else None
        return JobBatch(jobs,warning),len(data)

def ashby_description(item):
    # Keep paragraph and list boundaries so a later preferred section cannot
    # turn the required experience on the same flattened line into a preference.
    raw=item.get('descriptionPlain') or item.get('descriptionHtml','')
    raw=re.sub(r'</?(?:p|div|li|ul|ol|h[1-6]|br)\b[^>]*>','\n',raw,flags=re.I)
    return '\n'.join(line for part in raw.splitlines() if (line:=clean(part)))


def ashby_location(item):
    locations=[item.get('location',''),*(item.get('secondaryLocations') or [])]
    text=location_text(*locations)
    countries=[]
    for value in [item,*[v for v in locations if isinstance(v,dict)]]:
        address=value.get('address') or {}
        postal=address.get('postalAddress') or {}
        countries.append(postal.get('addressCountry',''))
    india=any(str(country).strip().casefold() in {'india','in'} for country in countries)
    india=india or any(re.fullmatch(r'India(?:\s*\(Anywhere\))?',str(value.get('location','') if isinstance(value,dict) else value).strip(),re.I) for value in locations)
    remote=(item.get('isRemote') is True and item.get('workplaceType') in (None,'Remote')) or (
        'isRemote' not in item and item.get('workplaceType')=='Remote')
    return location_text(text,'Remote - India') if remote and india else text


class AshbyAdapter(JobSource):
    async def fetch_jobs(self,c):
        async with client() as x:
            response=await request(x,"GET",f"https://api.ashbyhq.com/posting-api/job-board/{c.ats_identifier}"); response.raise_for_status(); data=response.json()
        if (not isinstance(data,dict) or not isinstance(data.get('jobs'),list)
                or any(not isinstance(row,dict) for row in data['jobs'])):
            raise ValueError('Ashby public board returned an unexpected schema')
        listed=[j for j in data['jobs'] if j.get("isListed",True)]
        identifiers=[j.get('id') or j.get('jobUrl') for j in listed]
        if any(not isinstance(i,str) or not i for i in identifiers) or len(set(identifiers))!=len(identifiers):
            raise ValueError('Ashby public board omitted or repeated job identifiers')
        jobs=[make_job(str(j.get("id") or j["jobUrl"]),j["title"],c.name,ashby_location(j),ashby_description(j),"ashby","company_career",j.get("jobUrl",c.careers_url),j.get("applyUrl") or j.get("jobUrl",c.careers_url),c.careers_url,posting=j.get("publishedAt")) for j in listed]
        missing=sum(likely_role(job.title) and not job.description for job in jobs)
        warning=f'Limited coverage: {missing} relevant Ashby jobs lack full requirements' if missing else None
        return JobBatch(jobs,warning),len(listed)

def amazon_location(item):
    locations=[item.get("location"),item.get("normalized_location")]
    for value in item.get("locations") or []:
        if isinstance(value,str):
            try: value=json.loads(value)
            except (ValueError,TypeError): continue
        if isinstance(value,dict):
            locations.extend([value.get("location"),value.get("normalizedLocation"),value.get("city")])
    return location_text(*locations)

class AmazonCareerAdapter(JobSource):
    """Read the employer's public search feed, scoped to our target cities."""
    async def fetch_jobs(self,c):
        found={}
        async with client(timeout=45) as x:
            for city in ("Bengaluru","Hyderabad"):
                offset=0; seen=set()
                while offset<2000:
                    response=await request(x,"GET","https://www.amazon.jobs/en/search.json",
                        params={"country":"IND","city":city,"result_limit":100,"offset":offset,"sort":"recent"},
                        headers={"Accept-Encoding":"gzip, deflate"})
                    response.raise_for_status(); data=response.json()
                    if data.get("error") or not isinstance(data.get("jobs"),list):
                        raise ValueError("Amazon public search returned an unexpected schema")
                    batch=data["jobs"]
                    if not batch: break
                    ids={str(j.get("id_icims") or j.get("id") or j.get("job_path")) for j in batch}
                    if ids & seen: raise ValueError("Amazon public search pagination repeated jobs")
                    seen.update(ids)
                    for item in batch:
                        external=str(item.get("id_icims") or item.get("id") or item.get("job_path"))
                        found[external]=item
                    offset+=len(batch)
                    if offset>=int(data.get("hits",offset)) or len(batch)<100: break
                else:
                    raise ValueError("Amazon target-city search exceeded the bounded scan; narrow the query")
        jobs=[]
        for external,item in found.items():
            location=amazon_location(item)
            if not likely_target(item.get("title",""),location): continue
            path=item.get("job_path") or ""
            if not path.startswith("/en/jobs/"): continue
            url=urljoin("https://www.amazon.jobs",path)
            description=" ".join(clean(item.get(k,"")) for k in ("description","basic_qualifications","preferred_qualifications"))
            posting=None
            try: posting=datetime.strptime(clean(item.get("posted_date","")),"%B %d, %Y").date().isoformat()
            except ValueError: pass
            jobs.append(make_job(external,item.get("title",""),c.name,location,description,"amazon","company_career",url,url,c.careers_url,posting=posting))
        return jobs,len(found)

class SmartRecruitersAdapter(JobSource):
    async def fetch_jobs(self,c):
        base=f"https://api.smartrecruiters.com/v1/companies/{c.ats_identifier}/postings"
        async with client() as x:
            content=[]; offset=0
            while offset<1000:
                response=await request(x,"GET",base,params={"limit":100,"offset":offset}); response.raise_for_status(); data=response.json()
                batch=data.get("content",[]); content.extend(batch)
                if len(batch)<100: break
                offset+=100
            semaphore=asyncio.Semaphore(8)
            async def convert(item):
                item_location=item.get("location") or {}
                location_hint=", ".join(str(item_location.get(k,"")) for k in ("city","region","country") if item_location.get(k))
                if not likely_target(item.get("name",""),location_hint): return None
                async with semaphore: detail_response=await fetch_detail(x,f"{base}/{item['id']}")
                if detail_response.status_code != 200: return None
                detail=detail_response.json(); sections=detail.get("jobAd",{}).get("sections",{})
                description=" ".join(clean((sections.get(k) or {}).get("text","")) for k in ("jobDescription","qualifications","additionalInformation"))
                location=", ".join(x for x in ((detail.get("location") or {}).get("city"),(detail.get("location") or {}).get("region"),(detail.get("location") or {}).get("country")) if x)
                public_url=f"https://jobs.smartrecruiters.com/{c.ats_identifier}/{item['id']}"
                return make_job(str(item["id"]),item.get("name",""),c.name,location,description,"smartrecruiters","company_career",public_url,detail.get("applyUrl") or public_url,c.careers_url,posting=item.get("releasedDate") or detail.get("releasedDate"))
            converted=await asyncio.gather(*(convert(item) for item in content))
            jobs=[job for job in converted if job]
        return jobs,len(content)

def workday_config(c):
    parsed=urlparse(c.careers_url)
    parts=[p for p in parsed.path.split("/") if p and not re.fullmatch(r"[a-z]{2}(?:-[A-Z]{2})?",p)]
    configured=[p.strip() for p in c.ats_identifier.split("|") if p.strip()]
    tenant=configured[0] if configured else parsed.hostname.split(".")[0]
    site=configured[1] if len(configured)>1 else (parts[0] if parts else "")
    if not parsed.hostname or not tenant or not site: raise ValueError("Workday requires a board URL and tenant|site identifier")
    return f"https://{parsed.hostname}",tenant,site

def _workday_facet_nodes(nodes, max_depth=10):
    """Walk employer-published nested Workday facets without guessing location IDs."""
    seen=set()
    def visit(value, depth):
        if depth>max_depth or not isinstance(value,(dict,list,tuple)):
            return
        identity=id(value)
        if identity in seen:
            return
        seen.add(identity)
        if isinstance(value,(list,tuple)):
            for child in value:
                yield from visit(child,depth+1)
            return
        if "facetParameter" in value:
            yield value
        for key in ("values","facetValues","children"):
            if key in value:
                yield from visit(value[key],depth+1)
    yield from visit(nodes,0)


def _workday_facet_values(node):
    """Return direct employer-published values; nested facets are visited separately."""
    for key in ("values","facetValues"):
        values=node.get(key)
        if isinstance(values,(list,tuple)):
            for value in values:
                if isinstance(value,dict):
                    yield value


def workday_country_facets(nodes,country):
    """Prefer an exact employer-published country facet over location suffixes."""
    countries={}; locations=[]
    if not isinstance(country,str) or not country.strip():
        return {}
    for node in _workday_facet_nodes(nodes):
        parameter=str(node.get("facetParameter") or "")
        is_country_param=(re.sub(r"[^a-z]","",parameter.lower()).endswith("country")
                          or any(str(value.get("descriptor") or "").casefold()==country.casefold() for value in _workday_facet_values(node)))
        if is_country_param:
            ids=countries.setdefault(parameter,[])
            for value in _workday_facet_values(node):
                if str(value.get("descriptor") or "").casefold()==country.casefold() and value.get("id"):
                    if value["id"] not in ids:
                        ids.append(value["id"])
            if not ids:
                countries.pop(parameter,None)
        if (parameter=="locations"
                or any(re.search(r",\s*"+re.escape(country)+r"$",str(value.get("descriptor") or ""),re.I) for value in _workday_facet_values(node))):
            for value in _workday_facet_values(node):
                if value.get("id") and re.search(r",\s*"+re.escape(country)+r"$",str(value.get("descriptor") or ""),re.I):
                    if value["id"] not in locations:
                        locations.append(value["id"])
    return countries or ({"locations":locations} if locations else {})


def workday_city_facets(nodes):
    """Use only employer-published location IDs; never search guessed city strings."""
    country=workday_country_facets(nodes,"India")
    if country:
        return country
    found={}
    for node in _workday_facet_nodes(nodes):
        param=str(node.get("facetParameter") or "")
        if not param: continue
        for value in _workday_facet_values(node):
            if value.get("id") and india_discovery_location(str(value.get("descriptor") or "")):
                ids=found.setdefault(param,[])
                if value["id"] not in ids:
                    ids.append(value["id"])
    return found if found else {}


WORKDAY_DETAIL_LIMIT = 200
WORKDAY_DETAIL_BUDGET_SECONDS = 240


class WorkdayAdapter(JobSource):
    def __init__(self, complete=False, all_details=False):
        if all_details and not complete:
            raise ValueError('All Workday details require complete pagination')
        self.complete=complete
        self.all_details=all_details

    async def fetch_jobs(self,c):
        origin,tenant,site=workday_config(c); api=f"{origin}/wday/cxs/{tenant}/{site}"
        async with workday_client() as x:
            postings=[]; offset=0; facets={}; expected=None; identifiers=set(); advertised=None; duplicate_paths=False
            bound=2000
            partition_first=None
            country=c.ats_identifier.split("|")[2] if len(c.ats_identifier.split("|"))>2 else None
            if country:
                response=await request(x,"POST",f"{api}/jobs",json={"appliedFacets":{},"limit":20,"offset":0,"searchText":""})
                if response.status_code == 429:
                    warning = f"Upstream rate limit: Workday rate limited requests for {tenant}"
                    return JobBatch([], coverage_warning=warning), 0
                response.raise_for_status()
                facets=workday_country_facets(response.json().get("facets",[]),country)
                if not facets and country.casefold() == "india":
                    facets=workday_city_facets(response.json().get("facets",[]))
                if not facets: raise ValueError("Workday does not expose the configured country locations")
            if self.complete and tenant=='maersk' and site=='Maersk_Careers' and not country:
                from .workday_partitions import category_postings
                initial=await request(x,'POST',f'{api}/jobs',json={'appliedFacets':{},'limit':20,'offset':0,'searchText':''})
                initial.raise_for_status();initial_page=initial.json()
                postings,expected=await category_postings(x,api,initial_page,request)
                partition_first=[item.get('externalPath') for item in initial_page.get('jobPostings',[])]
                offset=bound
            while offset < bound:
                response=await request(x,"POST",f"{api}/jobs",json={"appliedFacets":facets,"limit":20,"offset":offset,"searchText":""})
                if response.status_code == 429:
                    if not self.complete and postings: break
                    warning = f"Upstream rate limit: Workday rate limited requests for {tenant}"
                    return JobBatch([], coverage_warning=warning), 0
                response.raise_for_status(); page=response.json()
                batch=page.get("jobPostings",[])
                if offset==0 and not facets and not self.complete:
                    published=workday_city_facets(page.get("facets",[]))
                    if published:
                        facets=published
                        continue
                if offset==0: advertised=page.get("total")
                if not self.complete:
                    paths=[item.get("externalPath", "") for item in batch]
                    duplicate_paths=duplicate_paths or len(set(paths))!=len(paths) or bool(identifiers.intersection(paths))
                    for item,path in zip(batch,paths):
                        if not path or path not in identifiers:
                            postings.append(item)
                        if path:
                            identifiers.add(path)
                if self.complete:
                    total=page.get("total")
                    if not isinstance(total,int) or isinstance(total,bool) or total<0 or total>bound:
                        raise ValueError("Workday complete listing exceeds its bound or omits its total")
                    if expected is None: expected=total
                    paths=[item.get("externalPath","") for item in batch]
                    if offset and total not in (0,expected):
                        raise SnapshotChanged(f"Workday complete pagination total changed: {expected} -> {total}")
                    if offset and len(batch)==min(20,max(0,expected-offset)) and len(set(paths))==len(paths) and all(path.startswith('/job/') for path in paths) and identifiers.intersection(paths):
                        raise SnapshotChanged('Workday complete pagination shifted across valid pages')
                    if (len(batch)==min(20,max(0,expected-offset))
                            and all(isinstance(path,str) and path.startswith('/job/') for path in paths)
                            and len(set(paths))!=len(paths)):
                        raise SnapshotChanged(f'Workday complete pagination repeated IDs within page: offset={offset}')
                    if ((offset and total not in (0,expected)) or (not offset and total!=expected)
                            or len(batch)!=min(20,max(0,expected-offset))
                            or any(not path.startswith("/job/") for path in paths)
                            or len(set(paths))!=len(paths) or identifiers.intersection(paths)):
                        raise ValueError(f"Workday complete pagination changed, repeated or omitted records: offset={offset}, total={total}, expected={expected}, rows={len(batch)}, first_path={paths[0] if paths else None}")
                    identifiers.update(paths)
                    postings.extend(batch)
                if self.complete and len(postings)==expected:break
                if not self.complete and isinstance(advertised,int) and offset+len(batch)>=advertised:break
                if len(batch)<20: break
                offset+=20
            if self.complete:
                if len(postings)!=expected:
                    raise ValueError("Workday listing does not match its complete count")
                # Workday returns total=0 on later pages to omit recounting.
                # Verify the first page again after collecting the entire list.
                check=await request(x,"POST",f"{api}/jobs",json={"appliedFacets":facets,"limit":20,"offset":0,"searchText":""})
                if check.status_code != 429:
                    check.raise_for_status(); snapshot=check.json()
                    if (snapshot.get("total")!=expected or [item.get("externalPath") for item in snapshot.get("jobPostings",[])]
                            !=(partition_first if partition_first is not None else [item.get("externalPath") for item in postings[:20]])):
                        raise SnapshotChanged("Workday complete listing changed during final verification")
            detail_concurrency=int(os.getenv("JOBRADAR_WORKDAY_DETAIL_CONCURRENCY","3"))
            semaphore=asyncio.Semaphore(detail_concurrency); missing=[]; detail_requests=0; skipped_details=0; timed_out_details=0
            async def convert(item):
                nonlocal detail_requests,skipped_details
                # Complete mode reads relevant titles even if listing locations hide
                # secondary offices; actual detail fields alone establish the city.
                relevant=likely_role(item.get("title","")) if self.complete or facets else likely_target(item.get("title",""),item.get("locationsText",""))
                if not country and not relevant and not self.all_details: return None
                # Employer-published age >=2 days is certainly outside the 24-hour
                # window. Keep today, yesterday, one-day and unknown ages; complete
                # inventory adapters still collect every required detail.
                old=re.fullmatch(r"(?:Posted\s+)?(\d+)\+?\s+Days?\s+Ago",str(item.get("postedOn","")).strip(),re.I)
                if not self.complete and old and int(old.group(1))>=2: return None
                path=item.get("externalPath")
                if not path: return None
                if not self.complete and detail_requests>=WORKDAY_DETAIL_LIMIT:
                    skipped_details+=1
                    return None
                detail_requests+=1
                async with semaphore:
                    detail_response=(await request(x,'GET',f"{api}{path}") if self.all_details
                                     else await fetch_detail(x,f"{api}{path}"))
                if detail_response.status_code in (404,410):
                    if self.complete: missing.append(path)
                    return None
                if detail_response.status_code == 429:
                    if self.complete: missing.append(path)
                    skipped_details += 1
                    return None
                if self.complete: detail_response.raise_for_status()
                elif detail_response.status_code != 200: return None
                info=detail_response.json().get("jobPostingInfo",{})
                if self.complete and (not info.get("jobDescription") or not info.get("title")):
                    raise ValueError("Workday complete detail omitted its full description or title")
                if self.all_details and info.get('title')!=item.get('title'):
                    raise SnapshotChanged('Workday listed title changed during full detail collection')
                public_url=urljoin(origin,f"/{site}{path}")
                posting=item.get("postedOn") or info.get("startDate")
                location=location_text(info.get("location"),info.get("additionalLocations"),item.get("locationsText"))
                return make_job(str(info.get("jobReqId") or info.get("jobPostingId") or path),info.get("title") or item.get("title",""),c.name,location,clean(info.get("jobDescription","")),"workday","company_career",public_url,info.get("externalUrl") or public_url,c.careers_url,posting=posting)
            if self.complete:
                converted=await asyncio.gather(*(convert(item) for item in postings))
            else:
                tasks=[asyncio.create_task(convert(item)) for item in postings]
                converted=[]
                if tasks:
                    try:
                        done,pending=await asyncio.wait(tasks,timeout=WORKDAY_DETAIL_BUDGET_SECONDS,return_when=asyncio.FIRST_EXCEPTION)
                    finally:
                        for task in tasks:
                            if not task.done():task.cancel()
                        await asyncio.gather(*tasks,return_exceptions=True)
                    timed_out_details=len(pending)
                    # Preserve completed results in employer listing order. A bad
                    # response still fails; a budget limit is explicitly partial.
                    converted=[task.result() for task in tasks if task in done]
            jobs=[job for job in converted if job]
            if self.all_details:
                if len({job.external_job_id for job in jobs})!=len(jobs):
                    raise ValueError('Workday full public details repeat an external job ID')
                if not missing and len(jobs)!=expected:
                    raise ValueError('Workday full public details do not match the advertised total')
                final=await request(x,'POST',f"{api}/jobs",json={"appliedFacets":facets,"limit":20,"offset":0,"searchText":""})
                final.raise_for_status();snapshot=final.json()
                fields=('externalPath','title','locationsText','postedOn')
                signature=lambda rows:[{field:row.get(field) for field in fields} for row in rows]
                if snapshot.get('total')!=expected or signature(snapshot.get('jobPostings',[]))!=signature(postings[:20]):
                    raise SnapshotChanged('Workday full public listing changed during detail collection')
        if self.complete:
            warning=f"Limited coverage: {len(missing)} relevant Workday details disappeared during collection" if missing else None
            return JobBatch(jobs,warning),len(postings)
        warnings=[]
        if isinstance(advertised,int) and advertised>len(postings):
            warnings.append(f"collected {len(postings)} of {advertised} advertised Workday listings")
        if duplicate_paths:
            warnings.append("Workday listing pagination repeated records")
        if skipped_details:
            warnings.append(f"detailed verification limited to {detail_requests} of {detail_requests+skipped_details} relevant Workday jobs")
        if timed_out_details:
            warnings.append(f"{timed_out_details} Workday detail tasks exceeded the bounded verification time")
        unique=list({job.external_job_id:job for job in jobs}.values())
        warning="Limited coverage: "+"; ".join(warnings) if warnings else None
        return JobBatch(unique,warning),len(postings)

def jobvite_config(c):
    parsed=urlparse(c.careers_url)
    slug=next((part for part in parsed.path.split("/") if part),"")
    configured=[part.strip() for part in c.ats_identifier.split("|") if part.strip()]
    if configured: slug=configured[0]
    eid=configured[1] if len(configured)>1 else None
    if not slug: raise ValueError("Jobvite requires a board slug")
    return slug,eid

def parse_jobvite_xml(xml,company,careers_url):
    xml=re.sub(r"&#(?:0|[1-8]|1[12]|1[4-9]|2\d|3[01]);|&#x0*(?:[0-8bBcCeEfF]|1[0-9a-fA-F]);","",xml)
    root=ET.fromstring(xml); jobs=[]
    for item in root.findall(".//job"):
        value=lambda name: clean(item.findtext(name) or "")
        title=value("title"); detail=value("detail-url"); apply=value("apply-url"); url=detail or apply
        if not title or not url: continue
        if url.startswith("http://"): url="https://"+url[7:]
        try:
            if urlparse(url).scheme!="https": continue
        except ValueError: continue
        posting=value("date") or None
        if posting:
            try: posting=datetime.strptime(posting,"%m/%d/%Y").replace(tzinfo=timezone.utc).isoformat()
            except ValueError: pass
        apply_url=apply or url
        if apply_url.startswith("http://"): apply_url="https://"+apply_url[7:]
        try:
            if urlparse(apply_url).scheme!="https": apply_url=url
        except ValueError: apply_url=url
        external=value("id") or url
        jobs.append(make_job(external,title,company,value("location"),value("description"),"jobvite","company_career",url,apply_url,careers_url,posting=posting))
    return jobs

class JobviteAdapter(JobSource):
    async def fetch_jobs(self,c):
        slug,eid=jobvite_config(c)
        async with client(timeout=45) as x:
            if not eid:
                board=await request(x,"GET",f"https://jobs.jobvite.com/{slug}",params={"fr":"true","nl":"1"}); board.raise_for_status()
                match=re.search(r"companyEId\s*[:=]\s*['\"]([A-Za-z0-9_-]{4,40})['\"]",board.text)
                if not match: raise ValueError(f"Jobvite companyEId not found for {slug}")
                eid=match.group(1)
            feed_url="https://app.jobvite.com/CompanyJobs/Xml.aspx"
            response=None
            for attempt in range(2):
                response=await request(x,"GET",feed_url,params={"c":eid})
                if response.status_code!=429: break
                if attempt==0: await asyncio.sleep(min(30,max(1,int(response.headers.get("Retry-After","30")))))
            if response is None: raise RuntimeError("Jobvite feed request did not run")
            if response.url.path.lower().endswith("/nojobs.htm"): return [],0
            response.raise_for_status(); jobs=parse_jobvite_xml(response.text,c.name,c.careers_url)
            return jobs,len(jobs)

def employer_posted_date(soup):
    """Read employer posting dates; never substitute an expiry or fetch time."""
    values=[]
    for item in jsonld_objects(soup):
        if item.get("datePosted"): values.append((item["datePosted"], ""))
    for node in soup.select('[itemprop="datePosted"]'):
        values.append((node.get("content") or node.get_text(" ",strip=True), ""))
    for label in soup.select(".joblayouttoken-label"):
        if label.get_text(" ",strip=True).lower().rstrip(": ") not in {"date","posting start date"}: continue
        value=label.find_next_sibling("span")
        if value: values.append((value.get_text(" ",strip=True),value.get("lang", "")))
    for value,locale in values:
        if iso_date(value): return value
        for pattern in ("%a %b %d %H:%M:%S %Z %Y","%b %d, %Y","%B %d, %Y"):
            try: return datetime.strptime(value,pattern).date().isoformat()
            except (ValueError,TypeError): pass
        patterns=("%m/%d/%y","%m/%d/%Y") if locale=="en-US" else ("%d/%m/%Y","%d/%m/%y") if locale=="en-GB" else ()
        for pattern in patterns:
            try: return datetime.strptime(value,pattern).date().isoformat()
            except (ValueError,TypeError): pass
    return None


def parse_public_xml(xml,company,careers_url):
    root=ET.fromstring(xml)
    if root.tag.split("}")[-1].lower() not in {"rss","jobs","joblist"}:
        raise ValueError("Expected a public RSS or XML job feed")
    jobs=[]; items=root.findall(".//item") or root.findall(".//job")
    for item in items:
        fields={node.tag.split("}")[-1]:node.text or "" for node in item}
        title=clean(fields.get("title")); url=fields.get("link") or fields.get("url")
        if not title or not url: continue
        parsed=urlparse(url)
        if parsed.scheme=="http" and parsed.hostname==urlparse(careers_url).hostname:
            url=parsed._replace(scheme="https").geturl(); parsed=urlparse(url)
        if parsed.scheme!="https" or not parsed.hostname: continue
        location=clean(fields.get("location")) or location_text(fields.get("locationCity"),fields.get("locationState"),fields.get("locationCountry"))
        if location and title.endswith(f" ({location})"): title=title[:-(len(location)+3)]
        description=clean(html.unescape(fields.get("description", "")))
        posting=fields.get("datePosted") or fields.get("publish_date")
        jobs.append(make_job(str(fields.get("id") or fields.get("guid") or url),title,company,location,description,
                             "xml","company_career",url,url,careers_url,posting=posting))
    return list({job.external_job_id:job for job in jobs}.values()),len(items)


class PublicXMLAdapter(JobSource):
    async def fetch_jobs(self,c):
        from .normalization import enrich
        parsed=urlparse(c.ats_identifier)
        if parsed.scheme!="https" or not parsed.hostname: raise ValueError("Public XML feed requires an HTTPS URL")
        async with client(timeout=45) as x:
            response=await request(x,"GET",c.ats_identifier); response.raise_for_status()
            jobs,count=parse_public_xml(response.content,c.name,c.careers_url)
            targets=[job for job in jobs if likely_target(job.title,job.location) or "intern" in job.title.lower()]
            semaphore=asyncio.Semaphore(6)
            async def dated(job):
                if job.posted_at: return job
                # Feed descriptions already contain the JD. A date cannot make
                # an otherwise ineligible role qualify. Keep these records with
                # an unknown date instead of requesting thousands of pages.
                if enrich(job).eligibility_reason!='Posting date not verified within 24 hours' and job.employment_type!='Internship': return job
                async with semaphore:
                    try:
                        detail=await fetch_detail(x,job.job_url)
                        if detail.status_code==200:
                            posting=employer_posted_date(BeautifulSoup(detail.text,"html.parser"))
                            job.posted_at,job.posted_label,job.posted_precision,job.reported_age_hours=parse_posting(posting)
                    except (httpx.HTTPError,ValueError): pass
                return job
            return list(await asyncio.gather(*(dated(job) for job in targets))),count


def oracle_config(c):
    parsed=urlparse(c.careers_url)
    match=re.search(r"/sites/([\w-]+)",parsed.path)
    configured=c.ats_identifier.split("|")
    site=configured[-1] if c.ats_identifier else (match.group(1) if match else "")
    if len(configured)>1 and configured[0].lower()!=(parsed.hostname or "").lower():
        raise ValueError("Oracle identifier hostname differs from career site")
    if parsed.scheme!="https" or not parsed.hostname or not re.fullmatch(r"[\w-]+",site):
        raise ValueError("Oracle requires an official HTTPS career site and site identifier")
    return f"https://{parsed.netloc}",site


class OracleCareerAdapter(JobSource):
    async def fetch_jobs(self,c):
        origin,site=oracle_config(c); base=origin+"/hcmRestApi/resources/latest/"
        async with client(timeout=30) as x:
            postings={}; offset=0
            while offset<1000:
                params={"onlyData":"true","expand":"requisitionList.secondaryLocations",
                        "finder":f"findReqs;siteNumber={site},limit=50,offset={offset},sortBy=POSTING_DATES_DESC"}
                response=await request(x,"GET",base+"recruitingCEJobRequisitions",params=params); response.raise_for_status()
                data=response.json()
                if not isinstance(data.get("items"),list) or not data["items"]:
                    raise ValueError("Oracle career listing schema changed")
                result=data["items"][0]; batch=result.get("requisitionList")
                if not isinstance(batch,list): raise ValueError("Oracle requisition list missing")
                if not batch: break
                fresh={str(item["Id"]):item for item in batch if item.get("Id")}
                if not fresh.keys()-postings.keys(): raise ValueError("Oracle pagination repeated the same jobs")
                postings.update(fresh); offset+=len(batch)
                total=result.get("TotalJobsCount")
                if isinstance(total,int) and offset>=total: break
                if total is None and len(batch)<50: break
            semaphore=asyncio.Semaphore(6)
            async def convert(item):
                location=location_text(item.get("PrimaryLocation"),item.get("secondaryLocations"))
                if not likely_target(item.get("Title", ""),location): return None
                identifier=str(item["Id"])
                params={"onlyData":"true","expand":"all","finder":f'ById;Id="{identifier}",siteNumber={site}'}
                detail_url=base+"recruitingCEJobRequisitionDetails?"+urlencode(params)
                async with semaphore: detail=await fetch_detail(x,detail_url)
                detail.raise_for_status(); records=detail.json().get("items")
                if not records: raise ValueError("Oracle public job detail missing")
                info=records[0]
                description=" ".join(clean(info.get(key, "")) for key in ("ExternalDescriptionStr","ExternalQualificationsStr","ExternalResponsibilitiesStr"))
                location=location_text(info.get("PrimaryLocation"),info.get("secondaryLocations"),item.get("PrimaryLocation"),item.get("secondaryLocations"))
                url=f"{origin}/hcmUI/CandidateExperience/en/sites/{site}/job/{identifier}"
                return make_job(identifier,info.get("Title") or item.get("Title", ""),c.name,location,description,
                                "oracle","company_career",url,url,c.careers_url,
                                posting=info.get("ExternalPostedStartDate") or item.get("PostedDate"))
            converted=await asyncio.gather(*(convert(item) for item in postings.values()))
            return [job for job in converted if job],len(postings)


def jsonld_objects(soup):
    def postings(value):
        if isinstance(value, list):
            for item in value: yield from postings(item)
        elif isinstance(value, dict):
            types=value.get("@type", [])
            if types=="JobPosting" or (isinstance(types,list) and "JobPosting" in types):
                yield value
            else:
                for child in value.values():
                    if isinstance(child,(list,dict)): yield from postings(child)
    for script in soup.find_all("script",type="application/ld+json"):
        # Some employer templates put literal newlines in description strings.
        # JSON decoding remains data-only; tolerate those control characters.
        try: value=json.loads(script.string or "",strict=False)
        except (json.JSONDecodeError,TypeError): continue
        yield from postings(value)

ATS_HOSTS=("greenhouse.io","lever.co","ashbyhq.com","myworkdayjobs.com","smartrecruiters.com","jobvite.com","icims.com","oraclecloud.com","turbohire.co")
ATS_BOARD_HOSTS={"greenhouse":{"boards.greenhouse.io","job-boards.greenhouse.io"},
                 "lever":{"jobs.lever.co","jobs.eu.lever.co"},"ashby":{"jobs.ashbyhq.com"},
                 "smartrecruiters":{"jobs.smartrecruiters.com","careers.smartrecruiters.com"},
                 "jobvite":{"jobs.jobvite.com"}}
ATS_PATTERNS=(
    ("greenhouse",re.compile(r"(?:boards|job-boards)\.greenhouse\.io/([\w.-]+)",re.I)),
    ("lever",re.compile(r"jobs\.(?:eu\.)?lever\.co/([\w.-]+)",re.I)),
    ("ashby",re.compile(r"jobs\.ashbyhq\.com/([\w.-]+)",re.I)),
    ("smartrecruiters",re.compile(r"(?:jobs|careers)\.smartrecruiters\.com/([\w.-]+)",re.I)),
    ("jobvite",re.compile(r"jobs\.jobvite\.com/([\w.-]+)",re.I)),
)
def discover_ats(soup,base_url):
    """Find a public ATS linked or embedded by an employer's official page."""
    values=[]
    for tag in soup.find_all(True):
        for attribute in ("href","ph-href","data-href","data-ph-href","data-src"):
            if tag.get(attribute): values.append(tag.get(attribute))
    for tag in soup.find_all("form",action=True): values.append(tag.get("action"))
    for tag in soup.find_all(["iframe","script"],src=True): values.append(tag.get("src"))
    values.extend(script.string or "" for script in soup.find_all("script"))
    for value in values:
        raw=html.unescape(str(value or "")).replace("\\/","/")
        raw=re.sub(r"\\u002[fF]", "/", raw)
        candidates=re.findall(r"https?://[^\s\"'<>\\]+",raw,re.I)
        if not candidates and len(raw)<2048:
            try: candidates=[urljoin(base_url,raw)]
            except ValueError: continue
        for absolute in candidates:
            try: parsed=urlparse(absolute); hostname=(parsed.hostname or "").lower()
            except ValueError: continue
            if parsed.scheme not in {"https","http"}: continue
            if hostname.endswith(".oraclecloud.com"):
                site=re.search(r"/CandidateExperience/[a-z-]+/sites/([\w-]+)",parsed.path,re.I)
                if site: return "oracle",f"{hostname}|{site.group(1)}",absolute
                # Branded Oracle boards expose their public backend in career assets.
                branded=re.search(r"/sites/([\w-]+)",urlparse(base_url).path)
                number=parse_qs(parsed.query).get("siteNumber",[""])[0]
                identifier=branded.group(1) if branded else number
                if identifier and re.fullmatch(r"[\w-]+",identifier) and ("/hcmRestApi/CandidateExperience/" in parsed.path or "/hcmUI/CandExpStatic/" in parsed.path):
                    return "oracle",f"{hostname}|{identifier}",f"https://{parsed.netloc}/hcmUI/CandidateExperience/en/sites/{identifier}"
            if hostname=="boards-api.greenhouse.io":
                board=re.search(r"/v1/boards/([\w.-]+)/jobs",parsed.path)
                if board: return "greenhouse",board.group(1),absolute
            if hostname=="my.greenhouse.io":
                token=parse_qs(parsed.query).get("job_board",[""])[0]
                if re.fullmatch(r"[\w.-]+",token): return "greenhouse",token,absolute
            if hostname in {"boards.greenhouse.io","job-boards.greenhouse.io"} and parsed.path.startswith("/embed/"):
                token=parse_qs(parsed.query).get("for",[""])[0]
                if re.fullmatch(r"[\w.-]+",token):
                    return "greenhouse",token,absolute
                continue
            if hostname.endswith(".myworkdayjobs.com"):
                parts=[part for part in parsed.path.split("/") if part and not re.fullmatch(r"[a-z]{2}(?:-[a-z]{2})?",part,re.I)]
                if parts:
                    tenant=parsed.hostname.split(".")[0]
                    return "workday",f"{tenant}|{parts[0]}",absolute
            if hostname.endswith(".turbohire.co"):
                match=re.search(r"/careerpage/([a-f0-9-]+)",parsed.path) or re.search(r"orgId=([a-f0-9-]+)",parsed.query)
                if match:
                    subdomain=hostname.split(".")[0]
                    return "turbohire",f"{subdomain}|{match.group(1)}",absolute
            for provider,pattern in ATS_PATTERNS:
                if hostname not in ATS_BOARD_HOSTS[provider]: continue
                match=pattern.search(hostname+parsed.path)
                if match:
                    identifier=("eu|" if provider=="lever" and hostname=="jobs.eu.lever.co" else "")+match.group(1)
                    return provider,identifier,absolute
    return None
def job_like_url(url,base_host):
    parsed=urlparse(url); host=(parsed.hostname or "").lower(); path=parsed.path.lower()
    same=host==base_host or host.endswith("."+base_host)
    known=any(host==domain or host.endswith("."+domain) for domain in ATS_HOSTS)
    return (known and path not in {"","/"}) or (same and bool(re.search(r"/(job|jobs|career|careers|position|positions|opening|openings)(/|\?|$)",path,re.I)))

class CustomCareerAdapter(JobSource):
    async def fetch_jobs(self,c):
        async def discovered_feed(detected):
            provider,identifier,board_url=detected
            indexed=Company(c.name,board_url if provider in {"workday","oracle"} else c.careers_url,provider,identifier,c.priority,c.enabled)
            jobs,total=await ADAPTERS[provider].fetch_jobs(indexed)
            for job in jobs:
                job.career_page_url=c.careers_url
            # A published ATS link is a lead, not proof of employer identity or scope.
            warning=getattr(jobs,"coverage_warning",None) or "Limited coverage: autodiscovered board identity and scope await verification"
            return JobBatch(jobs,coverage_warning=warning),total

        async with client(timeout=float(os.getenv("JOBRADAR_CUSTOM_TIMEOUT","12"))) as x:
            try:
                listing=await request(x,"GET",c.careers_url); listing.raise_for_status()
            except (httpx.HTTPError, httpx.TimeoutException, Exception):
                return JobBatch([], coverage_warning="Official career page requires manual application or referral"), 0
            soup=BeautifulSoup(listing.text,"html.parser")
            detected=discover_ats(soup,str(listing.url))
            if detected:
                return await discovered_feed(detected)
            urls=[]; seen={str(listing.url)}; base_host=(urlparse(str(listing.url)).hostname or "").lower()
            for link in soup.find_all("a",href=True):
                url=urljoin(str(listing.url),link["href"]); parsed=urlparse(url)
                if job_like_url(url,base_host) and url not in seen:
                    seen.add(url); urls.append(url)
                if len(urls)>=80: break
            jobs=[]
            semaphore=asyncio.Semaphore(8)
            async def fetch(url):
                async with semaphore:
                    try:return await fetch_detail(x,url)
                    except httpx.HTTPError:return None
            responses=[listing,*await asyncio.gather(*(fetch(url) for url in urls))]
            for response in responses[1:]:
                if response is None or response.status_code!=200: continue
                detected=discover_ats(BeautifulSoup(response.text,"html.parser"),str(response.url))
                if detected:
                    return await discovered_feed(detected)
            for url,response in zip([str(listing.url),*urls],responses):
                if response is None or response.status_code!=200: continue
                for item in jsonld_objects(BeautifulSoup(response.text,"html.parser")):
                    locations=item.get("jobLocation") or []
                    if not isinstance(locations,list): locations=[locations]
                    addresses=[entry.get("address",{}) for entry in locations if isinstance(entry,dict)]
                    location=" · ".join(dict.fromkeys(", ".join(str(address.get(k,"")) for k in ("addressLocality","addressRegion","addressCountry") if address.get(k)) for address in addresses if isinstance(address,dict)))
                    apply_url=item.get("url") or url
                    identifier=item.get("identifier")
                    external=str((identifier.get("value") if isinstance(identifier,dict) else identifier) or apply_url)
                    jobs.append(make_job(external,item.get("title",""),c.name,location,clean(item.get("description","")),"custom","company_career",apply_url,apply_url,c.careers_url,posting=item.get("datePosted")))
        unique={}
        for job in jobs: unique[job.external_job_id]=job
        jobs=list(unique.values())
        reported=soup.select_one('#js-job-search-results[data-results]')
        if reported:
            total=reported.get('data-results','')
            if not total.isdigit() or len(jobs)!=int(total):
                warning=f"Limited coverage: public board reports {total} jobs; generic collector read {len(jobs)} structured details"
                return JobBatch(jobs,coverage_warning=warning),len(jobs)
        return jobs,len(jobs)

from .public_platforms import PhenomCareerAdapter, WorkableCareerAdapter
from .eightfold import EightfoldCareerAdapter
from .eightfold_legacy import LegacyEightfoldCareerAdapter
from .talentbrew import TalentBrewCareerAdapter
from .avature import AvatureCareerAdapter
from .paylocity import PaylocityCareerAdapter
from .phb import PHBCareerAdapter
from .icims import ICIMSCareerAdapter
from .infosys import InfosysCareerAdapter
from .successfactors import SuccessFactorsCareerAdapter
from .adidas import AdidasCareerAdapter

from .mynexthire import MyNextHireCareerAdapter
from .career_widgets import JuspayCareerAdapter, KulaCareerAdapter, BambooCareerAdapter, PyjamaCareerAdapter

ADAPTERS={"greenhouse":GreenhouseAdapter(),"lever":LeverAdapter(),"ashby":AshbyAdapter(),"smartrecruiters":SmartRecruitersAdapter(),"workday":WorkdayAdapter(),"jobvite":JobviteAdapter(),"custom":CustomCareerAdapter(),"xml":PublicXMLAdapter(),"oracle":OracleCareerAdapter(),"amazon":AmazonCareerAdapter(),"phenom":PhenomCareerAdapter(),"workable":WorkableCareerAdapter(),"eightfold":EightfoldCareerAdapter(),"talentbrew":TalentBrewCareerAdapter(),"mynexthire":MyNextHireCareerAdapter()}
ADAPTERS.update(workday_complete=WorkdayAdapter(complete=True),phb=PHBCareerAdapter(),eightfold_legacy=LegacyEightfoldCareerAdapter(),paylocity=PaylocityCareerAdapter(),avature=AvatureCareerAdapter(),juspay=JuspayCareerAdapter(),kula=KulaCareerAdapter(),bamboohr=BambooCareerAdapter(),pyjamahr=PyjamaCareerAdapter(),icims=ICIMSCareerAdapter())
ADAPTERS['infosys'] = InfosysCareerAdapter()
ADAPTERS['successfactors'] = SuccessFactorsCareerAdapter()
ADAPTERS['adidas'] = AdidasCareerAdapter()

from .thoughtspot import ThoughtSpotCareerAdapter
ADAPTERS["thoughtspot"] = ThoughtSpotCareerAdapter()

from .jibe import JibeCareerAdapter
ADAPTERS["jibe"] = JibeCareerAdapter()

from .public_career_json import PublicCareerJSONAdapter
ADAPTERS["atlassian"] = PublicCareerJSONAdapter("atlassian")
ADAPTERS["avalara"] = PublicCareerJSONAdapter("avalara")

from .netapp import NetAppCareerAdapter
ADAPTERS["netapp"] = NetAppCareerAdapter()

from .dassault import DassaultCareerAdapter
ADAPTERS["dassault"] = DassaultCareerAdapter()

from .infineon import InfineonCareerAdapter
ADAPTERS["infineon"] = InfineonCareerAdapter()

ADAPTERS["eightfold_legacy_complete"] = LegacyEightfoldCareerAdapter(complete=True)

from .keka import KekaCareerAdapter
ADAPTERS['keka'] = KekaCareerAdapter()

ADAPTERS["vodafone"] = InfineonCareerAdapter("Vodafone","https://jobs.vodafone.com/careers","vodafone.com","vodafone")

ADAPTERS["eightfold_complete"] = EightfoldCareerAdapter(complete=True)

ADAPTERS["workday_all"] = WorkdayAdapter(complete=True, all_details=True)
from .kissflow import KissflowCareerAdapter
ADAPTERS['kissflow'] = KissflowCareerAdapter()
from .accenture import AccentureCareerAdapter
ADAPTERS['accenture'] = AccentureCareerAdapter()
from .cgi_njoyn import CGINjoynCareerAdapter
ADAPTERS['cgi_njoyn'] = CGINjoynCareerAdapter()
from .google_careers import GoogleCareersAdapter
ADAPTERS['google_careers'] = GoogleCareersAdapter()
from .deel import DeelAdapter
ADAPTERS['deel'] = DeelAdapter()
from .ibm import IBMCareersAdapter
ADAPTERS['ibm'] = IBMCareersAdapter()
ADAPTERS['ibm_careers'] = IBMCareersAdapter()

from .zerodha import ZerodhaCareerAdapter
ADAPTERS['zerodha'] = ZerodhaCareerAdapter()
ADAPTERS['public_career_json'] = ZerodhaCareerAdapter()

from .turbohire import TurboHireCareerAdapter
ADAPTERS['turbohire'] = TurboHireCareerAdapter()

from .darwinbox import DarwinboxCareerAdapter
ADAPTERS['darwinbox'] = DarwinboxCareerAdapter()
