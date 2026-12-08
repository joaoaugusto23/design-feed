#!/usr/bin/env python3
"""
Job watcher: checks company job pages on ten hiring systems, plus Hacker News "Who is hiring?",
finds new design roles that match settings.toml, and emails you about them.

Reads Greenhouse, Lever, Ashby, Workable, SmartRecruiters, Recruitee, BambooHR, Breezy, Workday and Rippling,
plus the job boards listed under job_boards in settings.toml (We Work Remotely, Remote OK, Himalayas...).
You shouldn't need to edit this file. Change settings.toml and companies.txt instead.
"""
import json
import os
import re
import smtplib
import ssl
import sys
import tomllib
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from html import escape, unescape
from pathlib import Path

try:
    import match_analysis   # optional: adds a resume-fit block to each alert (needs Gemini secrets)
except Exception:           # if the file is missing or broken, alerts still go out as before
    match_analysis = None

ROOT = Path(__file__).resolve().parent
SEEN_FILE = ROOT / "seen.json"
STATUS_FILE = ROOT / "status.md"
NOW = datetime.now(timezone.utc)
DRY_RUN = os.environ.get("DRY_RUN") == "1"

SETTINGS = tomllib.loads((ROOT / "settings.toml").read_text(encoding="utf-8"))


# ---------------------------------------------------------------- companies list

URL_PATTERNS = [
    ("greenhouse", re.compile(r"(?:job-boards|boards)\.greenhouse\.io/(?:embed/job_board\?for=)?([\w-]+)", re.I)),
    ("lever", re.compile(r"jobs\.lever\.co/([\w.-]+)", re.I)),
    ("ashby", re.compile(r"jobs\.ashbyhq\.com/([^/?#\s]+)", re.I)),
    ("workable", re.compile(r"apply\.workable\.com/(?!j/|api/)([\w-]+)", re.I)),
    ("smartrecruiters", re.compile(r"(?:jobs|careers)\.smartrecruiters\.com/([\w-]+)", re.I)),
    ("recruitee", re.compile(r"(?:https?://)?([\w-]+)\.recruitee\.com", re.I)),
    ("bamboohr", re.compile(r"(?:https?://)?([\w-]+)\.bamboohr\.com", re.I)),
    ("breezy", re.compile(r"(?:https?://)?([\w-]+)\.breezy\.hr", re.I)),
    ("workday", re.compile(r"(?:https?://)?([\w-]+\.wd\d+)\.myworkdayjobs\.com/(?:[a-z]{2}-[A-Z]{2}/)?([\w-]+)", re.I)),
    ("rippling", re.compile(r"ats\.rippling\.com/(?:[a-z]{2}-[A-Za-z]{2}/)?([\w-]+)", re.I)),
]
ATS_NAMES = ("greenhouse", "lever", "ashby", "workable", "smartrecruiters", "recruitee", "bamboohr", "breezy", "workday",
             "rippling")
NOT_COMPANY = {"www", "api", "app", "help", "support", "blog", "jobs", "j", "careers", "embed", "marketplace",
               "partners", "status", "docs", "wday", "job", "oneclick-ui", "sr-jobs", "static", "assets", "login"}


def parse_company(line):
    """Accepts 'greenhouse figma' or any job URL like https://jobs.lever.co/acme/123."""
    for ats, pattern in URL_PATTERNS:
        m = pattern.search(line)
        if m:
            if ats == "workday":
                slug = f"{m.group(1).lower()}/{m.group(2)}"
                if m.group(2).lower() in NOT_COMPANY:
                    return None
                return (ats, slug)
            slug = urllib.parse.unquote(m.group(1))
            if slug.lower() in NOT_COMPANY:
                return None
            return (ats, slug)
    parts = line.replace(":", " ").split()
    if len(parts) == 2 and parts[0].lower() in ATS_NAMES:
        return (parts[0].lower(), parts[1])
    return None


def read_company_file(path, source, seen, companies, problems):
    if not path.exists():
        return
    for n, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        c = parse_company(line)
        if not c:
            if source == "manual":
                problems.append(f"Line {n} of companies.txt wasn't understood: '{line}'")
            continue
        key = (c[0], c[1].lower())
        if key not in seen:
            seen.add(key)
            companies.append((c[0], c[1], source))


def load_companies():
    """companies.txt is your hand-picked list; discovered.txt is filled in by discover.py."""
    companies, problems, seen = [], [], set()
    read_company_file(ROOT / "companies.txt", "manual", seen, companies, problems)
    read_company_file(ROOT / "discovered.txt", "discovered", seen, companies, problems)
    if SETTINGS.get("hacker_news", True):
        companies.append(("hn", "whoishiring", "extra"))   # the monthly Hacker News "Who is hiring?" thread
    for name in SETTINGS.get("job_boards", []):
        if name in BOARDS:
            companies.append(("board", name, "extra"))
        else:
            problems.append(f"job_boards in settings.toml has '{name}', which isn't a board the watcher knows")
    return companies, problems


# ---------------------------------------------------------------- fetching

class NotFound(Exception):
    pass


class RateLimited(Exception):
    pass


def fetch_json(url, body=None):
    headers = {"User-Agent": "personal-job-watcher/1.0", "Accept": "application/json"}
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers)
    last = None
    for _ in range(2):
        try:
            with urllib.request.urlopen(req, timeout=25) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise NotFound("not found (the company name in companies.txt may be wrong)")
            if e.code == 429:
                raise RateLimited("the job site asked us to slow down; will retry next run")
            last = e
        except Exception as e:  # network hiccup, timeout, bad JSON
            last = e
    raise RuntimeError(f"couldn't load ({last})")


def parse_time(value):
    if value in (None, ""):
        return None
    try:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value / 1000, tz=timezone.utc)
        text = str(value).strip().replace(" UTC", "+00:00").replace("Z", "+00:00")
        if len(text) > 10 and text[10] == " ":
            text = text[:10] + "T" + text[11:]
        dt = datetime.fromisoformat(text)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def pretty(slug):
    return re.sub(r"[-_]+", " ", slug).strip().title()


def get_greenhouse(slug, discovery=False):
    data = fetch_json(f"https://boards-api.greenhouse.io/v1/boards/{urllib.parse.quote(slug)}/jobs")
    jobs = []
    for j in data.get("jobs", []):
        jobs.append({
            "id": f"greenhouse:{slug.lower()}:{j.get('id')}",
            "company": j.get("company_name") or pretty(slug),
            "title": j.get("title", ""),
            "location": (j.get("location") or {}).get("name", "") or "",
            "url": j.get("absolute_url", ""),
            "posted": parse_time(j.get("first_published")),
            "workplace": None, "remote_flag": None, "country": None, "pay": None,
        })
    return jobs


def get_lever(slug, discovery=False):
    data = fetch_json(f"https://api.lever.co/v0/postings/{urllib.parse.quote(slug)}?mode=json")
    jobs = []
    for j in data if isinstance(data, list) else []:
        cats = j.get("categories") or {}
        locs = [cats.get("location") or ""] + list(cats.get("allLocations") or [])
        pay = None
        sr = j.get("salaryRange") or {}
        if sr.get("min") and sr.get("max"):
            pay = f"{sr.get('currency', '')} {sr['min']:,}–{sr['max']:,}".strip()
        jobs.append({
            "id": f"lever:{slug.lower()}:{j.get('id')}",
            "company": pretty(slug),
            "title": j.get("text", ""),
            "location": "; ".join(dict.fromkeys(l for l in locs if l)),
            "url": j.get("hostedUrl", ""),
            "posted": parse_time(j.get("createdAt")),
            "workplace": (j.get("workplaceType") or "").lower() or None,
            "remote_flag": None,
            "country": j.get("country"),
            "pay": pay,
        })
    return jobs


def get_ashby(slug, discovery=False):
    data = fetch_json(
        f"https://api.ashbyhq.com/posting-api/job-board/{urllib.parse.quote(slug)}?includeCompensation=true")
    jobs = []
    for j in data.get("jobs", []):
        if j.get("isListed") is False:
            continue
        locs = [j.get("location") or ""] + [(s or {}).get("location", "") for s in j.get("secondaryLocations") or []]
        addr = ((j.get("address") or {}).get("postalAddress") or {})
        jobs.append({
            "id": f"ashby:{slug.lower()}:{j.get('id')}",
            "company": pretty(slug),
            "title": j.get("title", ""),
            "location": "; ".join(dict.fromkeys(l for l in locs if l)),
            "url": j.get("jobUrl") or j.get("applyUrl") or "",
            "posted": parse_time(j.get("publishedAt")),
            "workplace": (j.get("workplaceType") or "").lower().replace("onsite", "on-site") or None,
            "remote_flag": j.get("isRemote"),
            "country": addr.get("addressCountry"),
            "pay": ((j.get("compensation") or {}).get("compensationTierSummary")),
        })
    return jobs


def job(id_, company, title, location, url, posted=None, workplace=None, remote_flag=None, country=None, pay=None):
    return {"id": id_, "company": company, "title": title or "", "location": location or "", "url": url or "",
            "posted": posted, "workplace": workplace, "remote_flag": remote_flag, "country": country, "pay": pay}


def join_loc(*parts):
    return ", ".join(str(p) for p in parts if p)


def get_workable(slug, discovery=False):
    data = fetch_json(f"https://apply.workable.com/api/v1/widget/accounts/{urllib.parse.quote(slug)}")
    company = data.get("name") or pretty(slug)
    jobs = []
    for j in data.get("jobs", []):
        locs = [l for l in (j.get("locations") or []) if not l.get("hidden")] or \
               [{"city": j.get("city"), "region": j.get("state"), "country": j.get("country")}]
        text = "; ".join(join_loc(l.get("city"), l.get("region"), l.get("country")) for l in locs)
        remote = j.get("telecommuting") is True
        if remote:
            text = (text + "; Remote").strip("; ")
        country = (locs[0].get("countryCode") or locs[0].get("country")) if len(locs) == 1 else None
        jobs.append(job(f"workable:{slug.lower()}:{j.get('shortcode')}", company, j.get("title"), text,
                        j.get("url") or j.get("application_url"), parse_time(j.get("published_on")),
                        "remote" if remote else None, remote or None, country))
    return jobs


def get_smartrecruiters(slug, discovery=False):
    jobs, offset = [], 0
    query = "" if discovery else "&q=designer"
    while True:
        data = fetch_json(f"https://api.smartrecruiters.com/v1/companies/{urllib.parse.quote(slug)}/postings"
                          f"?limit=100&offset={offset}{query}")
        content = data.get("content") or []
        for j in content:
            loc = j.get("location") or {}
            wp = "remote" if loc.get("remote") else "hybrid" if loc.get("hybrid") else "on-site"
            text = loc.get("fullLocation") or join_loc(loc.get("city"), loc.get("region"), loc.get("country"))
            if loc.get("remote"):
                text += "; Remote"
            jobs.append(job(f"smartrecruiters:{slug.lower()}:{j.get('id')}",
                            (j.get("company") or {}).get("name") or pretty(slug), j.get("name"), text,
                            f"https://jobs.smartrecruiters.com/{slug}/{j.get('id')}", parse_time(j.get("releasedDate")),
                            wp, bool(loc.get("remote")), loc.get("country")))
        offset += len(content)
        if discovery or not content or offset >= int(data.get("totalFound") or 0) or offset >= 300:
            return jobs


def get_recruitee(slug, discovery=False):
    data = fetch_json(f"https://{urllib.parse.quote(slug)}.recruitee.com/api/offers/")
    jobs = []
    for j in data.get("offers", []):
        if j.get("status") not in (None, "published"):
            continue
        remote = j.get("remote") is True
        wp = "remote" if remote else "hybrid" if j.get("hybrid") else None
        text = j.get("location") or join_loc(j.get("city"), j.get("country"))
        if remote and "remote" not in text.lower():
            text += "; Remote"
        jobs.append(job(f"recruitee:{slug.lower()}:{j.get('id')}", j.get("company_name") or pretty(slug), j.get("title"),
                        text, j.get("careers_url") or j.get("careers_apply_url"), parse_time(j.get("published_at")),
                        wp, remote or None, j.get("country_code")))
    return jobs


def get_bamboohr(slug, discovery=False):
    data = fetch_json(f"https://{urllib.parse.quote(slug)}.bamboohr.com/careers/list")
    jobs = []
    for j in data.get("result", []):
        loc = j.get("location") or {}
        ats = j.get("atsLocation") or {}
        remote = j.get("isRemote") is True
        text = join_loc(loc.get("city") or ats.get("city"), loc.get("state") or ats.get("state"),
                        ats.get("country") or loc.get("country"))
        if remote:
            text = (text + "; Remote").strip("; ")
        jobs.append(job(f"bamboohr:{slug.lower()}:{j.get('id')}", pretty(slug), j.get("jobOpeningName"), text,
                        f"https://{slug}.bamboohr.com/careers/{j.get('id')}", None,
                        "remote" if remote else None, remote or None, ats.get("country") or loc.get("country")))
    return jobs


def get_breezy(slug, discovery=False):
    data = fetch_json(f"https://{urllib.parse.quote(slug)}.breezy.hr/json")
    jobs = []
    for j in data if isinstance(data, list) else []:
        loc = j.get("location") or {}
        country = (loc.get("country") or {}).get("name") if isinstance(loc.get("country"), dict) else loc.get("country")
        remote = loc.get("is_remote") is True
        text = loc.get("name") or join_loc(loc.get("city"), country)
        if remote and "remote" not in text.lower():
            text += "; Remote"
        jobs.append(job(f"breezy:{slug.lower()}:{j.get('id')}", (j.get("company") or {}).get("name") or pretty(slug),
                        j.get("name"), text, j.get("url"), parse_time(j.get("published_date")),
                        "remote" if remote else None, remote or None, country))
    return jobs


SEEN_IDS = set()   # filled in by main() so Workday details aren't fetched again for known jobs


def get_workday(slug, discovery=False):
    host, site = slug.split("/", 1)
    tenant = host.split(".")[0]
    base = f"https://{host}.myworkdayjobs.com"
    api = f"{base}/wday/cxs/{tenant}/{site}"
    searches = [""] if discovery else ["product designer", "ux designer", "ui designer"]
    jobs, seen_paths = [], set()
    for text in searches:
        data = fetch_json(f"{api}/jobs", {"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": text})
        for p in data.get("jobPostings") or []:
            path = p.get("externalPath") or ""
            if not path or path in seen_paths:
                continue
            seen_paths.add(path)
            jid = f"workday:{slug.lower()}:{path.rsplit('_', 1)[-1]}"
            title = p.get("title") or ""
            loc_text = p.get("locationsText") or ""
            entry = job(jid, pretty(tenant), title, loc_text, f"{base}/{site}{path}")
            # Only look up full details for new jobs whose title is a match.
            if not discovery and jid not in SEEN_IDS and title_ok(title):
                try:
                    info = fetch_json(f"{api}{path}").get("jobPostingInfo") or {}
                    locs = [info.get("location")] + list(info.get("additionalLocations") or [])
                    entry["location"] = "; ".join(l for l in locs if l) or loc_text
                    entry["country"] = (info.get("country") or {}).get("descriptor")
                    entry["posted"] = parse_time(info.get("startDate"))
                    entry["url"] = info.get("externalUrl") or entry["url"]
                    if "remote" in entry["location"].lower():
                        entry["workplace"] = "remote"
                        entry["country"] = None  # remote roles may list several countries; judge by location text
                except Exception:
                    pass
            jobs.append(entry)
    return jobs


def get_rippling(slug, discovery=False):
    data = fetch_json(f"https://api.rippling.com/platform/api/ats/v1/board/{urllib.parse.quote(slug)}/jobs")
    merged = {}   # Rippling lists a job once per location: merge them into one
    for j in data if isinstance(data, list) else []:
        uid = j.get("uuid") or j.get("id")
        if not uid:
            continue
        loc = (j.get("workLocation") or {}).get("label") or ""
        if uid in merged:
            if loc and loc not in merged[uid]["location"]:
                merged[uid]["location"] = (merged[uid]["location"] + "; " + loc).strip("; ")
            continue
        merged[uid] = job(f"rippling:{slug.lower()}:{uid}", pretty(slug), j.get("name"), loc,
                          j.get("url") or f"https://ats.rippling.com/{slug}/jobs/{uid}")
    jobs = list(merged.values())
    for j in jobs:
        locs = [l.strip() for l in j["location"].split(";") if l.strip()]
        if locs and all(l.lower().startswith("remote") for l in locs):
            j["workplace"] = "remote"
        # Rippling labels end in a country, like "Remote (Austin, Texas, US)" or "Remote (Berlin, DE)".
        codes = []
        for l in locs:
            m = re.search(r"\(([^)]*)\)\s*$", l) or re.search(r"(.*)", l)
            last = m.group(1).split(",")[-1].strip()
            if last.lower() in ("us", "usa", "united states"):
                codes.append("US")
            elif len(last) == 2 and last.isupper():
                codes.append(last)
        if "US" in codes:
            j["country"] = "US"
        elif codes and len(codes) == len(locs):
            j["country"] = codes[0]
    return jobs


HN_API = "https://hn.algolia.com/api/v1"


def _hn_role(first_line, body_lines):
    """Finds the design role in a Hacker News job post: in the first line, or a short line listing roles."""
    pieces = []
    for seg in re.split(r"\s+[|\u2022\u00b7]\s+|\s*\|\s*", first_line)[1:]:
        pieces += [p.strip() for p in re.split(r"[,;]", seg)]
    pieces += [l.strip(" -*\u2022:") for l in body_lines if 3 < len(l) <= 80 and not l.rstrip().endswith(".")]
    # Role lists inside sentences ("Hiring: Senior Engineer, Product Designer, SRE"): short pieces only,
    # and none that read like a sentence ("you'll work with our product designer").
    for l in body_lines:
        for p in re.split(r"[,;:]|\band\b", l):
            p = p.strip(" -*\u2022.()")
            words = p.lower().split()
            if 1 < len(words) <= 6 and not set(words) & {"our", "with", "you", "we", "your", "the", "a", "an", "to"}:
                pieces.append(p)
    for p in pieces:
        if title_ok(p):
            return p
    return None


def get_hn(slug, discovery=False):
    """Design roles from this month's Hacker News "Who is hiring?" thread (one job per top-level comment)."""
    hits = fetch_json(f"{HN_API}/search_by_date?tags=story,author_whoishiring&hitsPerPage=10").get("hits") or []
    story = next((h for h in hits if (h.get("title") or "").lower().startswith("ask hn: who is hiring")), None)
    if not story:
        return []
    data = fetch_json(f"{HN_API}/items/{story['objectID']}")
    jobs = []
    for c in data.get("children") or []:
        text = c.get("text") or ""
        if not text:
            continue
        lines = [unescape(re.sub(r"<[^>]+>", " ", part)).strip() for part in re.split(r"(?i)<p>|<br\s*/?>", text)]
        lines = [re.sub(r"\s+", " ", l) for l in lines if l.strip()]
        if not lines:
            continue
        first = lines[0][:300]
        role = _hn_role(first, lines[1:40])
        if not role:
            continue
        company = re.sub(r"\s*\(.*?\)", "", re.split(r"\s*[|\u2022\u00b7]\s*", first)[0]).strip()[:60] or "Hacker News"
        wp = "remote" if REMOTE_RE.search(first) else None
        jobs.append(job(f"hn:whoishiring:{c.get('id')}", company, role, first,
                        f"https://news.ycombinator.com/item?id={c.get('id')}", parse_time(c.get("created_at")), wp))
    good = sum(1 for j in jobs if matches(j)[0])
    print(f"Hacker News ({story.get('title')}): {len(data.get('children') or [])} posts, "
          f"{len(jobs)} mention a design role, {good} remote and open to the US.")
    return jobs


# ---------------------------------------------------------------- job boards

def fetch_text(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (personal-job-watcher/1.0)"})
    last = None
    for _ in range(2):
        try:
            with urllib.request.urlopen(req, timeout=25) as r:
                return r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if e.code == 429:
                raise RateLimited("the job site asked us to slow down; will retry next run")
            last = e
        except Exception as e:
            last = e
    raise RuntimeError(f"couldn't load ({last})")


def strip_html(text):
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", text or ""))).strip()


def epoch(value):
    try:
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


US_TEXT_RE = re.compile(r"\bUS\b|\bUSA\b|U\.S\.|United States|North America|Americas")


def location_from_text(text):
    """For boards that only describe the location in the job text: builds a short location from the start of it."""
    text = (text or "")[:600]
    parts = []
    if REMOTE_RE.search(text):
        parts.append("Remote")
    if US_TEXT_RE.search(text):
        parts.append("United States")
    if BRAZIL_RE.search(text):
        parts.append("Brazil")
    if len(parts) < 2 or parts == ["Remote"]:
        m = NON_US_RE.search(text)
        if m and "United States" not in parts:
            parts.append(m.group(0))
    return ", ".join(parts)


def rss_items(url):
    root = ET.fromstring(fetch_text(url).encode("utf-8"))
    for item in root.iter("item"):
        yield {child.tag.split("}")[-1]: (child.text or "") for child in item}


def board_weworkremotely(discovery=False):
    jobs = []
    for it in rss_items("https://weworkremotely.com/categories/remote-design-jobs.rss"):
        company, _, title = it.get("title", "").partition(": ")
        if not title:
            company, title = "We Work Remotely", company
        loc = join_loc("Remote", it.get("region"), it.get("country"), it.get("state"))
        jobs.append(job(f"board:wwr:{it.get('guid') or it.get('link')}", company.strip(), title.strip(), loc,
                        it.get("link"), parse_rss_date(it.get("pubDate")), "remote", True))
    return jobs


def parse_rss_date(value):
    try:
        from email.utils import parsedate_to_datetime
        dt = parsedate_to_datetime(value)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return parse_time(value)


def board_remoteok(discovery=False):
    jobs = []
    for j in fetch_json("https://remoteok.com/api?tag=design"):
        if not isinstance(j, dict) or not j.get("position"):
            continue   # the first entry is Remote OK's terms, not a job
        jobs.append(job(f"board:remoteok:{j.get('id')}", j.get("company") or "Remote OK", j.get("position"),
                        join_loc("Remote", j.get("location")), j.get("url") or j.get("apply_url"),
                        parse_time(j.get("date")) or epoch(j.get("epoch")), "remote", True))
    return jobs


def board_himalayas(discovery=False):
    jobs, seen_ids = [], set()
    for words in SETTINGS.get("linkedin_searches", ["product designer", "ux designer"]):
        data = fetch_json("https://himalayas.app/jobs/api/search?" + urllib.parse.urlencode({"q": words}))
        for j in data.get("jobs") or []:
            gid = j.get("guid") or j.get("applicationLink")
            if gid in seen_ids:
                continue
            seen_ids.add(gid)
            places = j.get("locationRestrictions") or []
            places = [p.get("name") if isinstance(p, dict) else p for p in places]
            loc = join_loc("Remote", ", ".join(str(p) for p in places if p) or None)
            jobs.append(job(f"board:himalayas:{gid}", j.get("companyName") or "Himalayas", j.get("title"), loc,
                            j.get("applicationLink") or gid, epoch(j.get("pubDate")), "remote", True))
    return jobs


def board_workingnomads(discovery=False):
    jobs = []
    for j in fetch_json("https://www.workingnomads.com/api/exposed_jobs/"):
        jobs.append(job(f"board:workingnomads:{j.get('url')}", j.get("company_name") or "Working Nomads",
                        j.get("title"), join_loc("Remote", j.get("location")), j.get("url"),
                        parse_time(j.get("pub_date")), "remote", True))
    return jobs


def board_remotive(discovery=False):
    jobs = []
    data = fetch_json("https://remotive.com/api/remote-jobs?category=design")
    for j in data.get("jobs") or []:
        jobs.append(job(f"board:remotive:{j.get('id')}", j.get("company_name") or "Remotive", j.get("title"),
                        join_loc("Remote", j.get("candidate_required_location")), j.get("url"),
                        parse_time(j.get("publication_date")), "remote", True))
    return jobs


def board_woodyjobs(discovery=False):
    jobs = []
    for it in rss_items("https://www.woodyjobs.com/rss.xml"):
        raw = it.get("title", "")
        title, sep, company = raw.rpartition(" at ")
        if not sep:
            title, company = raw, "Woody Jobs"
        company = re.sub(r"\s*\(.*?\)", "", company).strip() or "Woody Jobs"
        text = strip_html(it.get("description"))
        jobs.append(job(f"board:woodyjobs:{it.get('guid') or it.get('link')}", company, title.strip(),
                        location_from_text(text), it.get("link"), parse_rss_date(it.get("pubDate"))))
    return jobs


# name in settings.toml -> (reader, minutes to wait between checks, name shown in logs)
# Remotive asks for only a few checks a day, so it's checked every 6 hours.
BOARDS = {
    "weworkremotely": (board_weworkremotely, 30, "We Work Remotely"),
    "remoteok": (board_remoteok, 30, "Remote OK"),
    "himalayas": (board_himalayas, 60, "Himalayas"),
    "workingnomads": (board_workingnomads, 60, "Working Nomads"),
    "remotive": (board_remotive, 360, "Remotive"),
    "woodyjobs": (board_woodyjobs, 60, "Woody Jobs"),
}


def get_board(slug, discovery=False):
    jobs = BOARDS[slug][0](discovery)
    for j in jobs:
        j["board"] = BOARDS[slug][2]
    good = sum(1 for j in jobs if matches(j)[0])
    print(f"{BOARDS[slug][2]}: {len(jobs)} listings, {good} match your settings.")
    return jobs


FETCHERS = {"greenhouse": get_greenhouse, "lever": get_lever, "ashby": get_ashby, "workable": get_workable,
            "smartrecruiters": get_smartrecruiters, "recruitee": get_recruitee, "bamboohr": get_bamboohr,
            "breezy": get_breezy, "workday": get_workday, "rippling": get_rippling, "hn": get_hn,
            "board": get_board}


def check_company(company):
    ats, slug, source = company
    try:
        return company, FETCHERS[ats](slug), None
    except Exception as e:
        return company, [], e


# ---------------------------------------------------------------- matching

US_STATES = ("alabama|alaska|arizona|arkansas|california|colorado|connecticut|delaware|florida|hawaii|"
             "idaho|illinois|indiana|iowa|kansas|kentucky|louisiana|maine|maryland|massachusetts|michigan|"
             "minnesota|mississippi|missouri|montana|nebraska|nevada|new hampshire|new jersey|new mexico|"
             "new york|north carolina|north dakota|ohio|oklahoma|oregon|pennsylvania|rhode island|"
             # "georgia" is left out on purpose: bare "Georgia" is usually the country. "Atlanta, GA" still matches.
             "south carolina|south dakota|tennessee|texas|utah|vermont|virginia|washington|west virginia|"
             "wisconsin|wyoming")
US_CODES = ("AL|AK|AZ|AR|CA|CO|CT|DE|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|MI|MN|MS|MO|MT|NE|NV|NH|NJ|NM|NY|"
            "NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|VA|WA|WV|WI|WY|DC")
US_RE = re.compile(r"(?<![\w.])(united states|usa|u\.s\.a?\.?|us|north america|americas|nationwide|" + US_STATES + r")(?![\w])", re.I)
US_CODE_RE = re.compile(r",\s*(" + US_CODES + r")\b")
NON_US_RE = re.compile(
    r"\b(canada|toronto|vancouver|montreal|mexico|brazil|brasil|são paulo|sao paulo|latam|latin america|argentina|"
    r"colombia|chile|uk|united kingdom|england|london|ireland|dublin|europe|emea|germany|berlin|munich|france|paris|"
    r"spain|madrid|barcelona|netherlands|amsterdam|poland|warsaw|portugal|lisbon|sweden|stockholm|switzerland|"
    r"zurich|italy|india|bangalore|bengaluru|hyderabad|apac|asia|australia|sydney|melbourne|new zealand|singapore|"
    r"japan|tokyo|korea|seoul|israel|tel aviv|philippines|manila|vietnam|indonesia|china|hong kong|taiwan|"
    r"south africa|nigeria|kenya|egypt|uae|dubai)\b", re.I)
BRAZIL_RE = re.compile(r"\b(brazil|brasil|são paulo|sao paulo|rio de janeiro|latam|latin america)\b", re.I)
BRAZIL_COUNTRIES = ("br", "bra", "brazil", "brasil")
REMOTE_RE = re.compile(r"\b(remote|anywhere|distributed|work from home|wfh)\b", re.I)


def word_in(term, text):
    return re.search(r"(?<![\w])" + re.escape(term.lower()) + r"(?![\w])", text) is not None


def looks_us_or_remote(job):
    loc = job["location"] or ""
    country = (job["country"] or "").strip().lower()
    return (job["workplace"] == "remote" or job["remote_flag"] is True or bool(REMOTE_RE.search(loc))
            or country in ("us", "usa", "united states") or bool(US_RE.search(loc)) or bool(US_CODE_RE.search(loc)))


def title_ok(title):
    title = (title or "").lower()
    return (any(t.lower() in title for t in SETTINGS.get("include_titles", []))
            and not any(word_in(t, title) for t in SETTINGS.get("exclude_titles", [])))


def matches(job):
    """Returns (is_match, note_for_email)."""
    if not title_ok(job["title"]):
        return False, None

    loc = job["location"] or ""
    wp = job["workplace"]
    if SETTINGS.get("require_remote", True):
        if wp in ("hybrid", "on-site", "onsite"):
            return False, None
        is_remote = wp == "remote" or job["remote_flag"] is True or bool(REMOTE_RE.search(loc))
        if not is_remote:
            return False, None

    if SETTINGS.get("require_us", True):
        country = (job["country"] or "").strip().lower()
        us_country = country in ("us", "usa", "united states", "united states of america")
        # ", DE" can be Delaware or Germany: trust a 2-letter state code only when no other country is given
        is_us = us_country or bool(US_RE.search(loc)) \
            or (bool(US_CODE_RE.search(loc)) and (not country or us_country))
        is_br = SETTINGS.get("allow_brazil", False) and (country in BRAZIL_COUNTRIES or bool(BRAZIL_RE.search(loc)))
        if not (is_us or is_br):
            if country or NON_US_RE.search(loc):
                return False, None
            if not SETTINGS.get("include_unclear_location", True):
                return False, None
            return True, "Location doesn't say which country. Check it's open to the US or Brazil before applying."
    return True, None


# ---------------------------------------------------------------- state

def load_state():
    if SEEN_FILE.exists():
        return json.loads(SEEN_FILE.read_text(encoding="utf-8"))
    return {"companies": [], "jobs": {}}


def save_state(state, failed, problems, counts):
    SEEN_FILE.write_text(json.dumps(state, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    lines = ["# Job watcher status", "",
             f"Your list (companies.txt): watching {counts['manual_ok']} of {counts['manual']} successfully.", ""]
    if counts["discovered"]:
        lines += [f"Found automatically (discovered.txt): watching {counts['discovered']} companies. "
                  f"{counts['dropped']} were dropped because their job pages no longer exist.", ""]
    if failed or problems:
        lines += ["## Needs attention", "",
                  "These lines in companies.txt couldn't be checked. Fix the name or delete the line.", ""]
        lines += [f"- {ats} '{slug}': {err}" for (ats, slug), err in failed]
        lines += [f"- {p}" for p in problems]
    else:
        lines.append("Everything on your list is working.")
    STATUS_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")


# ---------------------------------------------------------------- email

def age(dt):
    if not dt:
        return ""
    mins = int((NOW - dt).total_seconds() // 60)
    if mins < 1:
        return "posted just now"
    if mins < 60:
        return f"posted {mins} min ago"
    if mins < 60 * 48:
        return f"posted {mins // 60} h ago"
    return f"posted {mins // 1440} days ago"


def linkedin_links(company):
    """LinkedIn people searches for this company, so you can connect with recruiters and the design team."""
    def search(words):
        return ("https://www.linkedin.com/search/results/people/?keywords="
                + urllib.parse.quote(f"{company} {words}"))
    return [("LinkedIn: recruiters", search("recruiter")), ("LinkedIn: design team", search("design"))]


def linkedin_job_searches():
    """LinkedIn job searches showing only roles posted in the last hour, newest first."""
    out = []
    for words in SETTINGS.get("linkedin_searches", ["product designer"]):
        params = {"keywords": words, "f_TPR": "r3600", "sortBy": "DD"}
        if SETTINGS.get("require_remote", True):
            params["f_WT"] = "2"
        if SETTINGS.get("require_us", True):
            params["geoId"] = "103644278"
        out.append((words, "https://www.linkedin.com/jobs/search/?" + urllib.parse.urlencode(params)))
        if SETTINGS.get("require_us", True) and SETTINGS.get("allow_brazil", False):
            br = dict(params, geoId="106057199")   # Brazil
            out.append((f"{words} (Brazil)", "https://www.linkedin.com/jobs/search/?" + urllib.parse.urlencode(br)))
    return out


def other_board_links():
    """Built In (recent, remote, US) for each search phrase, plus Wellfound's Product Designer page."""
    out = []
    days = SETTINGS.get("builtin_days", 1)
    for words in SETTINGS.get("linkedin_searches", ["product designer"]):
        q = urllib.parse.urlencode({"search": words.title(), "daysSinceUpdated": days, "city": "", "state": "",
                                    "country": "USA", "allLocations": "true"})
        out.append((f"Built In: {words.title()}", "https://builtin.com/jobs/remote?" + q))
    if SETTINGS.get("wellfound", True):
        out.append(("Wellfound: Product Designer", "https://wellfound.com/role/r/product-designer"))
    return out


def linkedin_box():
    searches = linkedin_job_searches()
    others = other_board_links()
    if not searches:
        return "", ""
    h = ('<div style="background:#f3f5fa;border-radius:10px;padding:12px 14px;margin:6px 0 4px">'
         '<div style="font-size:14px;font-weight:600">Also new on LinkedIn (posted in the last hour)</div>'
         '<div style="margin-top:8px">'
         + "".join(f'<a href="{escape(url)}" style="display:inline-block;border:1px solid #c9cfdc;color:#2f4bd8;'
                   f'padding:6px 12px;border-radius:8px;text-decoration:none;font-size:14px;margin:0 6px 6px 0;'
                   f'background:#fff">{escape(words.title())}</a>' for words, url in searches)
         + '</div>'
         + '<div style="font-size:14px;font-weight:600;margin-top:6px">Other boards (recent, remote)</div>'
         '<div style="margin-top:8px">'
         + "".join(f'<a href="{escape(url)}" style="display:inline-block;border:1px solid #c9cfdc;color:#2f4bd8;'
                   f'padding:6px 12px;border-radius:8px;text-decoration:none;font-size:14px;margin:0 6px 6px 0;'
                   f'background:#fff">{escape(label)}</a>' for label, url in others)
         + '</div></div>')
    t = ("\nALSO NEW ON LINKEDIN (posted in the last hour)\n" + "\n".join(f"  {w}: {u}" for w, u in searches)
         + "\n\nOTHER BOARDS (recent, remote)\n" + "\n".join(f"  {l}: {u}" for l, u in others) + "\n")
    return h, t


def job_html(j):
    bits = [escape(j["company"])]
    if j["location"]:
        bits.append(escape(j["location"]))
    if j["posted"]:
        bits.append(age(j["posted"]))
    extra = ""
    if j.get("pay"):
        extra += f'<div style="color:#3b4255;font-size:14px;margin-top:2px">Pay: {escape(str(j["pay"]))}</div>'
    if j.get("note"):
        extra += f'<div style="color:#8a5a00;font-size:14px;margin-top:2px">{escape(j["note"])}</div>'
    if match_analysis:
        if j.get("analysis"):
            extra += match_analysis.render_html(j["analysis"])
        elif j.get("analysis_note"):
            extra += match_analysis.render_note_html(j["analysis_note"])
    return (f'<tr><td style="padding:14px 0;border-bottom:1px solid #e3e6ee">'
            f'<a href="{escape(j["url"])}" style="font-size:17px;font-weight:600;color:#2f4bd8;text-decoration:none">'
            f'{escape(j["title"])}</a>'
            f'<div style="color:#5d6478;font-size:14px;margin-top:2px">{" &nbsp;|&nbsp; ".join(bits)}</div>{extra}'
            f'<div style="margin-top:8px"><a href="{escape(j["url"])}" style="display:inline-block;background:#2f4bd8;'
            f'color:#fff;padding:7px 14px;border-radius:8px;text-decoration:none;font-size:14px">Open and apply</a>'
            + "".join(f' <a href="{escape(url)}" style="display:inline-block;border:1px solid #c9cfdc;color:#2f4bd8;'
                      f'padding:6px 12px;border-radius:8px;text-decoration:none;font-size:14px;margin-left:6px">'
                      f'{escape(label)}</a>' for label, url in extra_links(j) + linkedin_links(j["company"]))
            + '</div></td></tr>')


def job_text(j):
    parts = [f"{j['title']} at {j['company']}", f"  {j['location']}" if j["location"] else None,
             f"  {age(j['posted'])}" if j["posted"] else None,
             f"  Pay: {j['pay']}" if j.get("pay") else None,
             f"  Note: {j['note']}" if j.get("note") else None,
             (match_analysis.render_text(j["analysis"]) if j.get("analysis")
              else match_analysis.render_note_text(j["analysis_note"]) if j.get("analysis_note") else None)
             if match_analysis else None,
             f"  {j['url']}"]
    parts += [f"  {label}: {url}" for label, url in extra_links(j) + linkedin_links(j["company"])]
    return "\n".join(p for p in parts if p)


def section(title, intro, jobs):
    if not jobs:
        return "", ""
    h = (f'<h2 style="font-size:18px;margin:26px 0 4px">{escape(title)}</h2>'
         f'<p style="color:#5d6478;margin:0 0 6px;font-size:14px">{escape(intro)}</p>'
         f'<table style="width:100%;border-collapse:collapse">{"".join(job_html(j) for j in jobs)}</table>')
    t = f"\n{title.upper()}\n{intro}\n\n" + "\n\n".join(job_text(j) for j in jobs) + "\n"
    return h, t


def build_email(new, already, failed, problems, first_run, total):
    if first_run:
        subject = f"Job watcher is set up: {len(already)} matching role{'s' if len(already) != 1 else ''} open right now"
        lead = (f"Your job watcher is working. It checked {total - len(failed)} companies. "
                f"From now on you'll get an email only when a new matching role appears.")
    else:
        listed = new or already
        names = list(dict.fromkeys([j["company"] for j in listed if not is_job_board(j)]
                                   + [j["company"] for j in listed if is_job_board(j)]))
        shown = ", ".join(names[:3]) + (f" +{len(names) - 3} more" if len(names) > 3 else "")
        n = len(new)
        subject = (f"{n} new design role{'s' if n != 1 else ''}: {shown}" if new
                   else f"Recent design roles at newly added companies: {shown}")
        lead = "Apply soon while the list of applicants is still short." if new else ""

    boards = [j for j in new if is_job_board(j)]
    h1, t1 = section("New since the last check", "These just appeared.", [j for j in new if not is_job_board(j)])
    hb, tb = section("From job boards",
                     "Reposted by job boards like Jobgether, which often hide the real company. "
                     "Worth a look, but you may already have the original from another alert.", boards)
    h2, t2 = section("Already open" if first_run else "At companies just added to your watch list",
                     "These were posted before the watcher started checking these companies, "
                     "so they aren't brand new, but they're recent enough to be worth a look.", already)
    fix_h = fix_t = ""
    if failed or problems:
        items = [f"{ats} {slug}: {err}" for (ats, slug), err in failed] + problems
        fix_h = ('<h2 style="font-size:16px;margin:26px 0 4px">Couldn’t check</h2>'
                 '<p style="color:#5d6478;margin:0 0 6px;font-size:14px">Fix or remove these lines in companies.txt. '
                 'The rest of your list is still being watched.</p><ul style="color:#5d6478;font-size:14px">'
                 + "".join(f"<li>{escape(i)}</li>" for i in items) + "</ul>")
        fix_t = "\nCOULDN'T CHECK (fix or remove in companies.txt)\n" + "\n".join(f"- {i}" for i in items) + "\n"
    if first_run and not already:
        h2 = ('<p style="font-size:15px">No matching roles are open right now at the companies on your list. '
              'You’ll hear from the watcher as soon as one appears.</p>')
        t2 = "\nNo matching roles are open right now. You'll get an email as soon as one appears.\n"

    li_h, li_t = linkedin_box()
    html = (f'<div style="font-family:-apple-system,Segoe UI,Helvetica,Arial,sans-serif;max-width:640px;'
            f'color:#1b2030;line-height:1.45"><p style="font-size:15px">{escape(lead)}</p>'
            f'{li_h}{h1}{h2}{hb}{fix_h}</div>')
    text = f"{lead}\n{li_t}{t1}{t2}{tb}{fix_t}"
    return subject, text, html


def send_email(subject, text, html):
    sender = os.environ.get("GMAIL_ADDRESS", "").strip()
    password = os.environ.get("GMAIL_APP_PASSWORD", "").replace(" ", "").strip()
    to = os.environ.get("ALERT_TO", "").strip() or sender
    if DRY_RUN:
        print(f"[dry run] Would email {to or '(no address)'}:\nSubject: {subject}\n\n{text}")
        return
    if not sender or not password:
        sys.exit("Missing GMAIL_ADDRESS or GMAIL_APP_PASSWORD. Add them under Settings > Secrets and variables > Actions.")
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, f"Job watcher <{sender}>", to
    msg.set_content(text)
    msg.add_alternative(html, subtype="html")
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl.create_default_context()) as s:
        s.login(sender, password)
        s.send_message(msg)
    print(f"Emailed {to}: {subject}")


# ---------------------------------------------------------------- main

REPEAT_DAYS = 30       # don't email the same title at the same company again within this many days
LOCATION_WORDS = {"remote", "us", "usa", "united", "states", "america", "north", "hybrid", "onsite", "on", "site",
                  "anywhere", "only", "based"}


def is_job_board(j):
    """Roles reposted by job boards (like Jobgether), which often hide the real company."""
    company = (j.get("company") or "").lower()
    return any(b.lower() in company for b in SETTINGS.get("job_board_companies", ["jobgether"]))


def repeat_key(j):
    """Same company + same title (ignoring job codes and location words) counts as the same role."""
    def norm(text):
        text = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", (text or "").lower())
        words = re.sub(r"[^a-z0-9]+", " ", text).split()
        return " ".join(w for w in words if w not in LOCATION_WORDS and not w.isdigit())
    key = f"{norm(j['company'])}|{norm(j['title'])}"
    if is_job_board(j):        # job boards hide the company, so the location helps tell roles apart
        key += "|" + norm(j.get("location"))
    return key


RECENT_DAYS = 7        # for newly found companies, still mention roles posted this recently
MAX_RECENT_LISTED = 60
DROP_AFTER_404S = 3    # auto-found companies are dropped after this many "not found" checks in a row


def norm_name(text):
    return re.sub(r"[^a-z0-9]+", "", re.sub(r"\(.*?\)|\b(inc|llc|ltd|corp|co|gmbh|labs?|hq)\b\.?", "", (text or "").lower()))


ATS_BOARD_URLS = {
    "greenhouse": "https://job-boards.greenhouse.io/{}", "lever": "https://jobs.lever.co/{}",
    "ashby": "https://jobs.ashbyhq.com/{}", "workable": "https://apply.workable.com/{}",
    "smartrecruiters": "https://jobs.smartrecruiters.com/{}", "recruitee": "https://{}.recruitee.com",
    "bamboohr": "https://{}.bamboohr.com/careers", "breezy": "https://{}.breezy.hr",
    "rippling": "https://ats.rippling.com/{}/jobs",
}


def add_direct_links(results, jobs):
    """Job boards often ask you to sign up before showing the apply link. For their roles, this finds the same
    role on the company's own job page (from the companies the watcher already checks), or at least the
    company's job page, and always adds a Google search that usually lands on the real posting."""
    by_role, by_company = {}, {}
    for (ats, slug, source), found, err in results:
        if err or ats in ("board", "hn"):
            continue
        board_url = ATS_BOARD_URLS.get(ats, "").format(slug) if ats in ATS_BOARD_URLS else None
        names = {norm_name(slug), norm_name(pretty(slug))}
        for j in found:
            names.add(norm_name(j["company"]))
            by_role.setdefault((norm_name(j["company"]), norm_name(j["title"])), j["url"])
        for n in names:
            if n and board_url:
                by_company.setdefault(n, board_url)
    for j in jobs:
        if not j.get("board"):
            continue
        j["board_url"] = j["url"]
        board_note = f"Found on {j['board']}."
        c, t = norm_name(j["company"]), norm_name(j["title"])
        direct = by_role.get((c, t))
        if not direct:   # same company, title written a little differently ("Senior Product Designer, Growth")
            direct = next((u for (rc, rt), u in by_role.items() if rc == c and rt and (rt in t or t in rt)), None)
        if direct:
            j["url"], j["direct"] = direct, True
            board_note += " Open and apply goes straight to the company's own posting."
        else:
            if by_company.get(c):
                j["company_jobs"] = by_company[c]
            board_note += (" It may ask you to sign up. To skip that, use the "
                           + ("company job page or Find on company site buttons." if j.get("company_jobs")
                              else "Find on company site button."))
        j["note"] = f"{j['note']} {board_note}" if j.get("note") else board_note
        q = f'"{j["company"]}" "{j["title"]}" apply'
        j["google"] = "https://www.google.com/search?" + urllib.parse.urlencode({"q": q})


def extra_links(j):
    """Buttons shown under a job board role, after Open and apply."""
    out = []
    if j.get("board"):
        if j.get("company_jobs"):
            out.append((f"{j['company']} job page", j["company_jobs"]))
        if j.get("google") and not j.get("direct"):
            out.append(("Find on company site", j["google"]))
        if j.get("direct") and j.get("board_url"):
            out.append((f"Listing on {j['board']}", j["board_url"]))
    return out


def main():
    companies, problems = load_companies()
    if not companies:
        sys.exit("companies.txt has no companies in it yet.")
    first_run = not SEEN_FILE.exists()
    state = load_state()
    known_companies = set(state.get("companies", []))
    seen = state.setdefault("jobs", {})
    fails = state.setdefault("fails", {})
    dropped = set(state.get("dropped", []))

    emailed = state.setdefault("emailed", {})   # repeat_key -> when it was last emailed
    repeat_cutoff = NOW - timedelta(days=REPEAT_DAYS)
    keys_this_run = set()
    repeats = 0
    SEEN_IDS.update(seen)
    board_last = state.setdefault("board_last", {})   # when each job board was last checked
    def board_due(c):
        if c[0] != "board":
            return True
        last = parse_time(board_last.get(c[1]))
        return not last or NOW - last >= timedelta(minutes=BOARDS[c[1]][1] - 5)
    to_check = [c for c in companies
                if not (c[2] == "discovered" and f"{c[0]}:{c[1].lower()}" in dropped) and board_due(c)]
    with ThreadPoolExecutor(max_workers=24) as pool:
        results = list(pool.map(check_company, to_check))

    new, already, failed = [], [], []
    manual_total = sum(1 for c in companies if c[2] == "manual")
    recent_cutoff = NOW - timedelta(days=RECENT_DAYS)
    max_age = int(SETTINGS.get("max_age_days", 0) or 0)
    age_cutoff = NOW - timedelta(days=max_age) if max_age > 0 else None
    for (ats, slug, source), jobs, err in results:
        key = f"{ats}:{slug.lower()}"
        if err and source == "extra":
            print(f"Couldn't check {ats} {slug}: {err}")
        if err:
            if source == "manual":
                failed.append(((ats, slug), str(err)))
                print(f"Couldn't check {ats} {slug}: {err}")
            elif source == "discovered" and isinstance(err, NotFound):
                fails[key] = fails.get(key, 0) + 1
                if fails[key] >= DROP_AFTER_404S:
                    dropped.add(key)
                    fails.pop(key, None)
            continue
        fails.pop(key, None)
        if ats == "board":
            board_last[slug] = NOW.isoformat()
        newly_added = key not in known_companies
        quiet = newly_added and source == "discovered" and not first_run
        for job in jobs:
            if job["id"] in seen:
                seen[job["id"]] = NOW.isoformat()  # still open; refresh so it isn't pruned
                continue
            if age_cutoff and job["posted"] and job["posted"] < age_cutoff:
                seen[job["id"]] = NOW.isoformat()  # too old: remember it so it never comes back, but don't email
                continue
            ok, note = matches(job)
            if not ok:
                continue
            job["note"] = note
            seen[job["id"]] = NOW.isoformat()
            rk = repeat_key(job)
            last = parse_time(emailed.get(rk))
            if rk in keys_this_run or (last and last > repeat_cutoff):
                repeats += 1      # same role reposted, or listed twice: remember it, but don't email it again
                continue
            keys_this_run.add(rk)
            if quiet:
                # A company the finder just added: only mention roles that are still fresh.
                if job["posted"] and job["posted"] >= recent_cutoff:
                    already.append(job)
            elif first_run or newly_added:
                if source == "manual" or (job["posted"] and job["posted"] >= recent_cutoff):
                    already.append(job)
            else:
                new.append(job)
        known_companies.add(key)

    already_shown = already[:MAX_RECENT_LISTED]
    for j in new + already_shown:
        emailed[repeat_key(j)] = NOW.isoformat()
    state["emailed"] = {k: v for k, v in emailed.items() if parse_time(v) and parse_time(v) > repeat_cutoff}

    cutoff = NOW - timedelta(days=120)
    state["jobs"] = {k: v for k, v in seen.items() if parse_time(v) and parse_time(v) > cutoff}
    state["companies"] = sorted(known_companies)
    state["dropped"] = sorted(dropped)
    state["fails"] = fails

    sort_key = lambda j: j["posted"] or datetime.min.replace(tzinfo=timezone.utc)
    new.sort(key=sort_key, reverse=True)
    already.sort(key=sort_key, reverse=True)
    already = already[:MAX_RECENT_LISTED] if len(already) > MAX_RECENT_LISTED else already
    counts = {"manual": manual_total, "manual_ok": manual_total - len(failed),
              "discovered": sum(1 for c in to_check if c[2] == "discovered"), "dropped": len(dropped)}
    print(f"Checked {len(to_check)} companies ({counts['discovered']} found automatically). "
          f"New: {len(new)}. Already open: {len(already)}. Repeats skipped: {repeats}.")

    add_direct_links(results, new + already)
    if (first_run or new or already) and match_analysis:
        try:
            direct = [j for j in new + already if not is_job_board(j)]
            boards = [j for j in new + already if is_job_board(j)]
            match_analysis.analyze_jobs(direct + boards)   # real companies first; skips quietly if not set up
        except Exception as e:
            print(f"Match analysis skipped: {e}")
    if first_run or new or already:
        send_email(*build_email(new, already, failed, problems, first_run, len(to_check)))
    if not DRY_RUN:
        save_state(state, failed, problems, counts)


if __name__ == "__main__":
    main()
