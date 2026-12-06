# bot protection um accept pannum.
# ella url um accept pannum
#1.  use: Wikipedia fallback function
#  RUN this - API MOdel :=> => =>
# set GEMINI_API_KEY=unga_pudhu_key
# set GEMINI_MODEL=gemini-2.5-flash,gemini-2.5-flash-lite
# set ANTHROPIC_API_KEY=
# uvicorn extract_data_bot_protect:app --host 192.168.23.152 --port 8000
# ---------------------------------------------------------------/
import os
import atexit
import difflib
import json
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time as _time
import traceback
from urllib.parse import quote
from fastapi import Body
from urllib.parse import parse_qs, unquote, urljoin, urlparse
from bs4 import BeautifulSoup, Comment
from fastapi import FastAPI, HTTPException, Query
from curl_cffi import requests
from curl_cffi.requests.exceptions import RequestException, Timeout, ConnectionError as _CE
requests.RequestException = RequestException
requests.Timeout = Timeout
requests.ConnectionError = _CE

from fastapi.responses import PlainTextResponse
from pydantic import BaseModel



app = FastAPI(
    title="Advanced Corporate Data Extractor API",
    description="Returns corporate profile, addresses, team members and awards as JSON (any country).",
)


@app.exception_handler(Exception)
async def show_errors(request, exc):
    return PlainTextResponse("".join(traceback.format_exception(type(exc), exc, exc.__traceback__)), status_code=500)


BTN_URL_ATTRS = ("data-href", "data-url", "data-link", "data-redirect", "data-navigate", "data-target-url")
ONCLICK_URL_RE = re.compile(
    r"""(?:location(?:\.href)?\s*=|window\.open\(|location\.assign\(|location\.replace\()\s*['"]([^'"]+)['"]""", re.I)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}
SESSION = requests.Session(impersonate="chrome124")
SESSION.headers.update({"Accept-Language": "en-US,en;q=0.9"})  # User-Agent podaadheenga


class CorporateDataResponse(BaseModel):
    url: str
    mode: str = "rule-based (generic heuristics)"
    pages_crawled: list[str] = []
    data: dict
    diagnostics: dict = {}  # explains why a value came back as null


# =====================================================================
#  Settings (keywords / patterns). Add here so it works for all sites
# =====================================================================
H_TAGS = ["h1", "h2", "h3", "h4", "h5", "h6"]

# Keywords are matched as WHOLE words (plural allowed), so "board" does not match "onboarding",
# "management" does not match "collaborativeworkmanagement", "office" does not match "office-suite".
CATEGORIES = {
    "about": ["about", "about-us", "company", "who-we-are", "who we are", "our-story", "our story", "profile",
              "über uns", "ueber-uns", "unternehmen", "qui-sommes-nous", "quienes-somos", "chi-siamo", "sobre-nos",
              "empresa", "vision", "mission", "values", "history", "overview", "purpose" ,"corporate", "investor", "investors", "investor-relations", "our-company", "company-info"],
    "contact": ["contact", "contact-us", "location", "offices", "our-offices", "reach-us", "find-us",
                "get-in-touch", "kontakt", "standort", "contacto", "contatto", "nous-contacter"],
    "team": ["team", "leadership", "leaders", "board", "board-of-directors", "management", "founder", "founders",
             "directors", "executive", "executives", "our-people", "our people", "vorstand", "geschaeftsfuehrung",
             "geschäftsführung", "equipo", "equipe", "direzione"],
    "awards": ["award", "achievement", "recognition", "accomplishment", "milestone", "certificate",
               "certification", "accreditation", "auszeichnung", "champion", "trophy", "trophies", "accolade",
               "honour", "honor", "excellence", "winner"],
    "legal": ["impressum", "imprint", "legal-notice", "legal notice", "legal", "rechtliches",
              "mentions-legales", "aviso-legal"],
    "downloads": ["download", "brochure", "catalog", "catalogue", "publication", "literature",
                  "datasheet", "collateral", "media-kit", "leaflet", "factsheet", "prospekt", "katalog"],
}
CAT_RX = {
    cat: [(k, re.compile(r"(?<![a-z0-9])" + re.escape(k) + r"(?:s|es)?(?![a-z0-9])")) for k in keys]
    for cat, keys in CATEGORIES.items()
}
COMMON_PATHS = {  # paths to try when no link is found
    "about": ["/about", "/about-us", "/company", "/who-we-are", "/our-story"],
    "contact": ["/contact", "/contact-us", "/contacts", "/locations", "/offices"],
    "team": ["/leadership", "/team", "/management", "/our-team", "/board-of-directors"],
    "awards": ["/awards", "/recognition", "/achievements"],
    "legal": ["/impressum", "/imprint", "/legal-notice"],
    "downloads": ["/downloads", "/download", "/resources", "/brochures", "/catalogue", "/catalog", "/publications"],
}
NEG_PATH = re.compile(
    r"(?<![a-z])(?:news|blog|press|case-?stud\w*|customers?|events?|webinars?|articles?|releases?|podcasts?|"
    r"careers?|jobs?|terms|privacy|cookies?|polic(?:y|ies)|whatsapp|disclaimer|pricing|login|signin|signup)(?![a-z])")
NOISE = re.compile(r"testimonial|quote|review|customer|client|blog|news|press", re.I)
DOC_EXT = (".pdf", ".doc", ".docx", ".ppt", ".pptx", ".xls", ".xlsx")

# Language folders. A page in another language than the home page is skipped (/fr/, /de/, /ar/ ...).
LANG_SEG = re.compile(r"^/([a-z]{2})(?:[-_][a-z]{2})?(?:/|$)")
NON_EN_LANGS = {
    "ar", "bg", "cs", "da", "de", "el", "es", "et", "fa", "fi", "fr", "he", "hi", "hr", "hu", "id", "it", "ja",
    "jp", "ko", "kr", "lt", "lv", "ms", "nl", "no", "pl", "pt", "br", "ro", "ru", "sk", "sl", "sr", "sv", "th",
    "tr", "vi", "zh", "cn", "tw", "ur", "bn", "ta",
}


def page_lang(u):
    m = LANG_SEG.match(urlparse(u).path.lower())
    if not m:
        return None
    code = m.group(1)
    return code if (code == "en" or code in NON_EN_LANGS) else None


AWARD_RE = re.compile(
    r"\b(?:awards?|awarded|winner|won|wins?|champions?|championships?|trophy|trophies|accolades?|"
    r"medal(?:s|list)?|laureate|finalist)\b|"
    r"\b(?:named|recogni[sz]ed|ranked|rated)\b.{0,80}\b(?:best|top|leader|leading|one of|winner|No\.? ?1)\b", re.I)
AWARD_HEAD = re.compile(
    r"(?i)^(?:our\s+)?(?:awards?(?:\s*(?:&|and)\s*\w+)?|champions?|achievements?|recognitions?|accolades|honou?rs|trophies)\b.{0,30}$")
CERT_RE = re.compile(r"\bISO(?:/IEC)?\s*\d{4,5}|\bSOC ?[123]\b|\bcertified\b|\baccredit|\bGDPR\b|\bHIPAA\b", re.I)
CERT_DOC = re.compile(r"certificat|\biso\b|accredit|licen", re.I)
ACH_DOC = re.compile(
    r"award|achievement|recognition|milestone|accomplishment|annual[-_ ]?report|sustainab|\bcsr\b|highlights", re.I)
COLL_DOC = re.compile(r"brochure|catalog|datasheet|data-sheet|whitepaper|white-paper|manual|leaflet|flyer|factsheet|presentation|prospekt|katalog", re.I)

# Address detection: postal codes (US, UK, Canada, Netherlands, Japan) + street words (multi-language)
POSTAL_RE = re.compile(
    r"\b[A-Z]{2}\s+\d{5}(?:-\d{4})?\b|\b[A-Z]{1,2}\d[A-Z\d]?\s*\d[A-Z]{2}\b|\b[A-Z]\d[A-Z]\s?\d[A-Z]\d\b|"
    r"\b\d{4}\s?[A-Z]{2}\b|〒\s*\d{3}-?\d{4}")
POBOX_RE = re.compile(r"\bP\.?\s?O\.?\s?Box\b|\bPost(?:al)? (?:Box|Code)\b", re.I)
NUM_ZIP = re.compile(r"\b\d{4,6}\b")
STREET_RE = re.compile(
    r"\b(?:street|st|avenue|ave|road|rd|boulevard|blvd|drive|dr|lane|way|court|square|plaza|floor|suite|tower|"
    r"building|park|campus|parkway|highway|sector|rue|via|calle|avenida|rua|piazza)\b\.?|"
    r"stra(?:ß|ss)e|straat|gatan|laan|platz|allee|chome|丁目", re.I)
# words that appear in marketing sentences but almost never in a postal address
SENTENCE_WORDS = re.compile(
    r"\b(?:launched|launches|wins?|won|helps?|helping|offers?|provides?|today|platform|customers?|solutions?|"
    r"software|awarded|award|since|welcome|learn|click|read|our|we|you|your|is|are|was|were|has|have|will|that|"
    r"which|who|with)\b", re.I)
GENERIC_TITLE = re.compile(r"^(?:contact|kontakt|contacto|contatto|get in touch|our offices?|offices?|locations?|find us|address|adresse)\b", re.I)
CUT = re.compile(r"\s*[,;|]?\s*\b(?:Phone|Tel|Telephone|Fax|Email|E-mail|Toll Free|Website|Mobile|Call)\b.*$", re.I)
LABELS = [
    ("registered", re.compile(r"registered (?:office|address|seat)|sitz der gesellschaft|firmensitz|si[eè]ge social|domicilio social", re.I)),
    ("hq", re.compile(r"head ?quarters?|head office|corporate (?:office|address)|main office|global office|\bhq\b", re.I)),
    ("rep", re.compile(r"representative office", re.I)),
    ("branch", re.compile(r"branch|regional office|local office|subsidiar", re.I)),
]
LABEL_STRIP = re.compile(
    r"^(?:registered (?:office|address|seat)|sitz der gesellschaft|firmensitz|corporate (?:headquarters|office|address)|head ?quarters?|head office|"
    r"main office|branch office|representative office|regional office)\s*[:\-–]?\s*", re.I)

# People
DESIG = re.compile(
    r"\b(?:chair(?:man|person|woman)?|ceo|cfo|coo|cto|cio|cmo|chief [a-z&]+ officer|managing director|director|"
    r"president|vice president|founder|co-?founder|secretary|partner|geschäftsführer|vorstand|aufsichtsrat|"
    r"directeur|président|presidente|direktor|gerente)\b", re.I)
BOARD_RE = re.compile(r"chair|independent director|non-executive|board member|trustee|aufsichtsrat", re.I)
NOT_NAME = re.compile(r"(?i)^(?:our|the|about|meet|contact|vision|mission|leadership|board|team|management|we|why)\b")
_W = r"(?:(?:van|von|de|der|den|da|di|del|bin|al|el|la|le)\s+)?[A-ZÀ-ÖØ-Þ][\w'’.-]*"
NAME_RE = re.compile(rf"^(?:(?:Dr|Mr|Mrs|Ms|Prof)\.?\s+)?{_W}(?:\s+{_W}){{1,4}}$")

SOCIAL = {
    "facebook.com": "facebook", "twitter.com": "twitter", "x.com": "x", "linkedin.com": "linkedin",
    "instagram.com": "instagram", "youtube.com": "youtube", "youtu.be": "youtube", "github.com": "github",
    "t.me": "telegram", "pinterest.com": "pinterest", "threads.net": "threads", "tiktok.com": "tiktok",
}
BAD_SEG = {"status", "statuses", "posts", "post", "p", "watch", "hashtag", "share", "sharer", "intent", "pulse",
           "feed", "reel", "reels", "photo", "photos", "videos", "events", "groups", "login"}

BOT_PAGE = re.compile(
    r"just a moment|attention required|cf-chl|cf-turnstile|verify you are human|are you a robot|"
    r"access denied|pardon our interruption|px-captcha|datadome|incapsula|request unsuccessful", re.I)


# =====================================================================
#  Helpers + crawling
# =====================================================================
def clean(text):
    text = " ".join((text or "").split())
    return re.sub(r"\s+([.,;:!?])", r"\1", text)  # fixes the "areISO" / "word ." spacing bug


def host(url):
    return urlparse(url).netloc.lower().removeprefix("www.")

def brand_of(u):
    """nike.com / about.nike.com -> 'nike'.  adidas-group.com -> 'adidas-group'."""
    parts = host(u).split(".")
    if len(parts) >= 3 and parts[-2] in ("co", "com", "org", "net", "gov", "ac"):
        return parts[-3]
    return parts[-2] if len(parts) >= 2 else parts[0]

CORP_SUBS = {"www", "about", "corporate", "investors", "investor", "ir", "group", "company"}


def allowed_host(u, base):
    """Same site, or a corporate subdomain (about., corporate., ir. ...), or the same brand on another domain
    (adidas.com -> adidas-group.com). App subdomains like jsrs.<brand>.com are skipped."""
    hu, hb = host(u), host(base)
    if hu == hb:
        return True
    if not brand_of(u).startswith(brand_of(base)):
        return False
    return hu.split(".")[0] in CORP_SUBS or hu.count(".") == hb.count(".")

def nkey(u):
    """www / no-www and trailing slash = same page."""
    return host(u) + urlparse(u).path.rstrip("/").lower()


def walk(obj):
    """Yields every dict found inside the JSON-LD data."""
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            yield from walk(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from walk(v)


DOC_URL_RE = re.compile(
    r"""(?:https?:)?//[^\s"'<>()\\]+?\.(?:pdf|docx?|pptx?|xlsx?)(?=[\s"'<>?#)\\]|$)"""
    r"""|(?<=["'(])/?[\w./%~+@-]+?\.(?:pdf|docx?|pptx?|xlsx?)(?=[?#"'\s)<])""", re.I)


def is_doc_url(u):
    return u.lower().split("?")[0].split("#")[0].endswith(DOC_EXT)


def build_page(content, final, cat):
    raw = content.decode("utf-8", "ignore").replace("\\/", "/") if isinstance(content, bytes) else str(content)
    soup = BeautifulSoup(content, "html.parser")
    docs = {}
    for el in soup.find_all(["a", "iframe", "embed", "object"]):
        href = (el.get("href") or el.get("src") or el.get("data") or "").strip()
        if href and not href.startswith(("mailto:", "tel:", "javascript:")) and is_doc_url(href):
            title = clean(el.get_text(" ")) or clean(el.get("title") or el.get("aria-label") or "")
            docs.setdefault(urljoin(final, href), title)
    for m in DOC_URL_RE.finditer(raw):  # links that JavaScript builds / opens (window.open("/files/x.pdf"))
        docs.setdefault(urljoin(final, m.group(0)), "")
    jsonld = []
    for sc in soup.find_all("script", type="application/ld+json"):
        try:
            jsonld.append(json.loads(sc.string or sc.get_text()))
        except Exception:
            pass
    links = []
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if href.startswith(("mailto:", "tel:", "javascript:")) or (href.startswith("#") and not href.startswith(("#/", "#!/"))):
            continue
        full = urljoin(final, href)
        if "#/" not in full and "#!/" not in full:  # keep SPA hash routes (/#/about)
            full = full.split("#")[0]
        links.append((clean(a.get_text(" ")), full))
    # buttons / divs that open a URL through onclick or data-href (OUTSIDE the <a> loop)
    for el in soup.find_all(True):
        cand = [el.get(k) for k in BTN_URL_ATTRS if el.get(k)]
        if el.get("onclick"):
            cand += ONCLICK_URL_RE.findall(el["onclick"])
        for href in cand:
            href = str(href).strip()
            if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
                continue
            links.append((clean(el.get_text(" ")), urljoin(final, href).split("#")[0]))
    for t in soup(["script", "style", "noscript", "svg"]):
        t.decompose()
    return {"url": final, "cat": cat, "soup": soup, "jsonld": jsonld, "links": links, "docs": docs,
            "chars": len(clean(soup.get_text(" "))), "rendered": False}


# Pages that need a real browser are detected automatically (no manual flag).
BLOCK_CODES = (401, 403, 406, 429, 451, 503)
JS_SHELL = re.compile(
    r'id="(?:root|app|__next|__nuxt)"|<app-root|ng-version|data-reactroot|__NEXT_DATA__|__NUXT__', re.I)

# NOTE: this is a raw string that runs in a separate Python process. Never put three double quotes inside it.
WORKER_SCRIPT = r"""
import sys, json, re, time, hashlib
import html as _html
from urllib.parse import urlparse
from playwright.sync_api import sync_playwright
ua = sys.argv[1]

CANDIDATES = ", ".join([
    '[aria-expanded="false"]', '[role="tab"]', '[data-toggle]', '[data-bs-toggle]', '[data-tab]',
    '[data-href]', '[data-url]', 'summary', 'button', '[role="button"]', '[onclick]',
    '.accordion-header', '.accordion-title', '.accordion-button', '.tab', '.tabs li', '.nav-tabs a',
    '.read-more', '.readmore', '.view-more', '.show-more', '.load-more', '.card', '.tile',
    'a[href="#"]', 'a[href^="#"]', 'a[href^="javascript"]',
    '.nav-link', '[data-target]', '[data-bs-target]', '.nav-item',
    '[class*="accordion"]', '[class*="tab-"]', '[class*="-tab"]', '[class*="office"]', '[class*="location"]',
])
FP_JS = r'''e => {
  const t = (e.innerText || e.getAttribute('aria-label') || e.title || e.className || '').toString()
              .replace(/[\r\n\t ]+/g, ' ').trim().slice(0, 60);
  const href = e.tagName === 'A' ? (e.getAttribute('href') || '') : '';
  const real = !!href && !href.startsWith('#') && !href.toLowerCase().startsWith('javascript')
               && !href.startsWith('mailto:') && !href.startsWith('tel:');
  const f = e.closest('form');
  const submit = (e.type || '').toLowerCase() === 'submit' && !!f &&
                 f.querySelectorAll('input:not([type=hidden]),textarea,select').length > 0;
  return {fp: e.tagName + '|' + t + '|' + (e.id || ''), real: real, submit: submit, text: t};
}'''
CK_JS = r'''e => !!e.closest('[id*="cookie" i],[class*="cookie" i],[id*="consent" i],[class*="consent" i],[class*="cmp" i],[id*="onetrust" i]')'''
SKIP = re.compile(r"(?i)\b(log ?in|sign ?in|sign ?up|register|subscribe|submit|send|buy|cart|checkout|search|reject|decline|deny|close|cancel|share|print)\b")
COOKIE = re.compile(r"(?i)\b(accept|agree|allow|got it|ok)\b")
STEALTH = (
    "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
    "Object.defineProperty(navigator, 'languages', {get: () => ['en-US', 'en']});"
    "window.chrome = window.chrome || {runtime: {}};"
)
DOC_RE = re.compile(
    r'(?:https?:)?//[^\s"<>()\\]+?\.(?:pdf|docx?|pptx?|xlsx?)(?=[\s"<>?#)\\]|$)'
    r'|(?<=")/[\w./%~+@-]+?\.(?:pdf|docx?|pptx?|xlsx?)(?=[?#"\s])', re.I)

KEY_TITLE = [(re.compile(r"(?i)vision"), "Our Vision"), (re.compile(r"(?i)mission"), "Our Mission"),
             (re.compile(r"(?i)^values?$|core.?values?|company.?values?|our.?values?"), "Our Values")]
TITLE_VAL = re.compile(r"(?i)^(?:our\s+)?(?:vision|mission|(?:core\s+)?values?)$")
ADDR_K = re.compile(r"(?i)address|location|headquarter|head.?office")
PHONE_K = re.compile(r"(?i)phone|tel|mobile|fax")
DESC_K = re.compile(r"(?i)desc|content|text|body|detail|summary")


def send(obj):
    sys.stdout.write(json.dumps(obj) + chr(10))
    sys.stdout.flush()


def body_len(page):
    try:
        return len((page.evaluate("document.body ? document.body.innerText : ''") or "").strip())
    except Exception:
        return 0


def wait_ready(page):
    try:  # wait until real text appears (SPA hydration)
        page.wait_for_function("document.body && document.body.innerText.trim().length > 300", timeout=8000)
    except Exception:
        pass
    for _ in range(3):  # scroll in steps so lazy content loads
        try:
            page.evaluate("window.scrollBy(0, document.body.scrollHeight / 3)")
        except Exception:
            break
        page.wait_for_timeout(350)
    try:
        page.evaluate("window.scrollTo(0, 0)")
    except Exception:
        pass


def challenge_stuck(page):
    # waits up to ~14s for a JS challenge (Just a moment...) to finish. True = it never cleared.
    for _ in range(7):
        try:
            t = (page.title() or "").lower()
        except Exception:
            t = ""
        if "just a moment" in t or "attention required" in t or "checking your browser" in t or "verify you are human" in t:
            page.wait_for_timeout(2000)
        else:
            return False
    return True


def api_html(resps):
    # JSON API answers (XHR/fetch) -> small HTML, so the normal extractors can read them.
    out, last, pend = [], [None], [False]

    def walk(o, key=""):
        if isinstance(o, dict):
            for k, v in o.items():
                walk(v, str(k))
        elif isinstance(o, list):
            for v in o[:60]:
                walk(v, key)
        elif isinstance(o, str):
            t = " ".join(re.sub(r"<[^>]+>", " ", _html.unescape(o)).split())
            if not 3 <= len(t) <= 1500 or t.startswith(("http", "/")):
                return
            kl = key.lower()
            if TITLE_VAL.match(t):
                out.append("<h3>%s</h3>" % _html.escape(t))
                pend[0], last[0] = True, None
                return
            if pend[0] and DESC_K.search(kl):
                out.append("<p>%s</p>" % _html.escape(t))
                pend[0] = False
                return
            title = next((h for rx, h in KEY_TITLE if rx.search(kl)), None)
            if title:
                if last[0] != title:
                    out.append("<h3>%s</h3>" % title)
                    last[0] = title
                out.append("<p>%s</p>" % _html.escape(t))
            elif ADDR_K.search(kl) and len(t) >= 15:
                out.append("<address>%s</address>" % _html.escape(t))
            elif PHONE_K.search(kl) and re.search(r"\d{6}", t):
                out.append("<p>Tel: %s</p>" % _html.escape(t))

    for r in resps:
        try:
            ct = (r.headers.get("content-type") or "").lower()
            if "json" in ct and r.request.resource_type in ("xhr", "fetch"):
                walk(json.loads(r.text()))
        except Exception:
            continue
    return "<html><body>%s</body></html>" % "".join(out) if out else ""


def api_docs(resps):
    # document links (pdf / doc / xls ...) that only appear inside JSON API answers
    found = []
    for r in resps:
        try:
            ct = (r.headers.get("content-type") or "").lower()
            if "json" in ct:
                txt = r.text().replace("\\/", "/")
                for m in DOC_RE.finditer(txt):
                    if m.group(0) not in found:
                        found.append(m.group(0))
        except Exception:
            continue
    return found[:60]


def norm_host(u):
    return urlparse(u).netloc.lower().removeprefix("www.")


def same_site(u, base_host):
    h = norm_host(u)
    return bool(h) and (h == base_host or h.endswith("." + base_host) or base_host.endswith("." + h))


def sig(page):
    try:
        t = page.evaluate("document.body ? document.body.innerText : ''")
    except Exception:
        t = ""
    return hashlib.md5(t.encode("utf-8", "ignore")).hexdigest()


def snap(page, kind):
    try:
        return {"html": page.content()[:1500000], "url": page.url, "kind": kind}
    except Exception:
        return None


def restore(page, url):
    try:
        if page.url.split("#")[0] != url.split("#")[0]:
            try:
                page.go_back(wait_until="domcontentloaded", timeout=10000)
            except Exception:
                pass
            if page.url.split("#")[0] != url.split("#")[0]:
                page.goto(url, wait_until="domcontentloaded", timeout=20000)
            page.wait_for_timeout(800)
    except Exception:
        pass


def drain(popups, extras, base_host):
    # new tabs / windows opened by a click
    while popups:
        pp = popups.pop(0)
        try:
            try:
                pp.wait_for_load_state("domcontentloaded", timeout=10000)
            except Exception:
                pass
            try:
                pp.wait_for_load_state("networkidle", timeout=2000)
            except Exception:
                pass
            u = pp.url
            if not u or u.startswith("about:"):
                continue
            if same_site(u, base_host) and not u.lower().split("?")[0].endswith((".pdf", ".doc", ".docx", ".ppt", ".pptx", ".xls", ".xlsx")):
                s = snap(pp, "popup")
                if s:
                    extras.append(s)
            else:
                extras.append({"html": "", "url": u, "kind": "external"})
        except Exception:
            pass
        finally:
            try:
                pp.close()
            except Exception:
                pass


def accept_cookies(page):
    try:
        for el in page.query_selector_all("button, a, [role=button]")[:80]:
            try:
                if not el.is_visible():
                    continue
                t = (el.inner_text() or "").strip()
                if 2 <= len(t) <= 25 and COOKIE.search(t) and el.evaluate(CK_JS):
                    el.click(timeout=1500)
                    page.wait_for_timeout(500)
                    return
            except Exception:
                continue
    except Exception:
        pass


def _expand(page, popups, extras, start_url, budget, max_clicks):
    t0 = time.time()
    base_host = norm_host(start_url)
    seen = {sig(page)}
    accept_cookies(page)
    done, clicks = set(), 0
    for _round in range(2):  # 2 rounds: clicks can reveal new buttons (nested accordions, menus)
        try:
            els = page.query_selector_all(CANDIDATES)
        except Exception:
            break
        round_clicks, navigated = 0, False
        for el in els:
            if clicks >= max_clicks or time.time() - t0 > budget or len(extras) >= 12:
                return
            try:
                if not el.is_visible():
                    continue
                info = el.evaluate(FP_JS)
            except Exception:
                continue
            if info["fp"] in done or info["real"] or info["submit"] or SKIP.search(info["text"]):
                continue
            done.add(info["fp"])
            before_url, before_sig = page.url.split("#")[0], sig(page)
            try:
                el.scroll_into_view_if_needed(timeout=1500)
                el.click(timeout=2500, no_wait_after=True)
            except Exception:
                try:
                    el.evaluate("e => e.click()")
                except Exception:
                    continue
            clicks += 1
            round_clicks += 1
            page.wait_for_timeout(400)
            drain(popups, extras, base_host)
            now_url = page.url.split("#")[0]
            if now_url != before_url:  # the click moved this tab to another page
                try:
                    page.wait_for_load_state("domcontentloaded", timeout=8000)
                    page.wait_for_timeout(600)
                except Exception:
                    pass
                if same_site(now_url, base_host):
                    s = snap(page, "navigated")
                    if s:
                        extras.append(s)
                else:
                    extras.append({"html": "", "url": now_url, "kind": "external"})
                restore(page, before_url)
                navigated = True
                break  # old element handles are stale: re-query in the next round
            s = sig(page)
            if s != before_sig and s not in seen:  # accordion / tab / modal showed new text
                seen.add(s)
                sn = snap(page, "expanded")
                if sn:
                    extras.append(sn)
            try:
                page.keyboard.press("Escape")  # close a modal if one opened
            except Exception:
                pass
        if round_clicks == 0 and not navigated:
            break


def expand(page, popups, extras, start_url, budget=20, max_clicks=25):
    try:
        _expand(page, popups, extras, start_url, budget, max_clicks)
    finally:
        restore(page, start_url)


with sync_playwright() as pw:
    ARGS = ["--headless=new", "--disable-blink-features=AutomationControlled"]
    try:
        browser = pw.chromium.launch(channel="chrome", headless=False, args=ARGS)
    except Exception:
        browser = pw.chromium.launch(headless=False, args=ARGS)
    context = browser.new_context(locale="en-US", viewport={"width": 1366, "height": 850},
                                  extra_http_headers={"Accept-Language": "en-US,en;q=0.9"})
    context.add_init_script(STEALTH)
    send({"ready": True})
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        req = json.loads(line)
        url, do_expand = req["url"], req.get("expand", True)
        try:
            page = context.new_page()
            popups = []
            page.on("popup", lambda p: popups.append(p))
            api = []
            page.on("response", lambda r: api.append(r) if len(api) < 80 else None)
            resp = page.goto(url, wait_until="domcontentloaded", timeout=30000)
            status = resp.status if resp else 200
            if status < 400 and challenge_stuck(page):
                status = 403
            if status >= 400:
                send({"status": status})
            else:
                try:
                    page.wait_for_load_state("networkidle", timeout=6000)
                except Exception:
                    pass
                wait_ready(page)
                if body_len(page) < 200:  # empty shell: reload once
                    try:
                        page.reload(wait_until="domcontentloaded", timeout=30000)
                    except Exception:
                        pass
                    wait_ready(page)
                ah = api_html(api)  # read the JSON answers BEFORE clicking (bodies disappear after navigation)
                docs = api_docs(api)
                extras = []
                if do_expand:
                    try:
                        expand(page, popups, extras, page.url)
                    except Exception:
                        pass
                if ah:
                    extras.append({"html": ah, "url": page.url, "kind": "api"})
                extras = [e for e in extras if e]
                send({"html": page.content(), "url": page.url, "status": status, "extras": extras, "docs": docs})
        except Exception as e:
            send({"error": str(e)[:200]})
        finally:
            for pg in list(context.pages):
                try:
                    pg.close()
                except Exception:
                    pass
    browser.close()
"""


class BrowserWorker:
    """One headless Chromium (in a separate process) that is reused for every page.
    One-time setup: py -m pip install playwright ; py -m playwright install chromium
    A separate process avoids asyncio / Windows problems with uvicorn --reload."""

    def __init__(self):
        self.lock = threading.Lock()
        self.proc = None
        self.lines = None
        self.err_file = None
        self.start_error = None  # cached, so a broken setup is not retried for every page

    def _pump(self, stream, lines):
        for raw in iter(stream.readline, b""):
            lines.put(raw)
        lines.put(None)

    def _read(self, timeout):
        try:
            raw = self.lines.get(timeout=timeout)
        except queue.Empty:
            return None
        if not raw:
            return None
        try:
            return json.loads(raw)
        except ValueError:
            return {}

    def _start(self):
        """Returns None when the browser is ready, otherwise an error message."""
        self.err_file = tempfile.TemporaryFile()
        try:
            self.proc = subprocess.Popen(
                [sys.executable, "-u", "-c", WORKER_SCRIPT, HEADERS["User-Agent"]],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.err_file)
        except Exception as e:
            self.proc = None
            return str(e)
        self.lines = queue.Queue()
        threading.Thread(target=self._pump, args=(self.proc.stdout, self.lines), daemon=True).start()
        first = self._read(60)
        if first and first.get("ready"):
            return None
        self.err_file.seek(0)
        err = self.err_file.read().decode("utf-8", "ignore")
        self.stop()
        if "No module named 'playwright'" in err:
            return "Playwright is not installed: py -m pip install playwright"
        if "Executable doesn't exist" in err or "playwright install" in err:
            return "Chromium is not installed: py -m playwright install chromium"
        return err.strip()[-300:] or "browser failed to start"

    def stop(self):
        proc, self.proc = self.proc, None
        if proc is None:
            return
        try:
            proc.stdin.close()  # worker closes Chromium and exits when stdin closes
        except Exception:
            pass
        try:
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def fetch(self, url, expand=True):
        """Returns (response_dict, error). response_dict has html, url, status, extras, docs."""
        with self.lock:
            if self.start_error:
                return None, self.start_error
            if self.proc is None or self.proc.poll() is not None:
                err = self._start()
                if err:
                    self.start_error = err
                    return None, err
            try:
                self.proc.stdin.write((json.dumps({"url": url, "expand": expand}) + "\n").encode("ascii"))
                self.proc.stdin.flush()
            except Exception as e:
                self.stop()
                return None, f"browser crashed: {e}"
            resp = self._read(90 if expand else 60)
            if resp is None:
                self.stop()
                return None, "browser timed out or crashed"
            if resp.get("error"):
                return None, resp["error"]
            if resp.get("status", 200) >= 400:
                return None, f"HTTP {resp['status']}"
            if not resp.get("html"):
                return None, "empty response from browser"
            return resp, None


BROWSER = BrowserWorker()
atexit.register(BROWSER.stop)


class CrawlState:
    def __init__(self, deep=True, budget=200):
        self.deep = deep
        self.js_site = False
        self.render_errors = set()
        self.deadline = _time.time() + budget  # whole crawl must finish within `budget` seconds

    def left(self):
        return self.deadline - _time.time()


def merge_extras(page, extras, cat):
    """Snapshots (opened accordions / tabs / popups) become virtual pages, so every extractor reads them."""
    page["extras"] = []
    seen_txt = {hash(clean(page["soup"].get_text(" ")))}
    for ex in extras:
        u, html, kind = ex.get("url") or page["url"], ex.get("html") or "", ex.get("kind")
        if not html or kind == "external":
            if is_doc_url(u):
                page["docs"].setdefault(u, "")
            elif u.startswith("http"):
                page["links"].append(("", u))  # e.g. a social page opened in a new tab
            continue
        vp = build_page(html.encode("utf-8"), u, cat)
        vp.update({"rendered": True, "virtual": True, "kind": kind})
        h = hash(clean(vp["soup"].get_text(" ")))
        if h in seen_txt:
            continue   # same text as the page itself / an earlier snapshot
        seen_txt.add(h)
        page["links"] += vp["links"]
        for k, v in vp["docs"].items():
            page["docs"].setdefault(k, v)
        page["extras"].append(vp)


def looks_js_rendered(page, raw_html):
    """True when the plain HTML looks like an empty JavaScript shell."""
    if page["chars"] < 300 or len(page["links"]) < 3:
        return True
    return bool(JS_SHELL.search(raw_html)) and page["chars"] < 1500


def browser_page(url, cat, state, expand=None):
    if expand is None:
        expand = state.deep and cat in ("home", "about", "team", "awards", "contact", "legal", "downloads")
    expand = expand and state.left() > 25  # no clicking when the time budget is almost over
    resp, err = BROWSER.fetch(url, expand=expand)
    if resp:
        page = build_page(resp["html"].encode("utf-8"), resp.get("url", url), cat)
        page["rendered"] = True
        merge_extras(page, resp.get("extras") or [], cat)
        for d in resp.get("docs") or []:  # document links found inside the site's JSON API
            page["docs"].setdefault(urljoin(page["url"], d), "")
        return page, None
    if err and err == BROWSER.start_error:
        state.render_errors.add(err)
    return None, err


def load_page(url, cat, state, timeout=12):
    if state.left() <= 0 and cat != "home":
        return None, "time budget over"
    if state.js_site:
        page, err = browser_page(url, cat, state)
        if page or (err and err.startswith("HTTP ")):
            return page, err
    r, e = None, None
    for _ in range(2):  # retry once on timeout / connection error
        try:
            r = SESSION.get(url, timeout=timeout + (13 if cat == "home" else 0))
            r.raise_for_status()
            e = None
            break
        except requests.RequestException as ex:
            e, r = ex, None
            if not isinstance(ex, (requests.Timeout, requests.ConnectionError)):
                break
    if e is not None:
        code = e.response.status_code if getattr(e, "response", None) is not None else None
        if code in (403, 406):
            try:
                r2 = SESSION.get(url, timeout=timeout, headers={"Accept": "*/*", "Referer": "https://www.google.com/"})
                if r2.ok:
                    return build_page(r2.content, r2.url, cat), None
            except requests.RequestException:
                pass
        berr = None
        if code in BLOCK_CODES:
            page, berr = browser_page(url, cat, state)
            if page:
                if cat == "home":
                    state.js_site = True
                return page, None
        return None, f"{e} | browser: {berr}"
    page = build_page(r.content, r.url, cat)
    if page["chars"] < 1500 and BOT_PAGE.search(r.text[:8000]):  # challenge page that came with status 200
        bp, berr = browser_page(r.url, cat, state)
        if bp:
            if cat == "home":
                state.js_site = True
            return bp, None
        state.render_errors.add("Bot protection detected (challenge page)")
        return None, f"bot challenge | browser: {berr}"
    need_js = looks_js_rendered(page, r.text)
    has_clickables = bool(page["soup"].select(
        '[aria-expanded], [role="tab"], [data-toggle], [data-bs-toggle], [data-bs-target], [data-target], '
        'summary, .accordion, .tab, .tabs, .nav-tabs, .nav-link, .read-more, [class*="tab-"], [class*="-tab"], '
        '[class*="accordion"], [class*="office"], [class*="location"]'))
    plain_text = page["soup"].get_text(" ")[:200000]
    addr_hint = bool(POSTAL_RE.search(plain_text) or POBOX_RE.search(plain_text))
    # address pages: open in the browser only when the plain HTML shows no address or has tabs / accordions
    force = cat in ("contact", "legal") and (has_clickables or not addr_hint)
    if need_js or force or (state.deep and cat in ("home", "about", "team", "awards", "downloads") and has_clickables):
        rendered, _ = browser_page(r.url, cat, state)
        if rendered and (need_js or rendered["chars"] > page["chars"] or len(rendered["links"]) > len(page["links"]) or rendered.get("extras")):
            if cat == "home" and need_js:
                state.js_site = True
            for k, v in page["docs"].items():  # keep what the plain HTML had as well
                rendered["docs"].setdefault(k, v)
            have = set(rendered["links"])
            rendered["links"] += [l for l in page["links"] if l not in have]
            return rendered, None
    return page, None


WAYBACK_PFX = re.compile(r"^https?://web\.archive\.org/web/\d+[a-z_]*/", re.I)


def wayback_page(url, cat):
    """Last resort when the live site is blocked: the newest archive.org copy (may be outdated)."""
    try:
        r = SESSION.get("https://archive.org/wayback/available", params={"url": url}, timeout=10)
        snapshot = r.json().get("archived_snapshots", {}).get("closest", {})
        if snapshot.get("available"):
            rr = SESSION.get(snapshot["url"], timeout=25)
            if rr.ok:
                page = build_page(rr.content, url, cat)
                page["links"] = [(t, WAYBACK_PFX.sub("", u)) for t, u in page["links"]]
                return page
    except Exception:
        pass
    return None


def sitemap_urls(base, limit=3000):
    """Reads sitemap.xml (also the ones listed in robots.txt) and collects all page URLs."""
    todo, seen, urls = [base + "/sitemap.xml"], set(), []
    try:
        rb = SESSION.get(base + "/robots.txt", timeout=4)
        if rb.ok:
            todo = re.findall(r"(?im)^sitemap:\s*(\S+)", rb.text) + todo
    except requests.RequestException:
        pass
    while todo and len(seen) < 2 and len(urls) < limit:
        sm = todo.pop(0)
        if sm in seen:
            continue
        seen.add(sm)
        try:
            r = SESSION.get(sm, timeout=4)
            if not r.ok:
                continue
        except requests.RequestException:
            continue
        for loc in re.findall(r"<loc>\s*(.*?)\s*</loc>", r.text, re.S):
            low = loc.lower().split("?")[0]
            if low.endswith(".gz"):
                continue
            (todo if low.endswith(".xml") else urls).append(loc)
    return urls[:limit]


def find_target_subpages(links, base_url, per_cat=2):
    scored = {}
    home_lang = page_lang(base_url) or "en"
    for text, url in links:
        pu = urlparse(url)
        path = pu.path.lower() + " " + pu.fragment.lower()
        same = host(url) == host(base_url)
        if not allowed_host(url, base_url) \
                or (same and pu.path in ("", "/") and not pu.fragment) \
                or url.lower().split("?")[0].endswith(DOC_EXT):
            continue
        if NEG_PATH.search(path):
            continue
        cl = page_lang(url)
        if cl and cl != home_lang:  # other language than the home page (/fr/, /de/, /ar/ ...)
            continue
        hay = path + " " + text.lower()
        best, best_score = None, 0
        for cat, rxs in CAT_RX.items():
            sc = sum(1 for _, rx in rxs if rx.search(hay))
            if sc > best_score:
                best, best_score = cat, sc
        if best:
            d = scored.setdefault(best, {})
            d[url] = max(d.get(url, 0), best_score)
    first, rest = [], []
    for cat, d in scored.items():
        limit = 6 if cat == "contact" else per_cat  # one page per office / city on contact pages
        ranked = sorted(d.items(), key=lambda x: (-x[1], urlparse(x[0]).path.count("/"), len(x[0])))[:limit]
        first.append((cat, ranked[0][0]))
        rest += [(cat, u) for u, _ in ranked[1:]]
    order = {"team": 0, "about": 1, "contact": 2, "awards": 3, "legal": 4, "downloads": 5}
    first.sort(key=lambda x: order.get(x[0], 9))  # important pages first
    return first + rest  # one page per category first, then the rest


def add_page(pages, p):
    pages.append(p)
    pages.extend(p.get("extras", []))  # virtual pages (expanded content / popups)


MAX_PAGES = 15  # real pages (virtual snapshots are not counted)


IMG_URL = re.compile(r"\.(?:jpe?g|png|gif|svg|webp|ico|css|js|zip|mp4|mp3)(?:[?#]|$)", re.I)


def timed_load(url, cat, state, **kw):
    if IMG_URL.search(url):
        return None, "not a web page"
    t0 = _time.time()
    page, err = load_page(url, cat, state, **kw)
    if page and re.search(r"/(?:blocked|captcha|challenge|access-denied)\b", page["url"], re.I):
        state.render_errors.add("Bot protection: site redirected to a blocked page")
        page, err = None, "blocked page"
    if page:  # same text as an earlier page = the site returned the home page again (soft 404)
        sg = hash(clean(page["soup"].get_text(" ")))
        seen_sigs = state.__dict__.setdefault("seen_sigs", set())
        if sg in seen_sigs and cat != "home":
            page, err = None, "duplicate of an earlier page"
        else:
            seen_sigs.add(sg)
    print(f"[{_time.time() - t0:5.1f}s] {cat:9} {url}", flush=True)
    return page, err

def corporate_candidates(url):
    dom, b = reg_domain(url), brand_of(url)
    return [f"https://about.{dom}", f"https://corporate.{dom}", f"https://investors.{dom}",
            f"https://ir.{dom}", f"https://group.{dom}", f"https://www.{b}-group.com",
            f"https://www.{b}group.com"]

def crawl(url, state):
    home, err = timed_load(url, "home", state)
    if not home:
        home = wayback_page(url, "home") or wayback_page(url.replace("://www.", "://"), "home")
        if home:
            state.render_errors.add("Live site blocked: using an archived copy (may be outdated)")
    if not home:
        raise HTTPException(status_code=502, detail=f"Could not open the website: {err}")
    pages, seen = [], {nkey(home["url"])}
    add_page(pages, home)

    def real_count():
        return len([p for p in pages if not p.get("virtual")])

    base = f"{urlparse(home['url']).scheme}://{urlparse(home['url']).netloc}"
    extra = [("", u) for u in sitemap_urls(base)]
    for cat, link in find_target_subpages(home["links"] + extra, home["url"]):
        if state.left() <= 0 or real_count() >= MAX_PAGES:
            break
        if nkey(link) in seen:
            continue
        seen.add(nkey(link))
        p, _ = timed_load(link, cat, state)
        if p:
            add_page(pages, p)
    real = [p for p in pages if not p.get("virtual")]
    links2 = [l for p in real[1:] for l in p["links"]]
    for cat, link in find_target_subpages(links2, home["url"], per_cat=3):
        if state.left() <= 0 or real_count() >= MAX_PAGES:
            break
        if nkey(link) in seen:
            continue
        seen.add(nkey(link))
        p2, _ = timed_load(link, cat, state)
        if p2:
            add_page(pages, p2)
    have = {p["cat"] for p in pages if p["chars"] > 300 and host(p["url"]) == host(home["url"])}
    for cat, paths in COMMON_PATHS.items():
        if cat in have:
            continue
        for path in paths[:2]:
            if state.left() <= 0 or real_count() >= MAX_PAGES:
                break
            p, _ = timed_load(base + path, cat, state, timeout=8)
            if p and urlparse(p["url"]).path not in ("", "/") and nkey(p["url"]) not in seen:
                seen.add(nkey(p["url"]))
                add_page(pages, p)
                break
    policy_links = [u for _, u in home["links"]
                    if host(u) == host(home["url"]) and not is_doc_url(u)
                    and re.search(r"terms|privacy|imprint|legal", urlparse(u).path.lower())]
    policy_links += [base + p for p in ("/terms", "/terms-of-use", "/privacy")]
    for link in list(dict.fromkeys(policy_links))[:4]:
        if state.left() <= 0 or real_count() >= MAX_PAGES:
            break
        if nkey(link) in seen:
            continue
        seen.add(nkey(link))
        p, _ = timed_load(link, "legal", state, timeout=8)
        if p and p["chars"] > 500:
            add_page(pages, p)

    return pages


def leaf_blocks(soup, tags):
    """Only elements without nested blocks (so duplicate text does not appear)."""
    for el in soup.find_all(tags):
        if el.find(["li", "div", "ul", "ol", "p", "section", "article", "table"] + H_TAGS):
            continue
        if el.find_parent(["nav", "header", "footer"]):
            continue
        yield el


# =====================================================================
#  Extractors
# =====================================================================
def meta_desc(soup):
    m = soup.find("meta", attrs={"name": "description"}) or soup.find("meta", attrs={"property": "og:description"})
    return clean(m["content"]) if m and m.get("content") else None


def get_about(pages):
    about_pages = [p for p in pages if p["cat"] == "about"]
    for p in about_pages:
        if meta_desc(p["soup"]):
            return meta_desc(p["soup"])
    for p in pages:  # JSON-LD Organization description
        for node in walk(p["jsonld"]):
            if re.search(r"Organization|Corporation|Company", str(node.get("@type", ""))) and node.get("description"):
                return clean(node["description"])
    for p in about_pages:  # first meaningful paragraph
        for el in p["soup"].find_all("p"):
            t = clean(el.get_text(" "))
            if 80 <= len(t) <= 600 and not el.find_parent(["nav", "header", "footer"]) \
                    and not re.search(r"cookie|privacy policy|accept all|javascript", t, re.I):
                return t
    return next((meta_desc(p["soup"]) for p in pages if meta_desc(p["soup"])), None)


# ---------------------------------------------------------------------
#  Vision / Mission / Values
# ---------------------------------------------------------------------
VM_TITLE = re.compile(
    r"^(?:(?:our|the|company|core|corporate)\s+)*(?:vision|mission|values?)"
    r"(?:\s*(?:&|and|,|/)\s*(?:(?:our|the|core)\s+)*(?:vision|mission|values?))*\s*:?$", re.I)
VM_WORD = re.compile(r"(?i)\b(vision|mission|values?)\b")
VM_ORDER = ("vision", "mission", "values")
VM_BLOCKS = ["p", "div", "li", "ul"] + H_TAGS


def _vm_key(t):
    ws = {"values" if w.lower().startswith("value") else w.lower() for w in VM_WORD.findall(t)}
    return "_and_".join(w for w in VM_ORDER if w in ws)


def _vm_after(el):
    """Text that comes after the title (paragraphs, or a short list like Safety; Integrity ...)."""
    title = clean(el.get_text(" "))
    lvl = int(el.name[1]) if el.name in H_TAGS else None
    parts, items = [], []
    for n in el.find_all_next(["p", "li", "div", "span"] + H_TAGS, limit=40):
        if n.find(VM_BLOCKS):
            continue  # only leaf elements
        t = clean(n.get_text(" "))
        if not t or t == title:
            continue
        if n.name in H_TAGS and (lvl is None or int(n.name[1]) <= lvl):
            break  # next section
        if len(t) <= 40 and VM_TITLE.match(t):
            break  # next vision / mission / values title
        if len(t) >= 40:
            parts.append(t)
            if len(parts) == 2:
                break
        elif n.name == "li" and 3 <= len(t) < 60:
            items.append(t)
    if parts:
        return " ".join(parts)[:600]
    return "; ".join(items[:8]) if len(items) >= 2 else None


def _vm_inside(el, title):
    """Title and text are inside the same card / box."""
    box = el.parent
    for _ in range(3):
        if box is None or box.name in ("body", "html", "main"):
            break
        body = clean(box.get_text(" ")).replace(title, "", 1).strip()
        if len(VM_WORD.findall(body)) > 1 or len(body) > 700:
            break
        if len(body) >= 40:
            return body[:600]
        box = box.parent
    return None

NAV_CLS = re.compile(r"(?i)(?:^|[-_ ])(?:nav|menu|megamenu|header|footer|breadcrumb)(?:$|[-_ ])")
def in_nav(el):
    return any(NAV_CLS.search(" ".join(a.get("class", [])) + " " + (a.get("id") or "")) for a in el.parents)


def menu_like(v):
    """'Who we are What we do Leadership ...' : capitalised words, no sentence punctuation."""
    words = v.split()
    caps = sum(1 for w in words if w[:1].isupper())
    return len(words) >= 5 and not re.search(r"[.!?;,]", v) and caps / len(words) >= 0.45

def get_vision_mission(pages):
    out = {}
    for p in pages:
        for el in p["soup"].find_all(H_TAGS + ["strong", "b", "p", "span", "div", "li", "button", "summary", "dt"]):
            if el.find(VM_BLOCKS) or el.find_parent(["nav", "header", "footer"]) or in_nav(el):
                continue
            t = clean(el.get_text(" "))
            if not t or len(t) > 40 or not VM_TITLE.match(t):
                continue
            key = _vm_key(t)
            if not key or key in out:
                continue
            txt = _vm_after(el) or _vm_inside(el, t)
            if txt:
                out[key] = txt
    for p in pages:  # inline sentences: "Our vision is ..." / "Mission - ..."
        text = clean(p["soup"].get_text(" "))
        for key in ("vision", "mission"):
            if not any(key in k for k in out):
                m = re.search(rf"\b(?:our\s+)?{key}\s*(?:is|:|-|–)\s*(.{{20,300}}?[.!])", text, re.I)
                if m:
                    out[key] = m.group(1).strip()
    out = {k: v for k, v in out.items() if not menu_like(v)
           and not re.search(r"(?i)^(?:check|read|learn|click|explore|view|visit|discover)\b|\bblogs?\b", v)}
    return out or None


# ---------------------------------------------------------------------
#  Awards / certificates
# ---------------------------------------------------------------------
AWARD_JUNK = re.compile(
    r"(?i)get in touch|schedule a|consultation|contact us|learn more|read more|keen to|interested to|"
    r"view all|see all|subscribe|cookie|privacy|listed below|snapshot of|find out how|fraud|scam|"
    r"we have received several|in addition to those|proud of individual")
CAREER_URL = re.compile(r"career|job|vacanc|hiring|apply|recruit", re.I)
IMG_AWARD = re.compile(r"(?i)award|accolade|trophy|winner|medal|recogni|achievement|excellence|champion")
IMG_CERT = re.compile(r"(?i)certificat|iso[-_ ]?\d|accredit|soc[-_ ]?[123]|gdpr|hipaa|asme")
IMG_NOISE = re.compile(r"(?i)logo|icon|banner|carousel|placeholder|sprite|avatar|favicon|arrow|background|\bbg\b|vision-image")
IMG_WIDGET = re.compile(r"(?i)chat|whats|msg|message|messenger|widget|floating|sticky|call[-_ ]?(us|now)|telegram|social|share|cookie|captcha")
YEAR_RE = re.compile(r"\b(?:19|20)\d{2}\b")
PHOTO_ALT = re.compile(r"(?i)\b(?:person|people|man|men|woman|women|smil\w+|wearing|standing|sitting|holding|portrait|helmet)\b")


def readable_alt(alt):
    """True only for human-readable text. Not file-like names (award-img-3, bgi_logo, carousel image)."""
    if re.search(r"_|\.(?:png|jpe?g|svg|webp|gif)$", alt, re.I):
        return False
    if re.search(r"(?i)\b(?:img|image|images|banner|carousel|logo|icon|photo|picture|thumb|thumbnail|slide|placeholder)\b", alt):
        return False
    if re.fullmatch(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)+", alt):
        return False
    return len(alt.split()) >= 2


def img_src(img, base):
    """Real image URL (also lazy-loaded images: data-src / srcset)."""
    for k in ("src", "data-src", "data-lazy-src", "data-original"):
        v = (img.get(k) or "").strip()
        if v and not v.startswith("data:"):
            return urljoin(base, v)
    ss = (img.get("srcset") or img.get("data-srcset") or "").split(",")[0].strip().split(" ")[0]
    return urljoin(base, ss) if ss else None


def img_caption(img):
    """Text written next to the image (figcaption or the small box around it)."""
    fig = img.find_parent("figure")
    if fig is not None and fig.find("figcaption"):
        t = clean(fig.find("figcaption").get_text(" "))
        if 4 < len(t) < 150:
            return t
    box = img
    for _ in range(3):
        box = box.parent
        if box is None or box.name in ("body", "html", "section", "main"):
            break
        t = clean(box.get_text(" "))
        if t:
            if 4 < len(t) < 150:
                return t
            break  # box holds many items: not a caption of this image
    return None


def _norm(s):
    return " ".join(re.sub(r"\W+", " ", s.lower()).split())


def _year(text):
    ys = [y for y in YEAR_RE.findall(text or "") if int(y) <= 2030]  # ignore "Vision 2040"
    return int(ys[-1]) if ys else None

def award_entry(title, event=None, year=None):
    """title always. 'event' and 'year' only when they really exist."""
    d = {"title": title}
    if event:
        d["event"] = event
    if year:
        d["year"] = year
    return d

def merge_awards(items):
    """Text pieces + image captions of the same award become ONE entry {title, event, year}.
    Image URLs are used only for matching and are NOT returned."""
    full = [x for x in items if x.get("image_url")]
    texts = [x for x in items if not x.get("image_url")]
    keep_texts, used_titles = [], {}
    for t in texts:  # text entries that are part of an image entry's title = duplicates
        nt = _norm(t["title"])
        host_ = next((f for f in full if nt and nt in _norm(f["title"])), None)
        if host_:
            used_titles.setdefault(id(host_), []).append(t["title"])
        else:
            keep_texts.append(t)

    out = []
    for f in full:
        combined = f["title"]
        title, event = combined, None
        for part in sorted(used_titles.get(id(f), []), key=len):
            words = _norm(part).split()
            if not words:
                continue
            m = re.match(r"^\W*" + r"\W+".join(map(re.escape, words)), combined, re.I)
            if m and m.end() < len(combined):
                title = combined[:m.end()].strip()
                event = combined[m.end():].strip(" ,;:-–|") or None
                if title.count("(") > title.count(")") and event and event.startswith(")"):
                    title += ")"  # "(ICV" + ") OER ..." -> keep the closing bracket with the title
                    event = event[1:].strip(" ,;:-–|") or None
                break
        out.append(award_entry(title, event, _year(event) or _year(combined)))
    for t in keep_texts:
        out.append(award_entry(t["title"], None, _year(t["title"])))

    # drop duplicates: same text twice, or a short title that is fully inside a longer sentence
    norms = [_norm(x["title"]) for x in out]
    res = []
    for i, x in enumerate(out):
        n = norms[i]
        if not n:
            continue
        if any(norms[j] == n for j in range(i)):
            continue
        if any(j != i and n != norms[j] and n in norms[j] for j in range(len(out))):
            continue
        res.append(x)
    return res


def CERT_BUCKET(certs, awards, t):
    return certs if CERT_RE.search(t) else awards


def get_awards_certs(pages):
    awards, certs = [], []

    def add(bucket, t, **extra):
        t = t.lstrip("|•·-–— ").strip()
        if len(t) < 6 or t.endswith(("…", "...")) or AWARD_JUNK.search(t) or AWARD_HEAD.match(t):
            return
        if re.search(r"(?i)\.(?:png|jpe?g|svg|webp|gif)$|placeholder", t):
            return
        if not any(x["title"] == t for x in bucket):
            bucket.append({"title": t, **extra})

    def add_img(bucket, title, src, page_url):
        if any(x.get("image_url") == src for x in bucket):
            return
        for x in bucket:  # same award already found as text: attach the image to it
            if x["title"].lower() == title.lower() and not x.get("image_url"):
                x["image_url"], x["found_on"] = src, page_url
                return
        bucket.append({"title": title, "image_url": src, "found_on": page_url})

    for p in pages:
        if p["cat"] in ("contact", "legal") or CAREER_URL.search(urlparse(p["url"]).path):
            continue
        soup = p["soup"]
        award_page = p["cat"] == "awards" or bool(re.search(r"award|recogni|achievement", urlparse(p["url"]).path, re.I))
        for el in leaf_blocks(soup, ["li", "p", "h3", "h4", "h5", "td"]):
            for sent in re.split(r"(?<=[.!?])\s+", clean(el.get_text(" "))):
                if not 15 < len(sent) < 250:
                    continue
                yr = _year(sent)
                if not (award_page or (yr and yr >= 1990)):   # history sentences (1901, 1907 ...) are not awards
                    continue
                if CERT_RE.search(sent):
                    add(certs, sent)
                elif AWARD_RE.search(sent):
                    add(awards, sent)
        # heading "Awards" / "Champions" / "Achievements" + the items under it (same section only)
        for h in soup.find_all(H_TAGS):
            if h.find_parent(["nav", "header", "footer"]):
                continue
            if not AWARD_HEAD.match(clean(h.get_text(" "))):
                continue
            lvl = int(h.name[1])
            sec = h.find_parent(["section", "article"])
            for el in h.find_all_next(["li", "p", "h3", "h4", "h5", "h6", "figcaption"], limit=12):
                if sec is not None and sec not in el.parents:
                    break  # left the awards section
                if el.name in H_TAGS and not (AWARD_RE.search(t) or YEAR_RE.search(t)):
                    continue   # "Employee Resource Groups" is a heading, not an award
                if el.find_parent(["nav", "header", "footer"]):
                    continue
                link = el.find_parent("a") or el.find("a")
                if link and re.search(r"/(?:blog|news|tudip-news|casestudy)", link.get("href", ""), re.I):
                    continue
                t = clean(el.get_text(" "))
                if 6 < len(t) < 200:
                    add(CERT_BUCKET(certs, awards, t), t)
        # award images WITH readable text (alt / caption). Image-only items without any text are skipped.
        for img in soup.find_all("img"):
            if img.find_parent(["nav", "header", "footer"]):
                continue
            src = img_src(img, p["url"])
            if not src:
                continue
            alt = clean(img.get("alt") or "")
            fname = unquote(src.split("?")[0].rsplit("/", 1)[-1])
            cap = img_caption(img)
            hint = f"{alt} {fname} {cap or ''}"
            kw_award, kw_cert = IMG_AWARD.search(hint), IMG_CERT.search(hint)
            anc = " ".join(
                " ".join(a.get("class", [])) + " " + (a.get("id") or "")
                for a in list(img.parents)[:4] if hasattr(a, "get"))
            if IMG_WIDGET.search(f"{alt} {fname} {anc}") and not (kw_award or kw_cert):
                continue  # chat / whatsapp / floating widget icons
            if IMG_NOISE.search(f"{alt} {fname}") and not (kw_award or kw_cert):
                continue  # logo / banner / carousel
            if not (kw_award or kw_cert):
                if p["cat"] != "awards" or not (readable_alt(alt) or cap):
                    continue
            if kw_cert and not kw_award:
                continue  # certificate pictures (also staff "Certification" photos) are not reported
            title = alt if readable_alt(alt) else cap
            if not title or AWARD_JUNK.search(title) or title.endswith(("…", "...")):
                continue
            if PHOTO_ALT.search(title) and not IMG_AWARD.search(title):
                continue   # "Man smiling", "Woman in Shell Safety Helmet Smiling"
            add_img(awards, title, src, p["url"])
    certs = [{"title": c["title"]} for c in certs if not c.get("image_url")]
    return merge_awards(awards)[:40], certs[:30]


# ---------------------------------------------------------------------
#  Documents
# ---------------------------------------------------------------------
LEGAL_DOC = re.compile(r"privacy|terms|cookie|policy|conditions|imprint|disclaimer|gdpr|datenschutz", re.I)

def strip_doc_code(t):
    """'S AI POL 006 R1 Sustainability Policy' -> 'Sustainability Policy' (document code removed)."""
    words = t.split()
    i = 0
    while i < len(words) and re.fullmatch(r"[A-Z]{1,4}|\d{1,4}|[A-Z]{1,4}\d{1,4}", words[i]):
        i += 1
    if i >= 3 and len(words) - i >= 2:
        t = " ".join(words[i:])
    return re.sub(r"\s+(?:R|V|Rev)\s?\d+(?:\.\d+)?$", "", t).strip()


SIZE_NOTE = re.compile(r"(?i)[\(\[]\s*(?:pdf|docx?|xlsx?|pptx?)?[\s,;:-]*[\d.,]*\s*(?:kb|mb|bytes)?\s*[\)\]]")
GENERIC_DOC_TITLE = re.compile(
    r"(?i)^(?:click\s*here|download|read\s*more|view|open|pdf|here|learn\s*more|see\s*more|know\s*more)\b.{0,12}$")


def doc_title(title, u):
    t = clean(SIZE_NOTE.sub("", title or ""))   # "Click here (PDF, 399KB)" -> "Click here"
    if t and not GENERIC_DOC_TITLE.match(t):
        return strip_doc_code(t)
    name = unquote(u.split("?")[0].rsplit("/", 1)[-1])
    name = re.sub(r"\.(?:pdf|docx?|pptx?|xlsx?)$", "", name, flags=re.I)
    name = re.sub(r"_uid_[0-9a-f]+$", "", name, flags=re.I)
    name = clean(re.sub(r"[-_]+", " ", name))
    name = strip_doc_code(name)
    return (name[:1].upper() + name[1:]) if name else (t or u)

def add_year(d, extra=""):
    """Adds d['year'] only when a year is really found. No year = no 'year' field."""
    txt = re.sub(r"\d{4,5}\s*[:/]\s*(?:19|20)\d{2}", "", f"{d['title']} {extra}")  # ISO 14001:2015 is a standard, not the award year
    y = _year(txt)
    if y:
        d["year"] = y
    return d

def get_documents(pages):
    cert, ach, coll, seen = [], [], [], set()
    base = pages[0]["url"] if pages else ""
    for p in pages:
        for u, title in p["docs"].items():
            if base and reg_domain(u) != reg_domain(base):   # PDFs hosted on other websites are not this company's documents
                continue
            seen.add(u)
            fname = unquote(u.split("?")[0].rsplit("/", 1)[-1])
            d = add_year({"title": doc_title(title, u)}, fname)
            d["url"] = u
            blob = d["title"] + " " + u
            if CERT_DOC.search(blob):
                cert.append(d)
            elif ACH_DOC.search(blob):
                ach.append(d)
            elif COLL_DOC.search(blob) or not LEGAL_DOC.search(blob):  # brochure, profile, price list ...
                coll.append(d)
    return cert, ach, coll


# ---------------------------------------------------------------------
#  Address helpers
# ---------------------------------------------------------------------
def label_of(*texts):
    blob = " ".join(t for t in texts if t)
    return next((k for k, rx in LABELS if rx.search(blob)), None)


def looks_like_address(t):
    if not 20 <= len(t) <= 260:
        return False
    # marketing / ranking sentences are not addresses
    if re.search(r"(?i)\b(ranked|ranking|brand finance|awarded|certified|top \d+|"
                 r"no\.? ?1\s+(?:in|of|for)|leading|recogni[sz]ed|rated|survey)\b", t):
        return False
    if re.search(r"[“”‘’]", t):  # curly quotes = marketing text (straight ' is fine: O'Connell Street)
        return False
    if len(SENTENCE_WORDS.findall(t)) >= 2:
        return False
    parts = [x.strip() for x in t.split(",") if x.strip()]
    strong, street = bool(POSTAL_RE.search(t)), bool(STREET_RE.search(t))
    pobox = bool(POBOX_RE.search(t)) and "," in t
    country = t.count(",") >= 2 and bool(re.search(r"\d", t)) \
        and not re.search(r"©|copyright|all rights", t, re.I) and place_known(parts)
    return pobox or (strong and (street or place_known(parts))) \
        or (bool(NUM_ZIP.search(t)) and street and "," in t) or bool(country)

def valid_address(info, has_parts=False):
    """A real address needs a street number / street word / postal code / PO box.
    'Paris France, France' (a city + country only) is a place name, not an address."""
    o = info["other"] or {}
    street = info["street"] or ""
    real_street = bool(re.search(r"\d", street) or STREET_RE.search(street))
    anchor = real_street or bool(o.get("postal_code") or o.get("po_box") or has_parts)
    return bool(info["address"]) and anchor and bool(
        info["city"] or info["country_code"] or o.get("postal_code") or o.get("po_box") or has_parts)

try:
    import phonenumbers
except ImportError:  # optional: without it the phone type is guessed only from the label
    phonenumbers = None
try:
    import pycountry
except ImportError:  # optional: without it only the built-in country list is used
    pycountry = None

FALLBACK_COUNTRIES = {
    "IN": "India", "US": "United States", "GB": "United Kingdom", "AE": "United Arab Emirates",
    "SA": "Saudi Arabia", "SG": "Singapore", "DE": "Germany", "FR": "France", "IT": "Italy", "ES": "Spain",
    "NL": "Netherlands", "CH": "Switzerland", "CA": "Canada", "AU": "Australia", "JP": "Japan", "CN": "China",
    "KR": "South Korea", "BR": "Brazil", "MX": "Mexico", "ZA": "South Africa", "IE": "Ireland", "SE": "Sweden",
    "NO": "Norway", "DK": "Denmark", "FI": "Finland", "PL": "Poland", "TR": "Turkey", "RU": "Russia",
    "MY": "Malaysia", "TH": "Thailand", "ID": "Indonesia", "PH": "Philippines", "VN": "Vietnam",
    "NZ": "New Zealand", "QA": "Qatar", "KW": "Kuwait", "OM": "Oman", "BH": "Bahrain", "EG": "Egypt",
    "NG": "Nigeria", "KE": "Kenya", "AR": "Argentina", "CL": "Chile", "CO": "Colombia", "PT": "Portugal",
    "BE": "Belgium", "AT": "Austria", "HK": "Hong Kong", "TW": "Taiwan", "LK": "Sri Lanka",
    "BD": "Bangladesh", "PK": "Pakistan",
}
COUNTRY_ALIASES = {
    "usa": "US", "us": "US", "united states of america": "US", "america": "US",
    "uk": "GB", "great britain": "GB", "england": "GB", "scotland": "GB", "wales": "GB", "northern ireland": "GB",
    "uae": "AE", "ksa": "SA", "korea": "KR", "republic of korea": "KR", "russian federation": "RU",
    "viet nam": "VN", "türkiye": "TR", "turkiye": "TR", "czech republic": "CZ", "czechia": "CZ",
    "holland": "NL", "the netherlands": "NL", "deutschland": "DE", "schweiz": "CH", "suisse": "CH",
    "españa": "ES", "italia": "IT", "nippon": "JP", "bharat": "IN",
}
TYPE_NAMES = {"hq": "headquarters", "rep": "representative"}


def _k(s):
    """Normalises text for lookups: lower case, no punctuation, no digits."""
    return " ".join(re.sub(r"[^\w\s]|\d", "", (s or "").lower()).split())


def _build_country_map():
    m = {}
    if pycountry:
        for c in pycountry.countries:
            for n in (c.name, getattr(c, "official_name", None), getattr(c, "common_name", None)):
                if n:
                    m[_k(n)] = c.alpha_2
    for iso, n in FALLBACK_COUNTRIES.items():
        m[_k(n)] = iso
    for n, iso in COUNTRY_ALIASES.items():
        m[_k(n)] = iso
    return m


COUNTRY_MAP = _build_country_map()


def country_name(iso):
    if not iso:
        return None
    if iso in FALLBACK_COUNTRIES:
        return FALLBACK_COUNTRIES[iso]
    if pycountry:
        try:
            c = pycountry.countries.get(alpha_2=iso)
            if c:
                return getattr(c, "common_name", None) or c.name
        except Exception:
            pass
    return iso


def country_to_iso(v):
    if isinstance(v, dict):
        v = v.get("name") or v.get("@id")
    if not isinstance(v, str) or not v.strip():
        return None
    v = v.strip()
    if len(v) == 2 and v.isalpha():
        return v.upper()
    return COUNTRY_MAP.get(_k(v))


EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
PHONE_RE = re.compile(
    r"(?:(?<![A-Za-z])(?P<label>toll[\s-]?free|telephone|phone|tel|fax|mobile|mob|cell|whatsapp|call(?:\s+us)?|[TFMP])\s*[:.\-–]\s*"
    r"|(?<![A-Za-z])(?P<label2>toll[\s-]?free|telephone|phone|tel|fax|mobile|mob|cell|whatsapp|[TFMP])\s+)?"
    r"(?P<num>\+?\(?\d[\d\s().\-–]{5,18}\d)", re.I)


def phone_ok(num, label):
    """Accepts only real-looking phone numbers (not postal codes / years / dates)."""
    digits = re.sub(r"\D", "", num)
    if not 7 <= len(digits) <= 15:
        return False
    if re.fullmatch(r"\d{4}\s*[-–]\s*\d{4}", num.strip()):
        return False
    return bool(label) or num.lstrip().startswith(("+", "("))


def describe_phone(raw, label, region):
    """Returns {number, type}. type: landline / mobile / toll_free / fax / voip / ..."""
    out = {"number": raw, "type": "unknown"}
    lab = re.sub(r"[\s\-.]", "", (label or "").lower())
    pn = None
    if phonenumbers:
        try:
            pn = phonenumbers.parse(raw, None if raw.lstrip().startswith("+") else region)
            if not phonenumbers.is_possible_number(pn):
                pn = None
        except Exception:
            pn = None
    if pn and phonenumbers.is_valid_number(pn):
        out["_region"] = phonenumbers.region_code_for_number(pn)
    if lab.startswith("fax") or lab == "f":
        out["type"] = "fax"
    elif lab.startswith("tollfree"):
        out["type"] = "toll_free"
    elif lab in ("mobile", "mob", "cell", "whatsapp", "m"):
        out["type"] = "mobile"
    elif pn:
        t, NT = phonenumbers.number_type(pn), phonenumbers.PhoneNumberType
        if t == NT.MOBILE:
            out["type"] = "mobile"
        elif t == NT.FIXED_LINE:
            out["type"] = "landline"
        elif t == NT.FIXED_LINE_OR_MOBILE:  # e.g. US numbers: the number alone cannot tell
            out["type"] = "landline" if lab in ("tel", "telephone", "t", "phone", "p") else "landline_or_mobile"
        elif t == NT.TOLL_FREE:
            out["type"] = "toll_free"
        elif t == NT.VOIP:
            out["type"] = "voip"
        elif t == NT.PREMIUM_RATE:
            out["type"] = "premium_rate"
        else:
            out["type"] = "other"
    elif lab in ("tel", "telephone", "t"):
        out["type"] = "landline"
    return out


def clean_phones(phones):
    """Removes the private _region key. Returns (phones, first_region_found)."""
    region = None
    for p in phones:
        r = p.pop("_region", None)
        region = region or r
    return phones, region


def dedupe_phones(phones, limit=5):
    """Same number written twice (+91 44 ... / 044 ...) = one entry."""
    out, tails = [], set()
    for p in phones:
        d = re.sub(r"\D", "", p["number"])
        tail = d[-8:]
        if tail in tails:
            continue
        tails.add(tail)
        out.append(p)
    return out[:limit]


LABEL_ONLY = re.compile(r"^(?:t|f|m|p|e|w|web|website|www|tel|telephone|phone|fax|mobile|mob|cell|call|e-?mail|toll[\s-]?free)\s*[:.\-–]?$", re.I)
UI_PART = re.compile(
    r"(?i)^(?:contact(?:\s+us)?|visit(?:\s+(?:us|website|site))?|get\s+directions?|directions?|"
    r"view\s+(?:on\s+)?map|show\s+on\s+map|open\s+in\s+maps?|view\s+more|read\s+more|learn\s+more|"
    r"know\s+more|click\s+here|more\s+info|email(?:\s+us)?|call(?:\s+us)?|website)\s*[:.\-–>»]*$")
PREV_LABEL = re.compile(
    r"(?<![A-Za-z])(toll[\s-]?free|telephone|phone|tel|fax|mobile|mob|cell|whatsapp|[TFMP])\s*[:.\-–]?\s*$", re.I)


def label_before(a):
    """Label text (T / F / Tel: / Fax ...) written just before a tel: link."""
    for s in a.find_all_previous(string=True, limit=4):
        t = clean(s)
        if t:
            m = PREV_LABEL.search(t)
            return m.group(1) if m else None
    return None


def strip_contacts(text):
    """Removes emails, phone numbers and leftover labels (T, F, Tel:, Email ...) from an address string."""
    text = EMAIL_RE.sub("", text)

    def repl(m):
        label = m.group("label") or m.group("label2")
        return "" if phone_ok(m.group("num"), label) else m.group(0)

    text = PHONE_RE.sub(repl, text)
    parts = [x.strip() for x in text.split(",") if x.strip() and not LABEL_ONLY.match(x.strip())]
    return ", ".join(parts).strip(" ,;|-")


def contact_nodes(el):
    """The address element + the next few short siblings that only hold phone / email lines."""
    nodes = [el]
    for sib in el.find_next_siblings(limit=3):
        t = clean(sib.get_text(" "))
        if not t or len(t) > 120 or sib.name in H_TAGS or sib.find(H_TAGS + ["strong", "b"]) or looks_like_address(t):
            break
        if EMAIL_RE.search(t) or sib.find("a", href=re.compile(r"^(?:tel|mailto):", re.I)) \
                or any(phone_ok(m.group("num"), m.group("label") or m.group("label2")) for m in PHONE_RE.finditer(t)):
            nodes.append(sib)
        else:
            break
    return nodes


def extract_contacts(nodes, region):
    """Returns (phones, emails) found in the given HTML nodes."""
    text = " ; ".join(clean(n.get_text(" ")) for n in nodes)
    anchors = [a for n in nodes for a in n.find_all("a", href=True)]
    phones, emails, seen = [], [], set()

    def add_phone(num, label):
        digits = re.sub(r"\D", "", num)
        if digits in seen:
            return
        seen.add(digits)
        phones.append(describe_phone(clean(num).strip(" .-–,;"), label, region))

    for m in PHONE_RE.finditer(text):
        label = m.group("label") or m.group("label2")
        if phone_ok(m.group("num"), label):
            add_phone(m.group("num"), label)
    for a in anchors:
        h = a["href"]
        if h.lower().startswith("tel:"):
            num = unquote(h[4:]).split(";")[0]
            if 7 <= len(re.sub(r"\D", "", num)) <= 15:
                add_phone(num, label_before(a))
        elif h.lower().startswith("mailto:"):
            emails.append(unquote(h[7:]).split("?")[0])
    emails += EMAIL_RE.findall(text)
    return phones, list(dict.fromkeys(e.strip().lower() for e in emails if e.strip()))


def jsonld_contacts(node):
    """telephone / faxNumber / email (also inside contactPoint) of a JSON-LD node."""
    phones, emails, nodes = [], [], [node]
    cp = node.get("contactPoint")
    nodes += [cp] if isinstance(cp, dict) else [x for x in cp if isinstance(x, dict)] if isinstance(cp, list) else []
    for n in nodes:
        for key, label in (("telephone", None), ("faxNumber", "fax")):
            v = n.get(key)
            for x in (v if isinstance(v, list) else [v]):
                if isinstance(x, str) and 7 <= len(re.sub(r"\D", "", x)) <= 15:
                    phones.append((x.strip(), label))
        v = n.get("email")
        for x in (v if isinstance(v, list) else [v]):
            if isinstance(x, str) and "@" in x:
                emails.append(x.replace("mailto:", "").strip().lower())
    return phones, list(dict.fromkeys(emails))


# ---------------------------------------------------------------------
#  Country / city detection data
# ---------------------------------------------------------------------
FALLBACK_COUNTRIES.update({
    "IQ": "Iraq", "JO": "Jordan", "LB": "Lebanon", "IR": "Iran", "SY": "Syria", "YE": "Yemen", "LY": "Libya",
    "TN": "Tunisia", "MA": "Morocco", "DZ": "Algeria", "SD": "Sudan", "ET": "Ethiopia", "GH": "Ghana",
    "TZ": "Tanzania", "UG": "Uganda", "NP": "Nepal", "AF": "Afghanistan", "MM": "Myanmar", "KH": "Cambodia",
    "UA": "Ukraine", "RO": "Romania", "GR": "Greece", "HU": "Hungary", "CZ": "Czechia", "SK": "Slovakia",
    "BG": "Bulgaria", "RS": "Serbia", "HR": "Croatia", "LT": "Lithuania", "LV": "Latvia", "EE": "Estonia",
    "IS": "Iceland", "LU": "Luxembourg", "MT": "Malta", "CY": "Cyprus", "KZ": "Kazakhstan", "AZ": "Azerbaijan",
    "GE": "Georgia", "PE": "Peru", "UY": "Uruguay", "VE": "Venezuela", "EC": "Ecuador", "PA": "Panama",
    "CR": "Costa Rica", "DO": "Dominican Republic", "MO": "Macao", "MC": "Monaco", "BN": "Brunei",
    "MU": "Mauritius",
})
COUNTRY_ALIASES.update({
    "iran": "IR", "syria": "SY", "laos": "LA", "bolivia": "BO", "tanzania": "TZ", "moldova": "MD",
    "palestine": "PS", "taiwan": "TW", "north korea": "KP", "ivory coast": "CI", "cape verde": "CV",
    "drc": "CD", "democratic republic of the congo": "CD",
})
COUNTRY_MAP = _build_country_map()


def _build_prefix_words():
    """Title words of official country names ("Kingdom of", "Islamic Republic of", "Hashemite Kingdom of" ...)
    are learned from the country data itself (pycountry), so no title is typed by hand."""
    words = {"of", "the"}
    if pycountry:
        for c in pycountry.countries:
            official = getattr(c, "official_name", None) or ""
            if " of " in official:
                head = _k(official.split(" of ", 1)[0]).split()
                if 0 < len(head) <= 3:
                    words.update(head)
    return {w for w in words if w in ("of", "the") or w not in COUNTRY_MAP}  # a country name is never a title


PREFIX_WORDS = _build_prefix_words()
FUZZY_KEYS = sorted(k for k in COUNTRY_MAP if len(k) >= 5 and len(k.split()) <= 4)

SHORT_OK = {"uae", "usa", "uk", "ksa"}  # short names allowed inside a longer part
AMBIGUOUS = {"georgia", "jordan", "jersey", "chad", "guinea", "niger", "mali", "turkey", "lebanon", "panama",
             "peru", "cuba", "granada", "malta"}  # also street / city / state names: only accepted as a whole part
CITY_STATES = {"SG", "HK", "MO", "MC"}

_US = ("AL Alabama,AK Alaska,AZ Arizona,AR Arkansas,CA California,CO Colorado,CT Connecticut,DE Delaware,"
       "DC District of Columbia,FL Florida,GA Georgia,HI Hawaii,ID Idaho,IL Illinois,IN Indiana,IA Iowa,"
       "KS Kansas,KY Kentucky,LA Louisiana,ME Maine,MD Maryland,MA Massachusetts,MI Michigan,MN Minnesota,"
       "MS Mississippi,MO Missouri,MT Montana,NE Nebraska,NV Nevada,NH New Hampshire,NJ New Jersey,"
       "NM New Mexico,NY New York,NC North Carolina,ND North Dakota,OH Ohio,OK Oklahoma,OR Oregon,"
       "PA Pennsylvania,RI Rhode Island,SC South Carolina,SD South Dakota,TN Tennessee,TX Texas,UT Utah,"
       "VT Vermont,VA Virginia,WA Washington,WV West Virginia,WI Wisconsin,WY Wyoming")
_INDIA = ("andhra pradesh,arunachal pradesh,assam,bihar,chhattisgarh,goa,gujarat,haryana,himachal pradesh,"
          "jharkhand,karnataka,kerala,madhya pradesh,maharashtra,manipur,meghalaya,mizoram,nagaland,odisha,"
          "orissa,rajasthan,sikkim,tamil nadu,tamilnadu,telangana,tripura,uttar pradesh,uttarakhand,"
          "west bengal,jammu and kashmir,ladakh,puducherry,pondicherry")
_CANADA = ("ontario,quebec,british columbia,alberta,manitoba,saskatchewan,nova scotia,new brunswick,"
           "newfoundland and labrador,prince edward island")
_AUSTRALIA = ("new south wales,queensland,western australia,south australia,tasmania,northern territory,"
              "australian capital territory")
US_ABBR = {x[:2] for x in _US.split(",")}
US_STATE_NAMES = {_k(x[3:]) for x in _US.split(",")}
REGION_COUNTRY = {_k(x[3:]): "US" for x in _US.split(",")}
for _iso, _names in (("IN", _INDIA), ("CA", _CANADA), ("AU", _AUSTRALIA)):
    for _n in _names.split(","):
        REGION_COUNTRY[_k(_n)] = _iso

_CITIES = {
    "OM": "muscat,salalah,sohar,nizwa,rusayl,duqm,barka,ibri,buraimi",
    "QA": "doha,al khor,lusail", "BH": "manama,riffa", "KW": "kuwait city,hawalli,salmiya",
    "SA": "riyadh,jeddah,dammam,jubail,khobar,al khobar,yanbu,mecca,medina,dhahran,tabuk",
    "AE": "dubai,abu dhabi,sharjah,ajman,ras al khaimah,fujairah,umm al quwain,al ain",
    "IQ": "baghdad,basra,al basra,erbil,mosul,kirkuk,najaf,karbala", "JO": "amman,aqaba",
    "EG": "cairo,alexandria,giza", "LB": "beirut", "IR": "tehran",
    "IN": ("mumbai,delhi,new delhi,chennai,bengaluru,bangalore,hyderabad,kolkata,pune,ahmedabad,gurgaon,gurugram,"
           "noida,jaipur,kochi,cochin,coimbatore,chandigarh,surat,lucknow,nagpur,visakhapatnam,"
           "thiruvananthapuram,madurai,indore,bhopal,vadodara,mangalore"),
    "PK": "karachi,lahore,islamabad", "BD": "dhaka,chittagong", "LK": "colombo",
    "GB": "london,manchester,birmingham,edinburgh,glasgow,leeds,bristol,liverpool,milton keynes",
    "US": "new york,houston,chicago,san francisco,los angeles,dallas,boston,seattle,atlanta,austin,san jose,denver,miami",
    "DE": "berlin,munich,hamburg,frankfurt,cologne,stuttgart,essen", "FR": "paris,lyon,marseille,lille",
    "NL": "amsterdam,rotterdam,the hague,utrecht", "ES": "madrid,barcelona", "IT": "milan,rome", "CH": "zurich,geneva",
    "JP": "tokyo,osaka,yokohama", "CN": "beijing,shanghai,shenzhen,guangzhou", "HK": "hong kong",
    "AU": "sydney,melbourne,brisbane,perth,adelaide", "CA": "toronto,vancouver,montreal,calgary", "NG": "lagos,abuja",
    "KE": "nairobi", "ZA": "johannesburg,cape town,durban", "TR": "istanbul,ankara", "SG": "singapore",
    "MY": "kuala lumpur", "TH": "bangkok", "ID": "jakarta", "PH": "manila", "VN": "hanoi,ho chi minh city",
    "KR": "seoul", "MX": "mexico city",
}
CITY_COUNTRY = {_k(n): iso for iso, names in _CITIES.items() for n in names.split(",")}
CITY_RE = re.compile(r"\b(?:%s)\b" % "|".join(re.escape(k) for k in sorted(CITY_COUNTRY, key=len, reverse=True)))

DIAL_CODES = {
    "968": "OM", "971": "AE", "966": "SA", "974": "QA", "965": "KW", "973": "BH", "964": "IQ", "962": "JO",
    "91": "IN", "92": "PK", "880": "BD", "94": "LK", "44": "GB", "65": "SG", "60": "MY", "61": "AU", "49": "DE",
    "33": "FR", "31": "NL", "39": "IT", "34": "ES", "41": "CH", "81": "JP", "86": "CN", "852": "HK", "82": "KR",
    "90": "TR", "20": "EG", "234": "NG", "254": "KE", "27": "ZA",
}


def dial_region(num):
    """Country from the +<code> prefix of a phone number (used when the phonenumbers library is missing)."""
    if not num.strip().startswith("+"):
        return None
    d = re.sub(r"\D", "", num)
    return next((DIAL_CODES[d[:n]] for n in (3, 2, 1) if d[:n] in DIAL_CODES), None)


# Things that are not place names: PO box, postal code, CR number, VAT number, website, plus code
JUNK_PATTERNS = [
    ("po_box", re.compile(r"\bP\.?\s?O\.?\s?Box\b[\s:.#-]*([A-Za-z0-9-]+)", re.I)),
    ("postal_code", re.compile(
        r"\b(?:postal|zip|pin)\s*code\b[\s:.#-]*(\d{3,8}|[A-Z]{1,2}\d[A-Z\d]?\s?\d[A-Z]{2})", re.I)),
    ("cr_number", re.compile(
        r"\b(?:C\.?\s?R\.?|commercial\s+reg(?:istration)?)(?:\s*(?:no|number|#)\b\.?)?[\s:.#-]*(\d[\d-]{3,})", re.I)),
    ("vat_number", re.compile(
        r"\b(?:VAT|TRN|TIN|GSTIN?|CIN)\b(?:\s*(?:no|number|#)\b\.?)?[\s:.#-]*([A-Z0-9][A-Z0-9-]{4,})", re.I)),
    ("plus_code", re.compile(r"\bplus\s*code\b[\s:.-]*([A-Z0-9]{2,8}\+[A-Z0-9]{2,}(?:\s+[A-Za-z]+)?)", re.I)),
    ("website", re.compile(
        r"(?:https?://|www\.)\S+|\b(?:[A-Za-z0-9-]+\.)+(?:com|org|net|edu|gov|info|biz|co|io|ai|app|dev|[a-z]{2})\b",
        re.I)),
]
NOT_POSTAL_CTX = re.compile(
    r"\b(?:way|block|plot|road|rd|street|st|no|number|building|bldg|unit|floor|level|villa|house|flat|suite|"
    r"office|shop|sector|phase|gate|zone)\.?\s*$", re.I)


def strip_junk(text, other):
    """Removes junk from the address text and stores it in `other` (first value of each kind)."""
    for key, rx in JUNK_PATTERNS:
        def repl(m, key=key):
            other.setdefault(key, (m.group(1) if m.groups() else m.group(0)).strip(" .,-"))
            return ", "
        text = rx.sub(repl, text)
    return text


def split_postal(part):
    """'Chennai - 600034' -> ('Chennai', '600034', None). 'TX 77001' -> ('', '77001', 'TX')."""
    part = part.strip()
    if re.fullmatch(r"(?:19|20)\d{2}", part.strip("()' ")):   # idhu year, postal code illa
        return part, None, None
    m = POSTAL_RE.search(part)
    if m:
        place = (part[:m.start()] + " " + part[m.end():]).strip(" -–")
        us = re.fullmatch(r"([A-Z]{2})\s+(\d{5}(?:-\d{4})?)", m.group(0))
        if us and us.group(1) in US_ABBR:
            return place, us.group(2), us.group(1)
        return place, m.group(0), None
    m = re.search(r"(?:^|[\s\-–])(\d{4,6}|\d{3}\s\d{2,3})$", part)  # also "411 013" (PIN written with a space)
    if m and " " in m.group(1) and re.search(r"\d", part[:m.start(1)]):
        m = None
    if m:
        before = part[:m.start(1)].strip(" -–")
        if not before:
            return "", m.group(1), None
        if not STREET_RE.search(before) and not NOT_POSTAL_CTX.search(before):
            return before, m.group(1), None
    m = re.match(r"^(\d{5})\s+([^\d]+)$", part)  # "80331 Munich"
    if m and not STREET_RE.search(m.group(2)):
        return m.group(2).strip(), m.group(1), None
    return part, None, None


def country_in_part(part):
    """Finds a country name inside one address part (also 'Sultanate of Oman', 'Oman PO Box').
    Returns (iso, text_before_country, text_after_country, whole_part) or None."""
    tokens = part.split()
    pairs = [(i, _k(t)) for i, t in enumerate(tokens)]
    pairs = [(i, w) for i, w in pairs if w]
    words = [w for _, w in pairs]
    best, covered = None, 0
    for s in range(len(words)):
        if s < covered:
            continue
        for n in range(min(7, len(words) - s), 0, -1):
            cand = " ".join(words[s:s + n])
            iso = COUNTRY_MAP.get(cand)
            if not iso:
                continue
            s2 = s
            while s2 > 0 and words[s2 - 1] in PREFIX_WORDS:  # title words learned from the country data
                s2 -= 1
            if 0 < s2 < s and set(words[s2:s]) <= {"of", "the"}:
                # unknown title "<Title> of <Country>": the words before "of" are the title, not a city
                s2 = 0 if (s2 <= 4 and not re.search(r"\d", part)) else s2 - 1
            prefix = " ".join(tokens[:pairs[s2][0]]).strip(" -–,.")
            suffix = " ".join(tokens[pairs[s + n - 1][0] + 1:]).strip(" -–,.")
            whole = not prefix and re.fullmatch(r"[\W\d]*", suffix) is not None
            if not whole and ((len(cand) <= 3 and cand not in SHORT_OK) or cand in AMBIGUOUS):
                continue
            if cand == "mexico" and s > 0 and words[s - 1] == "new":
                continue
            best, covered = (iso, prefix, suffix, whole), s + n
            break
    return best


def place_known(parts):
    """True when the parts contain a country name, a state / province or a well-known city."""
    if find_country(parts)[0]:
        return True
    return any(_k(split_postal(x)[0]) in REGION_COUNTRY or CITY_RE.search(_k(x)) for x in parts)


def fuzzy_country(text):
    """Country for a last address part with a small spelling mistake ("Qatarr"). Very strict on purpose."""
    k = _k(text)
    if re.search(r"\d", text) or CITY_RE.search(k):
        return None
    words = k.split()
    while words and words[0] in PREFIX_WORDS:
        words = words[1:]
    k = " ".join(words)
    if len(k) < 5 or len(words) > 4:
        return None
    m = difflib.get_close_matches(k, FUZZY_KEYS, n=1, cutoff=0.9)
    return COUNTRY_MAP[m[0]] if m else None


def find_country(parts):
    """Used by looks_like_address: (iso, remaining_parts, matched_part)."""
    for i in range(len(parts) - 1, -1, -1):
        hit = country_in_part(parts[i])
        if hit and (hit[3] or i == len(parts) - 1):
            return hit[0], parts[:i] + parts[i + 1:], parts[i]
    return None, parts, ""


def analyze_address(text):
    """Splits an address into street / city / country. Everything else (PO box, postal code, state,
    CR number, website ...) goes to `other`.
    Country: explicit country name > state / province > well-known city. The part before the country
    (ignoring state and postal code) is the city."""
    other = {}
    text = strip_junk(text, other)
    parts = [x.strip(" .:;-–") for x in re.split(r"[,;|\n]", text)]
    parts = [x for x in parts if x and not LABEL_ONLY.match(x) and not UI_PART.match(x)]
    items = []
    for p in parts:
        place, postal, state = split_postal(p)
        items.append({"raw": p, "text": place, "postal": postal, "state": state})
    info = {"address": ", ".join(parts), "street": None, "city": None, "country_code": None, "other": None}
    iso, b_items, extra = None, items, []

    # 1) explicit country name
    for i in range(len(items) - 1, -1, -1):
        it = items[i]
        if not it["text"]:
            continue
        if it["postal"] and re.fullmatch(r"\d{5}(?:-\d{4})?", it["postal"]) and _k(it["text"]) in US_STATE_NAMES:
            continue  # "Atlanta, Georgia 30303" is a US state, not the country Georgia
        hit = country_in_part(it["text"])
        if not hit:
            continue
        c_iso, prefix, suffix, whole = hit
        if whole or not any(x["text"] for x in items[i + 1:]):
            iso = c_iso
            b_items = items[:i] + ([{"raw": prefix, "text": prefix, "postal": None, "state": None}] if prefix else [])
            extra = [x["raw"] for x in items[i + 1:] if x["raw"]]
            if it["postal"]:
                other.setdefault("postal_code", it["postal"])
            if suffix:
                digits = re.sub(r"\D", "", suffix)
                if re.fullmatch(r"[\W\d]*", suffix):
                    if digits:
                        other.setdefault("postal_code", digits)
                else:
                    extra.append(suffix)
            break

    # 2) no country name: use the state / province
    if iso is None:
        for i in range(len(items) - 1, -1, -1):
            r = "US" if items[i]["state"] else REGION_COUNTRY.get(_k(items[i]["text"]))
            if r:
                iso, b_items = r, items[:i + 1]
                extra = [x["raw"] for x in items[i + 1:] if x["raw"]]
                break

    # 2b) still nothing: tolerate a small spelling mistake in the last part
    if iso is None:
        last = next((i for i in range(len(items) - 1, -1, -1) if items[i]["text"]), None)
        fz = fuzzy_country(items[last]["text"]) if last is not None else None
        if fz:
            iso, b_items = fz, items[:last]
            extra = [x["raw"] for x in items[last + 1:] if x["raw"]]

    # 3) city = the last place part before the country (state and postal code are skipped)
    state_seen, cand = False, None
    for idx in range(len(b_items) - 1, -1, -1):
        it = b_items[idx]
        if it["postal"] and not re.fullmatch(r"(?:19|20)\d{2}", it["postal"]):
            other.setdefault("postal_code", it["postal"])
        if it["state"]:
            other.setdefault("state", it["state"])
            state_seen = True
        if not it["text"]:
            continue
        if not state_seen and _k(it["text"]) in REGION_COUNTRY and _k(it["text"]) not in ("puducherry", "pondicherry"):
            other.setdefault("state", it["text"])
            state_seen = True
            continue
        cand = idx
        break
    if cand is not None:
        ctext = b_items[cand]["text"]
        if STREET_RE.search(ctext) or re.search(r"\d", ctext):  # street-like: city is unknown
            info["street"] = ", ".join(x["text"] for x in b_items[:cand + 1] if x["text"]) or None
        else:
            info["city"] = ctext
            info["street"] = ", ".join(x["text"] for x in b_items[:cand] if x["text"]) or None

    # 4) still no country: well-known city names
    if iso is None:
        for it in reversed(items):
            ms = list(CITY_RE.finditer(_k(it["text"])))
            if ms:
                iso = CITY_COUNTRY[ms[-1].group(0)]
                break
    if iso in CITY_STATES and not info["city"]:
        info["city"] = country_name(iso)  # Singapore, Hong Kong ...
    if extra:
        other["extra"] = extra
    info["country_code"] = iso
    info["other"] = other or None
    return info


def merge_entry(e, label, phones, emails):
    """Same address found again (other page / JSON-LD): keep one entry, add the extra details."""
    if label and e["_type"] == "unlabeled":
        e["_type"] = TYPE_NAMES.get(label, label)
    phones, _ = clean_phones(phones)
    have = {re.sub(r"\D", "", p["number"]) for p in e["phones"]}
    for p in phones:
        if re.sub(r"\D", "", p["number"]) not in have:
            e["phones"].append(p)
    e["emails"] += [m for m in emails if m not in e["emails"]]


def format_jsonld_address(a):
    if isinstance(a, str):
        return clean(a)
    if isinstance(a, dict):
        parts = [a.get("streetAddress"), a.get("addressLocality"),
                 " ".join(x for x in [a.get("addressRegion"), a.get("postalCode")] if x), a.get("addressCountry")]
        parts = [p.get("name") if isinstance(p, dict) else p for p in parts]
        return clean(", ".join(str(p) for p in parts if p))
    return ""


def jsonld_parts(a):
    if not isinstance(a, dict):
        return {}
    s = lambda x: clean(x) if isinstance(x, str) and x.strip() else None
    return {"street": s(a.get("streetAddress")), "city": s(a.get("addressLocality")),
            "state": s(a.get("addressRegion")), "postal_code": s(a.get("postalCode")),
            "country_code": country_to_iso(a.get("addressCountry"))}

REG_SENT = re.compile(
    r"(registered (?:office|address)|principal place of business|head ?office|headquarters)"
    r"\s*(?:is\s+)?(?:at|in|:)\s+(.{15,200}?)"
    r"(?=\s+and\s+company\b|\s+with\s+company\b|[;]|\.\s|$)", re.I)

def get_addresses(pages):
    entries, keys, pcs = [], [], []

    def add(label, text, parts=None, phones=None, emails=None):
        phones, emails = phones or [], emails or []
        info = analyze_address(text)
        if not valid_address(info, has_parts=bool((parts or {}).get("street"))):
            return  # phone-number list, slogan, country name only ...
        k = re.sub(r"\W+", "", info["address"].lower())
        if not k:
            return
        pc = (re.findall(r"\b(\d{3}\s?\d{3}|\d{5})\b", info["address"]) or [""])[-1].replace(" ", "")
        nums = set(re.findall(r"\b\d[\d/]{3,}\b", info["address"]))  # building / plot numbers
        cname = country_name(info["country_code"])
        idx = next((i for i, x in enumerate(keys)
                    if k in x or x in k or k[:24] == x[:24] or (pc and pc == pcs[i])
                    or len(nums & entries[i]["_nums"]) >= 2
                    or (not info["street"] and info["city"] and info["city"] == entries[i]["city"]
                        and cname == entries[i]["country"])), None)
        if idx is not None:
            merge_entry(entries[idx], label, phones, emails)
            return
        other = dict(info["other"] or {})
        for kk, v in (parts or {}).items():  # JSON-LD gives exact values: they win
            if v and kk in ("street", "city", "country_code"):
                info[kk] = v
            elif v and kk in ("state", "postal_code"):
                other[kk] = v
        phones, phone_region = clean_phones(phones)
        iso = info["country_code"] or phone_region \
            or next((r for r in (dial_region(p["number"]) for p in phones) if r), None)
        keys.append(k)
        pcs.append(pc)
        entries.append({
            "address": info["address"],
            "street": info["street"],
            "city": info["city"],
            "country": country_name(iso),
            "other": other or None,
            "phones": phones,
            "emails": list(emails),
            "_nums": nums,
            "_type": TYPE_NAMES.get(label, label) if label else "unlabeled",
        })

    for p in pages:
        # 1) JSON-LD (schema.org) addresses
        for node in walk(p["jsonld"]):
            if node.get("address"):
                is_org = bool(re.search(r"Organization|Corporation|Company", str(node.get("@type", ""))))
                raw_phones, emails = jsonld_contacts(node)
                for a in (node["address"] if isinstance(node["address"], list) else [node["address"]]):
                    t = format_jsonld_address(a)
                    if t:
                        parts = jsonld_parts(a)
                        region = parts.get("country_code") or analyze_address(t)["country_code"]
                        phones = [describe_phone(n, l, region) for n, l in raw_phones]
                        add("hq" if is_org else None, t, parts=parts, phones=phones, emails=emails)

        # 1b) Google Maps embed / link: the address is inside ?q=
        for el in p["soup"].find_all(["iframe", "a"]):
            src = el.get("src") or el.get("href") or ""
            if re.search(r"google\.[a-z.]+/maps|maps\.google|goo\.gl/maps", src):
                qs = parse_qs(urlparse(src).query)
                q = (qs.get("q") or qs.get("query") or qs.get("daddr") or [""])[0]
                if q and not re.fullmatch(r"[-\d.,\s+]+", q) and looks_like_address(q):
                    add(None, q)

        # 2) HTML blocks: full scan on the contact page, only footer / <address> on other pages
        for el in p["soup"].find_all(["address", "li", "div", "p", "td"]):
            if el.find(["li", "div", "ul", "address", "table"]) or (el.name == "p" and el.find_parent("li")):
                continue
            if p["cat"] not in ("contact", "legal", "about") and not p.get("virtual") \
                    and not (el.name == "address" or el.find_parent("footer")):
                continue
            if el.find_parent(["nav", "header"]):
                continue
            head = el.find(H_TAGS + ["strong", "b"])
            prev = el.find_previous_sibling()
            sib_head = None
            if prev is not None and prev.name != "h1":
                pt = clean(prev.get_text(" "))
                if 2 <= len(pt) <= 40 and not re.search(r"\d", pt):  # short text like a city / label
                    sib_head = pt
            name = clean(head.get_text(" ")) if head else sib_head
            if name and GENERIC_TITLE.match(name):
                name = None
            lines = [clean(x) for x in el.get_text("|").split("|")]
            lines = [x for x in lines if x and x != name]
            text = re.sub(r",\s*,", ",", ", ".join(lines))
            text = strip_contacts(CUT.sub("", text).strip(" ,;|-"))
            label = label_of(name, text[:60])
            text = LABEL_STRIP.sub("", text).strip(" ,;|-")
            if looks_like_address(text):
                phones, emails = extract_contacts(contact_nodes(el), analyze_address(text)["country_code"])
                add(label, text, phones=phones, emails=emails)

    for p in pages:   # "... registered office at <address> and company number ..." sentences
        if p["cat"] not in ("legal", "contact", "about"):
            continue
        for m in REG_SENT.finditer(clean(p["soup"].get_text(" "))):
            add(label_of(m.group(1)), m.group(2).strip(" ,.;"))

    out = {"registered": [], "headquarters": [], "representative": [], "branch": [], "unlabeled": []}
    for e in entries:
        e.pop("_nums", None)
        e["phones"] = dedupe_phones(e["phones"])
        out[e.pop("_type")].append(e)
    return out


# ---------------------------------------------------------------------
#  People / social
# ---------------------------------------------------------------------
def get_people(pages):
    board, mgmt, seen = [], [], set()
    for p in pages:
        if p["cat"] not in ("team", "about"):
            continue
        path = urlparse(p["url"]).path.lower()
        on_board_page = bool(re.search(r"board|director|governance|aufsichtsrat", path)) \
            and not re.search(r"executive|management|leadership|team", path)
        for el in p["soup"].find_all(["p", "span", "h4", "h5", "h6", "small", "em", "li", "div"]):
            txt = clean(el.get_text(" "))
            if not 3 < len(txt) < 70 or not DESIG.search(txt) or el.find(["p", "div", "li"] + H_TAGS):
                continue
            if len(txt.split()) > 8 or txt.endswith("."):  # a sentence, not a job title
                continue
            if el.find_parent(["nav", "header", "footer"]) or any(
                    NOISE.search(" ".join(a.get("class", [])) + " " + (a.get("id") or "")) for a in el.parents):
                continue
            for prev in el.find_all_previous(string=True, limit=8):
                t = clean(prev)
                if t and t != txt and prev.parent.name not in ("script", "style"):
                    if NAME_RE.match(t) and not NOT_NAME.match(t) and t not in seen:
                        seen.add(t)
                        (board if on_board_page or BOARD_RE.search(txt) else mgmt).append({"name": t, "designation": txt})
                    break
    return board[:40], mgmt[:40]


def dedupe_people(people):
    """'Hafidh Saif' and 'Hafidh Saif Majid Al Mahru' are cut-off copies of the full name: keep the longest."""
    keep = []
    for p in sorted(people, key=lambda x: -(len(x["name"]) + len(x["designation"]))):
        n = p["name"].lower().strip()
        if any(o["name"].lower().startswith(n) for o in keep):
            continue
        keep.append(p)
    order = {id(p): i for i, p in enumerate(people)}
    return sorted(keep, key=lambda p: order[id(p)])


LEGAL_PEOPLE = re.compile(
    r"(Geschäftsführer(?:in)?|Geschäftsleitung|Vorstand|Managing Directors?|Directors?|Authori[sz]ed Representatives?)"
    r"\s*[:\-]\s*(.{3,200}?)(?=\s+(?:Registergericht|Handelsregister|Register|USt|VAT|Tel|Telefon|Phone|E-?Mail|Fax|"
    r"Sitz|Amtsgericht|Registered|Company|Steuer)\b|$)")


def get_legal_people(pages):
    """Lines like 'Geschäftsführer: Name1, Name2' on Impressum / Legal pages."""
    out = []
    for p in pages:
        if p["cat"] != "legal":
            continue
        for role, names in LEGAL_PEOPLE.findall(clean(p["soup"].get_text(" "))):
            for n in re.split(r"\s*(?:,|;|&|\bund\b|\band\b|\bet\b)\s*", names):
                n = n.strip(" .")
                if NAME_RE.match(n):
                    out.append({"name": n, "designation": role})
    return out


def is_profile(u):
    segs = [x for x in urlparse(u).path.lower().split("/") if x]
    return 0 < len(segs) <= 3 and not any(x in BAD_SEG for x in segs)


def get_social(pages):
    urls = [u for p in pages for _, u in p["links"]]
    for p in pages:  # JSON-LD "sameAs"
        for node in walk(p["jsonld"]):
            same = node.get("sameAs")
            if same:
                urls += [same] if isinstance(same, str) else [x for x in same if isinstance(x, str)]
    out = {}
    for u in urls:
        h = host(u)
        for dom, name in SOCIAL.items():
            if (h == dom or h.endswith("." + dom)) and is_profile(u) \
                    and not any(x in u.lower() for x in ("sharer", "/share", "intent/", "dialog/")):
                out.setdefault(name, u)
    return out


def none_if_empty(v):
    return v if v else None


from urllib.parse import quote

DATA_KEYS = [
    "About Company", "Vision & Mission", "Support collateral", "Accomplishments Certificate", "Awards list",
    "Achievements Document", "Registered Office Address", "Corporate Headquarters Address",
    "Branch Office Address", "Representative Office Address", "Social Media links", "Board Members",
    "Management Team members",
]


ANTHROPIC_KEY = ""
AI_MODEL = os.getenv("AI_MODEL", "claude-sonnet-5-5")

AI_FIELDS = {
    "About Company": "2-3 sentence description of the company (string)",
    "Vision & Mission": 'object such as {"vision": "...", "mission": "..."}',
    "Awards list": 'list of {"title": "...", "event": "...", "year": 2024}',
    "Registered Office Address": "list of full postal address strings",
    "Corporate Headquarters Address": "list of full postal address strings",
    "Branch Office Address": "list of full postal address strings (max 5)",
    "Representative Office Address": "list of full postal address strings",
    "Board Members": 'list of {"name": "...", "designation": "..."}',
    "Management Team members": 'list of {"name": "...", "designation": "..."}',
    "Social Media links": 'object such as {"linkedin": "https://..."} (official accounts only)',
}


def normalize_ai(key, v):
    """Converts the AI answer into the same shape the crawler returns. Bad values become None."""
    if not v:
        return None
    if key == "About Company":
        return clean(v) if isinstance(v, str) else None
    if key in ("Vision & Mission", "Social Media links"):
        if not isinstance(v, dict):
            return None
        out = {str(a): clean(str(b)) for a, b in v.items() if b}
        return out or None
    if key.endswith("Address"):
        out = []
        for a in (v if isinstance(v, list) else [v]):
            if not isinstance(a, str):
                continue
            info = analyze_address(a)
            if not valid_address(info):
                continue
            out.append({"address": info["address"], "street": info["street"], "city": info["city"],
                        "country": country_name(info["country_code"]), "other": info["other"],
                        "phones": [], "emails": []})
        return out or None
    if key in ("Board Members", "Management Team members"):
        out = [{"name": clean(x["name"]), "designation": clean(x.get("designation") or "")}
               for x in (v if isinstance(v, list) else []) if isinstance(x, dict) and x.get("name")]
        return out or None
    if key == "Awards list":
        out = [award_entry(clean(x["title"]), x.get("event"), x.get("year"))
               for x in (v if isinstance(v, list) else []) if isinstance(x, dict) and x.get("title")]
        return out or None
    return None

# bot protection ku - use model and claude api key used.
def ai_fill(url, data):
    """Last layer: fills fields that are still null from public web search.
    Works even when the website itself blocks us. Returns (filled_field_names, error_or_None)."""
    if not ANTHROPIC_KEY:
        return [], "AI web-search fallback is off: set ANTHROPIC_API_KEY to enable it."
    missing = [k for k in AI_FIELDS if data.get(k) is None]
    if not missing:
        return [], None
    spec = "\n".join(f'- "{k}": {AI_FIELDS[k]}' for k in missing)
    prompt = (
        f"Company website: {url}\n"
        "Use web search to find public, verifiable facts about the company that owns this website "
        "(if it is a shop or product site, use the parent company).\n"
        f"Return ONLY one JSON object with exactly these keys:\n{spec}\n"
        "Rules: use null when you cannot confirm a fact from a reliable source. Never guess or invent. "
        "Prefer the company's own corporate site, annual reports, regulatory filings and Wikipedia. "
        "Addresses must be complete postal addresses. No markdown and no explanation, JSON only.")
    try:
        r = requests.post(
            "https://api.anthropic.com/v1/messages", timeout=120,
            headers={"x-api-key": ANTHROPIC_KEY, "anthropic-version": "2023-06-01",
                     "content-type": "application/json"},
            json={"model": AI_MODEL, "max_tokens": 2500,
                  "tools": [{"type": "web_search_20250305", "name": "web_search", "max_uses": 5}],
                  "messages": [{"role": "user", "content": prompt}]})
        if r.status_code != 200:
            return [], f"AI web-search fallback failed: HTTP {r.status_code}: {r.text[:300]}"
        text = "".join(b.get("text", "") for b in r.json().get("content", []) if b.get("type") == "text")
        m = re.search(r"\{.*\}", text, re.S)
        got = json.loads(m.group(0)) if m else {}
    except Exception as e:
        return [], f"AI web-search fallback failed: {str(e)[:200]}"
    filled = []
    for k in missing:
        v = normalize_ai(k, got.get(k))
        if v:
            data[k] = v
            filled.append(k)
    return filled, None
#  use model gemini 
GEMINI_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.7-flash")


def gemini_fill(url, data):
    """Free AI layer: Gemini + Google Search grounding. Fills only the fields that are still null."""
    if not GEMINI_KEY:
        return [], "Gemini web-search fallback is off: set GEMINI_API_KEY (free key from aistudio.google.com)."
    missing = [k for k in AI_FIELDS if data.get(k) is None]
    if not missing:
        return [], None
    spec = "\n".join(f'- "{k}": {AI_FIELDS[k]}' for k in missing)
    prompt = (
        f"Company website: {url}\n"
        "Use web search to find public, verifiable facts about the company that owns this website "
        "(if it is a shop or product site, use the parent company).\n"
        f"Return ONLY one JSON object with exactly these keys:\n{spec}\n"
        "Rules: use null when you cannot confirm a fact from a reliable source. Never guess or invent. "
        "Prefer the company's own corporate site, annual reports, regulatory filings and Wikipedia. "
        "Addresses must be complete postal addresses. No markdown and no explanation, JSON only.")
    try:
        r = requests.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent",
            timeout=120, headers={"x-goog-api-key": GEMINI_KEY, "content-type": "application/json"},
            json={"contents": [{"parts": [{"text": prompt}]}], "tools": [{"google_search": {}}]})
        if r.status_code != 200:
            return [], f"Gemini fallback failed: HTTP {r.status_code}: {r.text[:300]}"
        parts = r.json()["candidates"][0]["content"]["parts"]
        text = "".join(p.get("text", "") for p in parts)
        m = re.search(r"\{.*\}", text, re.S)
        got = json.loads(m.group(0)) if m else {}
    except Exception as e:
        return [], f"Gemini fallback failed: {str(e)[:200]}"
    filled = []
    for k in missing:
        v = normalize_ai(k, got.get(k))
        if v:
            data[k] = v
            filled.append(k)
    return filled, None


def ai_any(url, data):
    """Tries the Anthropic layer, then the Gemini layer. 'is off' messages are not shown as errors."""
    filled, errs = [], []
    for fn in (ai_fill, gemini_fill):
        try:
            f, e = fn(url, data)
        except Exception as ex:
            f, e = [], f"{fn.__name__} crashed: {str(ex)[:150]}"
        filled += f
        if e and "is off" not in e:
            errs.append(e)
    return filled, (" | ".join(errs) or None)

def wiki_clean(v):
    v = re.sub(r"<ref[^>]*>.*?</ref>|<ref[^>]*/>|<!--.*?-->", "", v, flags=re.S)
    v = re.sub(r"<br\s*/?>", "\n", v, flags=re.I)
    v = re.sub(r"\[\[(?:[^\]|]*\|)?([^\]]*)\]\]", r"\1", v)
    v = re.sub(r"\{\{[^{}|]*\|", "", v)
    v = re.sub(r"\{\{[^{}]*\}\}|\}\}", "", v)
    return v.strip()


def wiki_fill(url, data):
    """Free fallback: HQ city + key people from the Wikipedia infobox. Returns the filled field names."""
    filled = []
    title = wiki_title(url)
    if not title:
        return filled
    try:
        r = SESSION.get("https://en.wikipedia.org/w/api.php", timeout=8, params={
            "action": "parse", "page": title, "prop": "wikitext", "format": "json", "redirects": 1})
        text = r.json()["parse"]["wikitext"]["*"]
    except Exception:
        return filled

    def field(*names):
        for n in names:
            m = re.search(r"\n\|\s*" + n + r"\s*=\s*(.*?)(?=\n\s*\|\s*\w+\s*=|\n\}\})", text, re.S)
            if m and wiki_clean(m.group(1)):
                return wiki_clean(m.group(1))
        return None

    if data.get("Corporate Headquarters Address") is None and data.get("Registered Office Address") is None:
        city, country = field("hq_location_city"), field("hq_location_country")
        full = field("headquarters", "hq_location")
        parts = [x for x in (city, country) if x] or ([full] if full else [])
        if parts:
            c = country or parts[-1].split(",")[-1].strip()
            data["Corporate Headquarters Address"] = [{
                "address": ", ".join(parts), "street": None, "city": city or parts[0].split(",")[0].strip(),
                "country": country_name(country_to_iso(c)) or c, "other": None, "phones": [], "emails": [],
                "note": "From Wikipedia infobox (city level only, no street address)"}]
            filled.append("Corporate Headquarters Address")

    if data.get("Management Team members") is None:
        people = []
        for line in re.split(r"\n|•", field("key_people") or ""):
            line = line.strip(" *•")
            m = re.match(r"^(.+?)\s*\((.+?)\)\s*$", line)
            if m and NAME_RE.match(m.group(1).strip()):
                people.append({"name": m.group(1).strip(), "designation": clean(m.group(2))})
        if people:
            data["Management Team members"] = people[:10]
            filled.append("Management Team members")
    return filled

# 3 free api use here
SEC_HEADERS = {"User-Agent": "CorporateExtractor prithipaa813@gmail.com"}
_SEC_TICKERS = {}


def wd_entity_id(title):
    try:
        r = SESSION.get("https://en.wikipedia.org/w/api.php", timeout=8, params={
            "action": "query", "format": "json", "prop": "pageprops", "ppprop": "wikibase_item",
            "titles": title, "redirects": 1})
        for pg in r.json().get("query", {}).get("pages", {}).values():
            q = pg.get("pageprops", {}).get("wikibase_item")
            if q:
                return q
    except Exception:
        pass
    return None


def wd_claims(qid):
    r = SESSION.get(f"https://www.wikidata.org/wiki/Special:EntityData/{qid}.json", timeout=10)
    ent = r.json()["entities"][qid]
    return ent.get("labels", {}).get("en", {}).get("value"), ent.get("claims", {})


def wd_labels(ids):
    ids = list(dict.fromkeys(ids))[:50]
    if not ids:
        return {}
    r = SESSION.get("https://www.wikidata.org/w/api.php", timeout=10, params={
        "action": "wbgetentities", "ids": "|".join(ids), "props": "labels", "languages": "en", "format": "json"})
    return {k: v.get("labels", {}).get("en", {}).get("value") for k, v in r.json().get("entities", {}).items()}


def wd_ids(claims, prop):
    out = []
    for st in claims.get(prop, []):
        if st.get("rank") == "deprecated" or "P582" in st.get("qualifiers", {}):  # P582 = end date (former)
            continue
        v = (st.get("mainsnak", {}).get("datavalue") or {}).get("value")
        if isinstance(v, dict) and v.get("id"):
            out.append(v["id"])
    return out


def wd_text(claims, prop):
    for st in claims.get(prop, []):
        v = (st.get("mainsnak", {}).get("datavalue") or {}).get("value")
        if isinstance(v, dict) and v.get("text"):
            return clean(v["text"])
        if isinstance(v, str) and v.strip():
            return clean(v)
    return None


def sec_address(label):
    """Official HQ street address of a US-listed company from SEC EDGAR (free)."""
    global _SEC_TICKERS
    try:
        if not _SEC_TICKERS:
            _SEC_TICKERS = SESSION.get("https://www.sec.gov/files/company_tickers.json",
                                       timeout=15, headers=SEC_HEADERS).json()

        def norm(s):
            s = re.sub(r"[^a-z0-9 ]", " ", s.lower())
            s = re.sub(r"\b(inc|corp|corporation|co|company|ltd|plc|holdings?|group|the)\b", " ", s)
            return " ".join(s.split())

        want = norm(label)
        hit = next((v for v in _SEC_TICKERS.values() if want and norm(v["title"]) == want), None)
        if not hit:
            return None
        j = SESSION.get(f"https://data.sec.gov/submissions/CIK{str(hit['cik_str']).zfill(10)}.json",
                        timeout=15, headers=SEC_HEADERS).json()
        b = (j.get("addresses") or {}).get("business") or {}
        if not b.get("street1"):
            return None
        fix = lambda s: re.sub(r"(\d)(St|Nd|Rd|Th)\b", lambda m: m.group(1) + m.group(2).lower(), (s or "").title())
        street = ", ".join(fix(x) for x in (b.get("street1"), b.get("street2")) if x)
        city, st, zp = fix(b.get("city")), b.get("stateOrCountry") or "", b.get("zipCode") or ""
        address = ", ".join(x for x in (street, city, " ".join(x for x in (st, zp) if x)) if x)
        country = "United States" if st in US_ABBR else (b.get("stateOrCountryDescription") or st)
        phone = j.get("phone")
        return {"address": address + ", " + country, "street": street, "city": city, "country": country,
                "other": {"state": st, "postal_code": zp} if zp else None,
                "phones": [{"number": phone, "type": "unknown"}] if phone else [], "emails": [],
                "note": "From SEC EDGAR (official filing)"}
    except Exception:
        return None


def free_fill(url, data):
    """Free fallback with no API key: Wikidata + SEC EDGAR. Returns the filled field names."""
    filled = []
    title = wiki_title(url)
    qid = wd_entity_id(title) if title else None
    if not qid:
        return filled
    try:
        label, claims = wd_claims(qid)
        hq_ids = wd_ids(claims, "P159")[:1]
        ctry_ids = (wd_ids(claims, "P17") + wd_ids(claims, "P495"))[:1]
        roles = [("P169", "Chief Executive Officer", "mgmt"), ("P488", "Chairperson", "board"),
                 ("P3320", "Board member", "board")]
        people = {p: wd_ids(claims, p)[:12] for p, _, _ in roles}
        labels = wd_labels(hq_ids + ctry_ids + [i for v in people.values() for i in v])
    except Exception:
        return filled
    city = labels.get(hq_ids[0]) if hq_ids else None
    country = labels.get(ctry_ids[0]) if ctry_ids else None

    no_hq = lambda: data.get("Corporate Headquarters Address") is None and data.get("Registered Office Address") is None
    if no_hq() and label:
        entry = sec_address(label)
        if entry:
            data["Corporate Headquarters Address"] = [entry]
            filled.append("Corporate Headquarters Address")
    if no_hq():
        street, postal = wd_text(claims, "P6375"), wd_text(claims, "P281")
        if street or city:
            parts = [x for x in (street, city, postal, country) if x]
            data["Corporate Headquarters Address"] = [{
                "address": ", ".join(parts), "street": street, "city": city, "country": country,
                "other": {"postal_code": postal} if postal else None, "phones": [], "emails": [],
                "note": "From Wikidata" + ("" if street else " (city level only, no street address)")}]
            filled.append("Corporate Headquarters Address")
    mgmt, board = [], []
    for prop, role, kind in roles:
        for pid in people[prop]:
            if labels.get(pid):
                (mgmt if kind == "mgmt" else board).append({"name": labels[pid], "designation": role})
    if mgmt and data.get("Management Team members") is None:
        data["Management Team members"] = mgmt
        filled.append("Management Team members")
    if board and data.get("Board Members") is None:
        data["Board Members"] = board
        filled.append("Board Members")
    return filled


def free_layers(url, data):
    filled = []
    for fn in (free_fill, wiki_fill):
        try:
            filled += fn(url, data)
        except Exception:
            pass
    return filled

from functools import lru_cache


def reg_domain(u):
    """about.nike.com -> nike.com ; india.aramco.com -> aramco.com ; shop.bbc.co.uk -> bbc.co.uk"""
    parts = host(u).split(".")
    if len(parts) >= 3 and parts[-2] in ("co", "com", "org", "net", "gov", "ac"):
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


@lru_cache(maxsize=256)
def wiki_title(url):
    """Wikipedia article of the company that owns this website (only when the article links to the same domain)."""
    label, want = brand_of(url), reg_domain(url)
    try:
        r = SESSION.get("https://en.wikipedia.org/w/api.php", timeout=8, params={
            "action": "query", "format": "json", "list": "search", "srsearch": label + " company", "srlimit": 5})
        for hit in r.json().get("query", {}).get("search", []):
            r2 = SESSION.get("https://en.wikipedia.org/w/api.php", timeout=8, params={
                "action": "query", "format": "json", "prop": "extlinks", "titles": hit["title"], "ellimit": 500})
            for pg in r2.json().get("query", {}).get("pages", {}).values():
                for x in pg.get("extlinks", []):
                    l = x.get("*", "")
                    if reg_domain(l if l.startswith("http") else "https:" + l) == want:
                        return hit["title"]
    except Exception:
        pass
    return None


def wiki_about(url):
    title = wiki_title(url)
    if not title:
        return None
    try:
        r = SESSION.get("https://en.wikipedia.org/api/rest_v1/page/summary/" + quote(title.replace(" ", "_")), timeout=8)
        return clean(r.json().get("extract", "")) or None
    except Exception:
        return None

def blocked_response(url, reason):
    print(">>> NEW blocked_response is running", flush=True)
    data = {k: None for k in DATA_KEYS}
    hints = [reason, "This site blocks automated access, so only public fallback data is returned."]
    about = wiki_about(url)
    if about:
        data["About Company"] = about
        hints.append("'About Company' is from Wikipedia (the website itself could not be read).")
    free_filled = free_layers(url, data)
    if not free_filled:
        hints.append("Free fallback (Wikidata / SEC / Wikipedia) found no HQ or key people.")
    ai_filled, ai_err = ai_any(url, data)
    filled = free_filled + ai_filled
    if filled:
        hints.append("Filled from public sources, not read from the site: " + ", ".join(filled))
    if ai_err:
        hints.append(ai_err)
    return {"url": url, "pages_crawled": [], "data": data,
            "diagnostics": {"blocked": True, "filled_by_web_search": filled, "hints": hints}}
# =====================================================================
#  API
# =====================================================================
@app.on_event("shutdown")
def close_browser():
    BROWSER.stop()


@app.get("/extract", response_model=CorporateDataResponse)
def extract_data(
    url: str = Query(..., description="Target company website URL"),
):
    url = url.strip()
    if not url.startswith(("http://", "https://")):
        url = "https://" + url

    state = CrawlState(deep=True, budget=400)      # <-- idhu dhaan miss aachu

    pages, crawl_err = [], None
    try:
        pages = crawl(url, state)
    except Exception as ex:
        crawl_err = str(getattr(ex, "detail", ex))
        traceback.print_exc()
    real = [p for p in pages if not p.get("virtual")]

    # blocked, or a shop / product site without About / Team pages: also look for the corporate site
    if not any(p["cat"] in ("about", "team") for p in real):
        for cu in corporate_candidates(url):
            if state.left() <= 30:
                break
            try:
                probe, _ = timed_load(cu, "about", state, timeout=8)
                if probe and probe["chars"] > 500:
                    pages += crawl(cu, state)
                    real = [p for p in pages if not p.get("virtual")]
                    state.render_errors.add(f"Corporate site used: {cu}")
                    break
            except Exception:
                continue

    if not pages:
        return blocked_response(url, crawl_err or "No page could be read")

    awards, cert_sentences = get_awards_certs(pages)
    cert_sentences = [add_year(c) for c in cert_sentences]
    doc_cert, doc_ach, doc_coll = get_documents(pages)
    addr = get_addresses(pages)
    board, mgmt = get_people(pages)
    board, mgmt = dedupe_people(board), dedupe_people(mgmt)
    known = {m["name"] for m in board + mgmt}
    mgmt += [m for m in get_legal_people(pages) if m["name"] not in known]

    hq = addr["headquarters"][:1]
    unlabeled = list(addr["unlabeled"])
    has_contact = any(p["cat"] in ("contact", "legal") for p in real)
    branch = addr["branch"] + addr["headquarters"][1:]

    data = {
        "About Company": get_about(pages),
        "Vision & Mission": get_vision_mission(pages),
        "Support collateral": none_if_empty(doc_coll),
        "Accomplishments Certificate": none_if_empty(doc_cert + cert_sentences),
        "Awards list": none_if_empty(awards),
        "Achievements Document": none_if_empty(doc_ach),
        "Registered Office Address": none_if_empty(addr["registered"]),
        "Corporate Headquarters Address": none_if_empty(hq),
        "Branch Office Address": none_if_empty(branch + unlabeled),
        "Representative Office Address": none_if_empty(addr["representative"]),
        "Social Media links": none_if_empty(get_social(pages)),
        "Board Members": none_if_empty(board),
        "Management Team members": none_if_empty(mgmt),
    }
    free_filled = free_layers(url, data)

    # still no HQ (no label, nothing from Wikidata / SEC): the first address on the site is a flagged guess
    if data["Corporate Headquarters Address"] is None and unlabeled and not addr["registered"] and has_contact:
        guess = dict(unlabeled[0])
        guess["note"] = "HQ inferred: first address found on the site (no 'headquarters' label)"
        data["Corporate Headquarters Address"] = [guess]
        data["Branch Office Address"] = none_if_empty(branch + unlabeled[1:])

    ai_filled, ai_err = ai_any(url, data)
    ai_filled = free_filled + ai_filled
    ai_filled = free_filled + ai_filled
    hints = []
    if state.left() <= 0:
        hints.append("Time budget reached: result may be partial.")
    if len(real) == 1:
        hints.append("Only the homepage was crawled. No About / Contact links were found.")
    if state.render_errors:
        hints.append("Browser / bot-protection problem: " + " | ".join(state.render_errors))
    elif any(p["chars"] < 300 for p in real):
        hints.append("Very little text on some pages even after browser rendering: the site may be blocking bots, "
                     "or the content loads only after a click / login.")
    empty = [p["url"] for p in real if p["chars"] == 0]
    if empty:
        hints.append(f"{len(empty)} page(s) came back with 0 text: " + ", ".join(empty[:5]))
    if all(v is None for v in data.values()):
        hints.append("All fields are null: the site may be bot-protected, or the content may be in another language.")
    if phonenumbers is None:
        hints.append("Phone types are 'unknown' because 'phonenumbers' is not installed: pip install phonenumbers")
    if pycountry is None:
        hints.append("Country detection is limited because 'pycountry' is not installed: pip install pycountry")
    n_docs = len({u for p in pages for u in p["docs"]})
    if n_docs == 0:
        hints.append("No document links (pdf / doc / ppt / xls) were found on the crawled pages, so "
                     "'Support collateral', 'Accomplishments Certificate' and 'Achievements Document' are empty.")
    if ai_filled:
        hints.append("Filled from public sources (Wikidata / SEC / Wikipedia / AI search), not read from the site: "
                     + ", ".join(ai_filled))
    if ai_err:
        hints.append(ai_err)
    diagnostics = {
        "deep_mode": True,
        "javascript_site": state.js_site,
        "expanded_snapshots": len(pages) - len(real),
        "document_links_found": n_docs,
        "pages": [{"url": p["url"], "type": p["cat"], "kind": p.get("kind", "page"),
                   "text_chars": p["chars"], "rendered": p["rendered"]} for p in pages],
        "filled_by_web_search": ai_filled,
        "hints": hints,
    }
    return {"url": url, "pages_crawled": [p["url"] for p in real], "data": data, "diagnostics": diagnostics}