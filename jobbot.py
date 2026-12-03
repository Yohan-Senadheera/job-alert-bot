"""Personal job alert bot: polls Sri Lankan job sources, filters for
entry-level telecom / EEE roles and sends new matches to Telegram.

Usage:
  python jobbot.py            one polling run (Task Scheduler calls this)
  python jobbot.py --setup    find the Telegram chat id after messaging the bot
  python jobbot.py --test     send a test message
  python jobbot.py --dry      run without sending or saving (prints matches)
"""
import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote_plus

import requests
from bs4 import BeautifulSoup

import fit
import sources_extra as extra
import sources_remote as remote

HERE = Path(__file__).resolve().parent
CFG = json.loads((HERE / "config.json").read_text(encoding="utf-8"))
# JOBBOT_ONLY=xpress runs a single source with its own state file. The laptop does
# this for xpress.jobs, which blocks GitHub's servers; the cloud runs everything else.
ONLY = os.environ.get("JOBBOT_ONLY", "").strip()
SEEN_FILE = HERE / (f"seen_{ONLY}.json" if ONLY else "seen.json")
LOG_FILE = HERE / "jobbot.log"
SL_TZ = timezone(timedelta(hours=5, minutes=30))
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/128.0 Safari/537.36"}
S = requests.Session()
S.headers.update(UA)


def log(msg):
    line = f"{datetime.now(SL_TZ):%Y-%m-%d %H:%M:%S} {msg}"
    print(line)
    with LOG_FILE.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def load_env():
    # GitHub Actions passes these as environment variables; locally they come from .env
    env = {k: v for k, v in os.environ.items() if k.startswith(("TELEGRAM_", "CHAT_", "GEMINI_", "PARTNER_"))}
    p = HERE / ".env"
    if p.exists():
        for ln in p.read_text(encoding="utf-8").splitlines():
            if "=" in ln and not ln.strip().startswith("#"):
                k, v = ln.split("=", 1)
                env[k.strip()] = v.strip()
    return env


ENV = load_env()


# ---------- matching ----------

def _rx(words):
    # an optional trailing "s" so "data communication" also matches "Data Communications"
    return [re.compile(r"(?<![a-z0-9])" + re.escape(w.strip().lower()) + r"s?(?![a-z0-9])")
            for w in words if w.strip()]


class Profile:
    def __init__(self, key, p):
        self.key, self.label, self.send_to = key, p["label"], p["send_to"]
        self.strong = _rx(p["strong_keywords"])
        self.general = _rx(p["general_keywords"])
        self.companies = _rx(p["telecom_companies"])
        self.role = _rx(p["company_role_words"])
        self.excl = _rx(p["exclude_title_words"])
        self.career_names = set(p.get("career_pages", {}))
        # pages with many non-tech posts (banks): only lines whose title matches this person's keywords
        self.filtered_names = set(p.get("filtered_career_pages", {}))
        self.caution = _rx(p.get("caution_words", []))
        self.priority = _rx(p.get("priority_keywords", []))
        self.broad = _rx(p.get("broad_keywords", []))
        self.near = _rx(p.get("near_places", []))
        self.perks = _rx(p.get("transport_words", []))
        self.near_label = p.get("near_label", "Near home or on the train line")

    def commute(self, job, text):
        """Flags for the alert: office near home or on the train line, and transport offered."""
        where = (job.get("location", "") + " " + job["title"]).lower()
        body = (text or "").lower()
        return any_hit(self.near, where) or any_hit(self.near, body), any_hit(self.perks, body)

    def classify(self, job):
        """Return 'top', 'strong', 'general', 'caution' or None for this person."""
        filtered = job.get("career") and job["company"] in self.filtered_names
        if job.get("career") and job["company"] not in self.career_names and not filtered:
            return None
        if job.get("only") and job["only"] != self.key:
            return None
        title = job["title"].lower()
        comp = job.get("company", "").lower()
        where = (job.get("location", "") + " " + title).lower()
        if any_hit(self.excl, title) or any_hit(EXCL_LOC, where):
            return None
        lvl = None
        if job.get("career") and not filtered:
            # a new job-like line on a company careers page: alert unless excluded above
            return "top" if any_hit(self.priority, title) else "strong"
        if any_hit(self.priority, title):
            lvl = "top"  # this person's first-choice field (e.g. datacom)
        elif any_hit(self.strong, title) or (any_hit(self.companies, comp) and any_hit(self.role, title)):
            lvl = "strong"
        elif any_hit(self.general, title):
            lvl = "general"
        elif any_hit(self.broad, title):
            lvl = "broad"  # any engineer role; only sent when the AI rates the fit well
        if lvl and any_hit(self.caution, title):
            lvl = "caution"  # still sent, but last and flagged (site visits / shifts likely)
        return lvl


# the second profile's label and description come from the environment (a secret on GitHub, .env locally)
if "partner" in CFG["profiles"]:
    CFG["profiles"]["partner"]["label"] = ENV.get("PARTNER_LABEL", CFG["profiles"]["partner"]["label"])
    CFG["profiles"]["partner"]["summary"] = ENV.get("PARTNER_SUMMARY", CFG["profiles"]["partner"].get("summary", ""))

PROFILES = [Profile(k, v) for k, v in CFG["profiles"].items()]
EXCL_LOC = _rx(CFG["exclude_locations"])


def union(field):
    out = []
    for p in CFG["profiles"].values():
        items = p.get(field, [])
        for x in (items.items() if isinstance(items, dict) else items):
            if x not in out:
                out.append(x)
    return out


def any_hit(rxs, text):
    return any(r.search(text) for r in rxs)


# ---------- sources ----------

def fetch_topjobs(url):
    """topjobs.lk is slow or unreachable from GitHub's servers at times, so after two direct
    tries the page is fetched through r.jina.ai, which returns the same HTML."""
    for attempt in range(2):
        try:
            text = S.get(url, timeout=(15, 40)).text
            if "createAlert" in text:
                return text
            log(f"topjobs: direct page had no job rows ({len(text)} bytes)")
        except requests.exceptions.RequestException as ex:
            log(f"topjobs: direct fetch {type(ex).__name__}")
        time.sleep(5)
    log("topjobs: using r.jina.ai")
    try:
        r = S.get("https://r.jina.ai/" + url, timeout=100,
                  headers={"X-Return-Format": "html", "X-Engine": "direct", "X-Timeout": "60"})
        if r.ok and "createAlert" in r.text:
            return r.text
        log(f"topjobs: r.jina.ai gave HTTP {r.status_code}")
    except requests.exceptions.RequestException as ex:
        log(f"topjobs: r.jina.ai {type(ex).__name__}")
    browser = _browser()
    if browser:
        log("topjobs: using headless browser")
        try:
            text = _render(url, browser, wait_ms=15000)
            if "createAlert" in text:
                return text
            log(f"topjobs: browser page had no job rows ({len(text)} bytes)")
        except (subprocess.TimeoutExpired, OSError) as ex:
            log(f"topjobs: browser {type(ex).__name__}")
    raise RuntimeError("topjobs: no way to fetch " + url)


def src_topjobs():
    out = []
    cats = union("topjobs_categories")
    for fa in cats:
        url = f"https://www.topjobs.lk/applicant/vacancybyfunctionalarea.jsp?FA={fa}"
        try:
            soup = BeautifulSoup(fetch_topjobs(url), "html.parser")
        except Exception as ex:
            log(f"topjobs {fa}: {type(ex).__name__}: {ex}")
            continue
        for tr in soup.find_all("tr", onclick=re.compile("createAlert")):
            m = re.search(r"createAlert\('\d+','(\w+)','(\d+)','(\w+)'", tr["onclick"])
            if not m:
                continue
            ac, jc, ec = m.groups()
            h2, h1 = tr.find("h2"), tr.find("h1")
            tds = tr.find_all("td", recursive=False)
            out.append({
                "id": f"topjobs:{jc}",
                "title": h2.get_text(" ", strip=True) if h2 else "",
                "company": h1.get_text(" ", strip=True) if h1 else "",
                "closing": tds[5].get_text(strip=True) if len(tds) > 5 else "",
                "location": tds[6].get_text(strip=True) if len(tds) > 6 else "",
                "url": f"https://www.topjobs.lk/employer/JobAdvertismentServlet?ac={ac}&jc={jc}&ec={ec}",
                "source": "topjobs",
            })
    return out


def src_xpress():
    out = []
    for page in range(1, 41):
        r = S.get(f"https://xpress.jobs/api/jobs/searchJobs?page={page}", timeout=30,
                  headers={"Accept": "application/json, text/plain, */*",
                           "Referer": "https://xpress.jobs/jobs"})
        if "json" not in r.headers.get("content-type", ""):
            raise RuntimeError(f"HTTP {r.status_code} {r.headers.get('content-type')} {r.text[:120]!r}")
        data = r.json()
        if not data:
            break
        for j in data:
            exp = (j.get("expiryDateOnWebsite") or "")[:10]
            out.append({
                "id": f"xpress:{j['jobId']}",
                "title": j.get("jobTitle", ""),
                "company": j.get("organizationName", ""),
                "location": (j.get("locations") or "").strip(),
                "closing": exp,
                "url": f"https://xpress.jobs/jobs/view/{j['jobId']}",
                "source": "xpress.jobs",
            })
        time.sleep(0.5)
    return out


def src_ikman():
    out = []
    for q in ["engineer", "telecom", "trainee engineer"]:
        r = S.get(f"https://ikman.lk/en/ads/sri-lanka/jobs?query={quote_plus(q)}", timeout=30)
        m = re.search(r"window.initialData = (\{.*?\})\s*</script>", r.text, re.S)
        if not m:
            continue
        ads = json.loads(m.group(1))["serp"]["ads"]["data"]["ads"]
        for a in ads:
            out.append({
                "id": f"ikman:{a['id']}",
                "title": a.get("title", ""),
                "company": a.get("details", ""),
                "location": a.get("description", ""),
                "closing": "",
                "url": f"https://ikman.lk/en/ad/{a['slug']}",
                "source": "ikman",
            })
    return out


LI_STATE = {"offset": 0}


def li_search(q, tpr):
    # "DevOps @ Kandy" searches only that area (config "linkedin_geos" maps the place to LinkedIn's geoId);
    # a plain place name in "location" is ignored by LinkedIn and gives all of Sri Lanka
    q, _, place = q.partition(" @ ")
    geo = CFG.get("linkedin_geos", {}).get(place.strip().lower())
    where = f"geoId={geo}&distance=25" if geo else "location=Sri%20Lanka"
    url = ("https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
           f"?keywords={quote_plus(q.strip())}&{where}&f_TPR={tpr}&start=0")
    for attempt in range(2):  # LinkedIn answers 429 when asked too often: wait, then try once more
        r = S.get(url, timeout=30)
        if r.status_code != 429:
            break
        time.sleep(25)
    return r


def src_linkedin():
    # LinkedIn rate-limits cloud IPs. The core searches (config "linkedin_pinned") run on every pass and look at
    # the last 24 hours, so a new post is found within about 30 minutes. The other searches rotate in slices of
    # "linkedin_per_run" and look at the past week, so nothing is missed between slices.
    out = []
    pinned = CFG.get("linkedin_pinned", [])
    rotating = [q for q in union("linkedin_queries") if q not in pinned]
    n = CFG.get("linkedin_per_run", 5)
    start = LI_STATE["offset"] % max(len(rotating), 1)
    batch = [(q, "r86400") for q in pinned] + [(q, "r604800") for q in (rotating + rotating)[start:start + n]]
    LI_STATE["offset"] = start + n
    for q, tpr in batch:
        r = li_search(q, tpr)
        if r.status_code != 200:
            log(f"linkedin '{q}' -> HTTP {r.status_code}")
            time.sleep(15)
            continue
        soup = BeautifulSoup(r.text, "html.parser")
        for card in soup.select("div.base-card"):
            urn = card.get("data-entity-urn", "")
            jid = urn.rsplit(":", 1)[-1]
            t = card.select_one(".base-search-card__title")
            c = card.select_one(".base-search-card__subtitle")
            loc = card.select_one(".job-search-card__location")
            a = card.select_one("a.base-card__full-link")
            if not (jid and t):
                continue
            out.append({
                "id": f"linkedin:{jid}",
                "title": t.get_text(" ", strip=True),
                "company": c.get_text(" ", strip=True) if c else "",
                "location": loc.get_text(" ", strip=True) if loc else "",
                "closing": "",
                "url": (a["href"].split("?")[0] if a else f"https://www.linkedin.com/jobs/view/{jid}"),
                "source": "LinkedIn",
            })
        time.sleep(6)
    return out


JOBWORDS = re.compile(r"\b(engineer|executive|officer|manager|analyst|specialist|intern|trainee|associate|"
                      r"technician|consultant|administrator|developer|lead|coordinator|architect)\b", re.I)
NOT_JOB = re.compile(r"@|https?:|resume|degree in|diploma in|qualification|identify|generate|responsib|"
                     r"certifications? in|e\.g\.|results\s*:", re.I)


DIALOG_PORTAL = "https://hcmcloud.dialog.lk/CareerPortal/Careers?q=bEopnWmcv9llMiBG3zygOw%3D%3D"


def src_dialog():
    """Dialog's own career portal (MiHCM): every vacancy with closing date and description."""
    r = S.get(DIALOG_PORTAL, timeout=40)
    soup = BeautifulSoup(r.text, "html.parser")
    out = []
    for d in soup.select("div.hcm-jpp-job"):
        name = d.select_one(".hcm-jpp-name")
        if not name:
            continue
        loc = d.select_one(".hcm-jpp-location")
        close = d.select(".hcm-jpp-closing_date span")
        desc = d.find("input", id="hcm-jpp-description")
        text = BeautifulSoup(desc["value"], "html.parser").get_text(" ", strip=True) if desc else ""
        out.append({
            "id": f"dialog:{d.get('data-rrf-code') or d.get('data-id')}",
            "title": name.get_text(" ", strip=True),
            "company": (d.select_one(".hcm-jpp-company") or name).get_text(" ", strip=True),
            "location": loc.get_text(" ", strip=True) if loc else "",
            "closing": close[-1].get_text(strip=True) if close else "",
            "url": DIALOG_PORTAL,
            "source": "Dialog careers",
            "desc": text,
        })
    return out


MOBITEL_CAREER = "https://sltmobitel.lk/career?page={}&lan=en"


def _browser():
    """A headless-capable Chrome/Edge: $CHROME_BIN, then common names and install paths."""
    cands = [os.environ.get("CHROME_BIN", "")]
    cands += [shutil.which(n) or "" for n in ("google-chrome", "chromium", "chromium-browser", "msedge")]
    cands += [r"C:\Program Files\Google\Chrome\Application\chrome.exe",
              r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"]
    return next((c for c in cands if c and os.path.exists(c)), None)


def _render(url, browser, wait_ms=25000):
    """Page HTML after its scripts ran (the site builds its job list in the browser)."""
    with tempfile.TemporaryDirectory() as profile:
        res = subprocess.run(
            [browser, "--headless=new", "--disable-gpu", "--no-sandbox", f"--user-data-dir={profile}",
             f"--virtual-time-budget={wait_ms}", "--dump-dom", url],
            capture_output=True, timeout=150)
    return res.stdout.decode("utf-8", "ignore")


def _mobitel_page(n, browser):
    html_ = ""
    for attempt in (1, 2):  # a slow render sometimes comes back before the list is drawn
        try:
            html_ = _render(MOBITEL_CAREER.format(n), browser, wait_ms=25000 + 15000 * (attempt - 1))
        except (subprocess.TimeoutExpired, OSError) as ex:
            log(f"mobitel page {n}: {type(ex).__name__}")
            continue
        if "New Post" in html_:
            break
    soup = BeautifulSoup(html_, "html.parser")
    pages = [int(b.get_text(strip=True)) for b in soup.select(".v-pagination button, .v-pagination li")
             if b.get_text(strip=True).isdigit()]
    rows = []
    for chunk in html_.split("New Post")[1:]:
        lines = [l for l in BeautifulSoup(chunk.split("View More")[0], "html.parser").get_text("\n").split("\n")
                 if l.strip()]
        if len(lines) >= 2:
            rows.append(([l.strip() for l in lines]))
    return n, rows, max(pages, default=0)


def src_mobitel():
    """sltmobitel.lk/career builds its list in the browser, so each page is rendered headless."""
    browser = _browser()
    if not browser:
        log("mobitel: no Chrome/Edge found, skipped")
        return []
    _, first, last = _mobitel_page(1, browser)
    last = min(max(last, 1), 10)
    pages = {1: first}
    if last > 1:
        with ThreadPoolExecutor(max_workers=3) as ex:
            for n, rows, _ in ex.map(lambda p: _mobitel_page(p, browser), range(2, last + 1)):
                pages[n] = rows
    for n in range(1, last + 1):  # a page whose list was not drawn in time is rendered again
        for _ in range(2):
            if pages.get(n):
                break
            pages[n] = _mobitel_page(n, browser)[1]
    out, seen = [], set()
    for rows in pages.values():
        for lines in rows:
            title, company = lines[0], lines[1] if len(lines) > 1 else "Mobitel"
            where = lines[2] if len(lines) > 2 else ""
            closing = next((l.split(":", 1)[1].strip() for l in lines if l.startswith("Closing Date")), "")
            key = (title.lower(), where.lower())
            if key in seen:
                continue
            seen.add(key)
            out.append({
                "id": "mobitel:" + hashlib.sha1("|".join(key).encode()).hexdigest()[:16],
                "title": title,
                "company": "SLT-Mobitel (SLT)" if company.strip().upper() == "SLT" else "SLT-Mobitel (Mobitel)",
                "location": where,
                "closing": closing,
                "url": MOBITEL_CAREER.format(1),
                "source": "Mobitel careers",
            })
    return out


def src_slt():
    """careers.slt.lk: SLT-Mobitel's application portal, one link per open intake."""
    for attempt in range(3):  # the portal sometimes refuses GitHub's servers for a moment
        try:
            r = S.get("https://careers.slt.lk/", timeout=40)
            break
        except requests.exceptions.ConnectionError:
            if attempt == 2:
                log("slt: portal refused the connection, skipped this run")
                return []
            time.sleep(10 * (attempt + 1))
    soup = BeautifulSoup(r.text, "html.parser")
    out = []
    for a in soup.select("a.joblink"):
        title = a.get_text(" ", strip=True)
        out.append({
            "id": "slt:" + hashlib.sha1(a.get("href", title).encode()).hexdigest()[:16],
            "title": title.title(),
            "company": "SLT-Mobitel (SLT)",
            "location": "",
            "closing": "",
            "url": requests.compat.urljoin("https://careers.slt.lk/", a.get("href", "")),
            "source": "SLT careers",
        })
    return out


def src_career_pages():
    """Company career pages have no common format, so collect the job-like
    text lines and links on each page; a line not seen before is an alert."""
    out = []
    for name, url in union("career_pages") + [x for x in union("filtered_career_pages") if x not in union("career_pages")]:
        try:
            r = S.get(url, timeout=30)
        except requests.exceptions.RequestException as ex:
            log(f"career page {name}: {type(ex).__name__}, skipped this run")
            continue  # one broken site must not stop the other career pages
        soup = BeautifulSoup(r.text, "html.parser")
        for t in soup(["script", "style", "noscript", "nav", "footer", "header"]):
            t.decompose()
        seen_here = set()
        for el in soup.find_all(["a", "h1", "h2", "h3", "h4", "h5", "h6", "li", "td", "strong", "p", "span"]):
            txt = el.get_text(" ", strip=True)
            if not (8 <= len(txt) <= 90) or not JOBWORDS.search(txt) or NOT_JOB.search(txt) or txt in seen_here:
                continue
            seen_here.add(txt)
            link = el.get("href") if el.name == "a" else None
            if link and link.startswith("/"):
                link = url.split("/", 3)[0] + "//" + url.split("/", 3)[2] + link
            out.append({
                "id": "career:" + hashlib.sha1(f"{name}|{txt}".encode()).hexdigest()[:16],
                "title": txt,
                "company": name,
                "location": "",
                "closing": "",
                "url": link if link and link.startswith("http") else url,
                "source": f"{name} careers page",
                "career": True,
            })
    return out


SOURCES = [("topjobs", src_topjobs), ("xpress", src_xpress), ("ikman", src_ikman),
           ("linkedin", src_linkedin), ("dialog", src_dialog), ("mobitel", src_mobitel),
           ("slt", src_slt), ("career pages", src_career_pages),
           ("gazette", lambda: extra.gazette(S)),
           ("workday", lambda: extra.workday(S, CFG.get("workday_portals", {}))),
           ("successfactors", lambda: extra.successfactors(S, CFG.get("successfactors_portals", {}))),
           ("careers-page.com", lambda: remote.careers_page_com(S, CFG.get("careers_page_portals", {}))),
           ("recruitee", lambda: remote.recruitee(S, CFG.get("recruitee_portals", {}))),
           ("smartrecruiters", lambda: remote.smartrecruiters(S, CFG.get("smartrecruiters_portals", {}))),
           ("greenhouse", lambda: remote.greenhouse(S, CFG.get("greenhouse_portals", {}))),
           ("99x", lambda: remote.x99(S)),
           ("rooster", lambda: remote.rooster(S)),
           ("jobhub", lambda: remote.jobhub(S)),
           ("hotjobs", lambda: remote.hotjobs(S, lambda t: any(p.classify({"title": t, "company": "", "location": "", "source": "hotjobs.lk"}) for p in PROFILES))),
           ("itpro", lambda: remote.itpro(S)),
           ("remote", lambda: remote.remote(S, CFG["remote"])),
           ("wso2", lambda: extra.wso2(S)), ("ericsson", lambda: extra.ericsson(S))]
if ONLY:
    SOURCES = [s for s in SOURCES if s[0] == ONLY]
elif os.environ.get("GITHUB_ACTIONS"):
    # xpress.jobs and topjobs.lk refuse GitHub's cloud servers, so the laptop runs them (JOBBOT_ONLY)
    SOURCES = [s for s in SOURCES if s[0] not in ("xpress", "topjobs")]


# sources that always have listings; an empty answer means the site is blocking us or changed
MUST_LIST = {"topjobs", "xpress", "linkedin", "dialog", "mobitel", "gazette", "rooster", "itpro"}


# ---------- telegram ----------

def tg(method, **params):
    tok = ENV.get("TELEGRAM_TOKEN")
    if not tok:
        raise SystemExit("TELEGRAM_TOKEN missing in .env")
    r = requests.post(f"https://api.telegram.org/bot{tok}/{method}", data=params, timeout=30)
    if r.status_code == 429:
        time.sleep(r.json().get("parameters", {}).get("retry_after", 5) + 1)
        r = requests.post(f"https://api.telegram.org/bot{tok}/{method}", data=params, timeout=30)
    r.raise_for_status()
    return r.json()


LISTING_SOURCES = {"xpress.jobs", "Dialog careers", "Mobitel careers", "SLT careers", "LSEG careers", "WSO2 careers",
                   "Ericsson careers", "Sysco LABS careers", "GTN careers", "Port City BPO careers",
                   "Cloud Solutions International careers", "Himalayas (remote)", "Jobicy (remote)",
                   "We Work Remotely (remote)", "IFS careers", "99x careers", "itpro.lk", "rooster.jobs"}


def is_listing_page(job):
    return job.get("career") or job["source"] in LISTING_SOURCES


def chats_for(env_names):
    ids = []
    for n in env_names:
        for c in ENV.get(n, "").split(","):
            if c.strip() and c.strip() not in ids:
                ids.append(c.strip())
    return ids


def send(text, env_names=("CHAT_YOHAN", "CHAT_PARTNER")):
    for chat in chats_for(env_names):
        if chat:
            tg("sendMessage", chat_id=chat.strip(), text=text, parse_mode="HTML",
               disable_web_page_preview="true")
            time.sleep(1.1)


PRIORITY = {"top": "🔴 PRIORITY 1: apply today", "strong": "🔴 PRIORITY 1: apply today",
            "general": "🟠 PRIORITY 2: apply this week", "broad": "🟡 PRIORITY 3: worth a look",
            "caution": "⚪ CHECK THE AD: may involve site or shift work"}


def match_badge(f):
    if not f:
        return ""
    if f["by"] != "AI":
        return "⚪ <b>Match not checked by the AI</b>"
    n = f["fit"]
    word = "Strong match" if n >= 8 else "Good match" if n >= 6 else "Possible match" if n >= 4 else "Weak match"
    dot = "🟢" if n >= 8 else "🟡" if n >= 6 else "🟠" if n >= 4 else "🔴"
    return f"{dot} <b>{word}</b> ({n}/10{'' if f['by'] == 'AI' else ', keyword check'})"


def forget(sent, job):
    """Take a job out of the 'already alerted' record so it is looked at again on the next run."""
    sent.pop(job["id"], None)
    sent.pop("t:" + re.sub(r"\W+", "", (job["title"] + job.get("company", "")).lower()), None)


def fmt(job, level, label, f=None, near=False, transport=False, near_label="Near home or on the train line"):
    e = html.escape
    lines = [f"<b>{e(PRIORITY.get(level, ''))}</b>", f"<i>{e(label)}</i>", "━━━━━━━━━━━━━━",
             f"💼 <b>{e(job['title'])}</b>"]
    if job.get("company"):
        lines.append(f"🏢 {e(job['company'])}")
    if job.get("location"):
        lines.append(f"📍 {e(job['location'])}")
    if near:
        lines.append(f"📌 <b>{e(near_label)}</b>")
    if transport:
        lines.append("🚌 <b>Ad mentions transport</b>")
    if job.get("closing"):
        lines.append(f"⏳ Closes: {e(job['closing'])}")
    if f:
        lines.append("")
        lines.append(match_badge(f))
        if f["by"] != "AI":
            lines.append("⚠️ Not read by the AI this time (quota or no text). Open the ad and check it.")
        elif f.get("why"):
            lines.append(f"✅ {e(f['why'])}")
        if f.get("gap"):
            lines.append(f"⚠️ {e(f['gap'])}")
    lines.append("")
    lines.append(f"🔗 <a href=\"{e(job['url'])}\">Open the job post ({e(job['source'])})</a>")
    return chr(10).join(lines)


# ---------- state ----------

def load_seen():
    st = {}
    if SEEN_FILE.exists():
        st = json.loads(SEEN_FILE.read_text(encoding="utf-8"))
    st.setdefault("sent", {})
    for old in [k for k in st["sent"] if k not in CFG["profiles"]]:  # a profile was renamed
        st["sent"].setdefault("partner", {}).update(st["sent"].pop(old))
    st.setdefault("errors", {})
    return st


def save_seen(st):
    # forget entries older than 60 days so the file stays small
    cutoff = time.time() - 60 * 86400
    st["sent"] = {p: {k: v for k, v in d.items() if v > cutoff} for p, d in st["sent"].items()}
    SEEN_FILE.write_text(json.dumps(st), encoding="utf-8")


# ---------- main ----------

def run(dry=False):
    q = CFG.get("quiet_hours")
    if q and q["from"] <= datetime.now(SL_TZ).hour < q["to"] and not dry:
        log("quiet hours, skipping this run")
        return  # nobody reads alerts at night; jobs posted now are picked up after quiet hours
    st = load_seen()
    LI_STATE["offset"] = st.get("li_offset", 0)
    now = time.time()
    jobs, checked = [], 0
    base_done = set(st.get("base_done", []))
    for name, fn in SOURCES:
        try:
            got = fn()
            if not got and name in MUST_LIST:
                raise RuntimeError("returned no listings")
            jobs += got
            checked += len(got)
            st["errors"].pop(name, None)
            log(f"{name}: {len(got)} listings")
        except Exception as ex:
            n = st["errors"].get(name, 0) + 1
            st["errors"][name] = n
            log(f"{name}: ERROR {ex!r}")
            traceback.print_exc()
            if n == 6 and not dry:  # about 3 hours of failures at 30 min polling
                send(f"⚠️ Job bot: source <b>{html.escape(name)}</b> has failed 6 runs in a row "
                     "(site layout may have changed).", ("CHAT_YOHAN",))

    sources_ok = {j["source"] for j in jobs}
    cap = CFG["max_alerts_per_run"]
    total = 0
    for prof in PROFILES:
        if not chats_for(prof.send_to[:1]):
            log(f"{prof.key}: no chat id set ({prof.send_to[0]}), skipped")
            continue  # wait until this person has started the bot, so they get the intro
        sent = st["sent"].setdefault(prof.key, {})
        intro = not sent  # first run for this person: send what is open now
        matches = []
        digest = {}
        for j in jobs:
            # dedupe on id and on title+company (same job posted on several sites)
            k = "t:" + re.sub(r"\W+", "", (j["title"] + j.get("company", "")).lower())
            if j["id"] in sent or k in sent:
                continue
            lvl = prof.classify(j)
            if not lvl:
                continue
            sent[j["id"]] = sent[k] = now
            if is_listing_page(j) and f"{prof.key}|{j['source']}" not in base_done:
                # first check of a company careers page: its old adverts go in one summary
                digest.setdefault(j["source"], []).append((j, lvl))
                continue
            matches.append((j, lvl))
        matches.sort(key=lambda x: {"top": -1, "strong": 0, "general": 1, "broad": 2, "caution": 3}[x[1]])
        for src in sources_ok:
            if src in LISTING_SOURCES or src.endswith("careers page"):
                base_done.add(f"{prof.key}|{src}")
        if not dry:
            for src, items in digest.items():
                items.sort(key=lambda x: {"top": -1, "strong": 0, "general": 1, "broad": 2, "caution": 3}[x[1]])
                lines = [f"<b>{html.escape(prof.label)}</b>",
                         f"📋 Roles already listed on <b>{html.escape(src)}</b> (first check, so this "
                         "can include older adverts). From now on only new ones are alerted:"]
                for j, lvl in items[:25]:
                    star = "⭐⭐ " if lvl == "top" else ""
                    lines.append(f"• {star}<a href=\"{html.escape(j['url'])}\">{html.escape(j['title'])}</a>")
                send("\n".join(lines), prof.send_to)
        total += len(matches)
        log(f"{prof.key}: {len(matches)} new matches")
        if dry:
            for j, lvl in matches:
                print(f"[{prof.key}/{lvl}] {j['title']} | {j.get('company')} | {j['source']} | {j['url']}")
            continue
        if intro and matches:
            send(f"👋 <b>{html.escape(prof.label)}: job alerts are live.</b> Here are the "
                 f"{min(len(matches), cap)} matching roles open right now. After this, only new ones.",
                 prof.send_to)
        top, n_broad = [], 0
        for m in matches:
            if m[1] == "broad":  # plain engineer titles use AI quota: score at most 12 per run
                n_broad += 1
                if n_broad > 12:
                    forget(sent, m[0])  # not scored this run: look at it again next run
                    continue
            if len(top) < cap:
                top.append(m)
        gcfg = CFG["gemini"]
        items = [(j, *fit.describe(S, j, gcfg["max_desc_chars"])) for j, _ in top]
        fits = fit.score(CFG["profiles"][prof.key], items, st, ENV.get("GEMINI_API_KEY"), gcfg,
                         lambda m: send(m, ("CHAT_YOHAN",)), log)
        order = {"top": -1, "strong": 0, "general": 1, "broad": 2, "caution": 3}
        flags = [prof.commute(j, it[1]) for (j, _), it in zip(top, items)]
        for (j, lvl), f, it, (near, transport) in sorted(
                zip(top, fits, items, flags),
                key=lambda x: (order[x[0][1]], -(x[3][0] or x[3][1]), -x[1]["fit"])):
            # a plain "engineer" title is only sent when the AI rates the fit 5 or more; the broad
            # "general" and "caution" matches are dropped only on a weak fit; telecom/network/RF matches
            # ("strong", "top") are always sent, whatever the years asked
            if lvl == "broad" and f["by"] != "AI":
                forget(sent, j)  # the AI could not read it (quota or error): try again next run
                log(f"{prof.key}: broad role not scored, will retry {j['title']} | {j.get('company')}")
                continue
            if lvl == "broad" and f["fit"] < 5:
                log(f"{prof.key}: dropped broad role, ad does not match ({f['fit']}, {f['by']}) {j['title']} | {j.get('company')}")
                continue
            ai, wk = f["by"] == "AI", f["by"] == "keywords"
            weak_general = lvl in ("general", "caution") and ai and f["fit"] <= 4
            mismatch = lvl in ("strong", "top") and ai and f["fit"] <= 1
            if weak_general or mismatch:
                log(f"{prof.key}: dropped, ad does not match ({f['fit']}) {j['title']} | {j.get('company')}")
                continue
            send(fmt(j, lvl, prof.label, f, near, transport, prof.near_label), prof.send_to)
        rest = len([m for m in matches if m[1] != "broad"]) - cap
        if rest > 0:
            send(f"{html.escape(prof.label)}: ... and {rest} more matches this round.",
                 prof.send_to)
    st["base_done"] = sorted(base_done)
    log(f"checked {checked}, alerts {total}")
    if dry:
        return

    st["today_count"] = st.get("today_count", 0) + total
    today = datetime.now(SL_TZ).strftime("%Y-%m-%d")
    if not ONLY and datetime.now(SL_TZ).hour >= CFG["daily_summary_hour"] and st.get("last_summary") != today:
        broken = ", ".join(st["errors"]) or "none"
        send(f"📊 Daily check-in: job bot is running. {st['today_count']} alerts today. "
             f"Sources with errors: {html.escape(broken)}.")
        st["last_summary"] = today
        st["today_count"] = 0
    st["li_offset"] = LI_STATE["offset"]
    save_seen(st)


def setup():
    res = tg("getUpdates")
    chats = {}
    for u in res.get("result", []):
        m = u.get("message") or u.get("channel_post") or {}
        c = m.get("chat", {})
        if c:
            chats[c["id"]] = c.get("first_name") or c.get("title") or ""
    if not chats:
        print("No messages found. Open the bot in Telegram, press Start / send 'hi', then run --setup again.")
        return
    for cid, nm in chats.items():
        print(f"chat id {cid}  ({nm})")
    print("Put each person's chat id in .env as CHAT_YOHAN=... and CHAT_PARTNER=...")


if __name__ == "__main__":
    a = sys.argv[1:]
    if "--setup" in a:
        setup()
    elif "--fit-test" in a:
        # score two real ads with Gemini and send them to Yohan, to check the key works
        samples = [("yohan", {"id": "linkedin:4477036862", "title": "DevOps Engineer - AI", "company": "IFS",
                              "location": "Colombo", "url": "https://lk.linkedin.com/jobs/view/4477036862",
                              "source": "LinkedIn"}),
                   ("partner", {"id": "topjobs:0001559455", "title": "Engineer - Enterprise Fiber Planning",
                               "company": "Hutch", "location": "Colombo 4",
                               "url": "https://www.topjobs.lk/employer/JobAdvertismentServlet?ac=DEFZZZ&jc=0001559455&ec=DEFZZZ",
                               "source": "topjobs"})]
        st = {}
        for key, j in samples:
            prof = next(p for p in PROFILES if p.key == key)
            item = (j, *fit.describe(S, j, CFG["gemini"]["max_desc_chars"]))
            f = fit.score(CFG["profiles"][key], [item], st, ENV.get("GEMINI_API_KEY"), CFG["gemini"],
                          lambda m: send(m, ("CHAT_YOHAN",)), log)[0]
            log(f"fit-test {key}: {f}")
            send(fmt(j, "strong", prof.label, f) + "\n<i>(fit test)</i>", ("CHAT_YOHAN",))
    elif "--test" in a:
        send("✅ Job bot test message. Alerts will arrive here.")
        print("sent")
    else:
        run(dry="--dry" in a)
