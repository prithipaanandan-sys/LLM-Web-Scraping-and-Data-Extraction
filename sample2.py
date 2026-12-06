# =====================================================================
#  Advanced Corporate Data Extractor API  (single file, final version)
#
#  RUN (same CMD window):
#      set GEMINI_API_KEY=your_new_key
#      (do NOT set GEMINI_MODEL / ANTHROPIC_API_KEY unless you really use them)
#      uvicorn sample:app --host 192.168.23.152 --port 8000
#
#  Order of work:  crawl site -> r.jina.ai reader (if blocked) -> Wikipedia / Wikidata / SEC (free)
#                  -> Gemini / Gemma (search, then plain) -> Anthropic (only if key + credit)
# =====================================================================
import os
import atexit
import difflib
import io
import json
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time as _time
import traceback
from functools import lru_cache
from urllib.parse import parse_qs, quote, unquote, urlencode, urljoin, urlparse, urlunparse

from bs4 import BeautifulSoup
try:
    from curl_cffi import requests
    from curl_cffi.requests.exceptions import RequestException, Timeout, ConnectionError as _CE
    requests.RequestException = RequestException
    requests.Timeout = Timeout
    requests.ConnectionError = _CE
    SESSION = requests.Session(impersonate="chrome124")
except ImportError:
    import requests
    SESSION = requests.Session()

try:
    import pypdf as _pypdf
except ImportError:
    _pypdf = None

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel


app = FastAPI(
    title="Advanced Corporate Data Extractor API",
    description="Returns corporate profile, addresses, team members and awards as JSON (any country).",
)


@app.exception_handler(Exception)
async def show_errors(request, exc):
    traceback.print_exception(type(exc), exc, exc.__traceback__)
    return JSONResponse({"error": str(exc)[:300]}, status_code=500)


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
SESSION.headers.update({"Accept-Language": "en-US,en;q=0.9"})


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

# Keywords are matched as WHOLE words (plural allowed), so "board" does not match "onboarding".
CATEGORIES = {
    "about": ["about", "about-us", "company", "who-we-are", "who we are", "our-story", "our story", "profile",
              "über uns", "ueber-uns", "unternehmen", "qui-sommes-nous", "quienes-somos", "chi-siamo", "sobre-nos",
              "empresa", "vision", "mission", "values", "history", "overview", "purpose", "corporate", "investor",
              "investors", "investor-relations", "our-company", "company-info", "charter", "principles"],
    "contact": ["contact", "contact-us", "location", "offices", "our-offices", "reach-us", "find-us",
                "get-in-touch", "kontakt", "standort", "contacto", "contatto", "nous-contacter", "global-presence"],
    "team": ["team", "leadership", "leaders", "board", "board-of-directors", "management", "founder", "founders",
             "directors", "executive", "executives", "our-people", "our people", "vorstand", "geschaeftsfuehrung",
             "geschäftsführung", "equipo", "equipe", "direzione", "key-people", "governance"],
    "awards": ["award", "achievement", "recognition", "accomplishment", "milestone", "certificate",
               "certification", "accreditation", "auszeichnung", "champion", "trophy", "trophies", "accolade",
               "honour", "honor", "excellence", "winner", "trust", "security", "compliance"],
    "legal": ["impressum", "imprint", "legal-notice", "legal notice", "legal", "rechtliches",
              "mentions-legales", "aviso-legal"],
    "downloads": ["download", "brochure", "catalog", "catalogue", "publication", "literature",
                  "datasheet", "collateral", "media-kit", "leaflet", "factsheet", "prospekt", "katalog",
                  "sustainability", "annual-report", "impact", "transparency"],
}
CAT_RX = {
    cat: [(k, re.compile(r"(?<![a-z0-9])" + re.escape(k) + r"(?:s|es)?(?![a-z0-9])")) for k in keys]
    for cat, keys in CATEGORIES.items()
}
COMMON_PATHS = {  # paths to try when no link is found
    "about": ["/about", "/about-us", "/company", "/who-we-are", "/our-story"],
    "contact": ["/contact", "/contact-us", "/contacts", "/locations", "/offices"],
    "team": ["/leadership", "/company/leadership", "/team", "/management", "/our-team", "/board-of-directors"],
    "awards": ["/awards", "/recognition", "/achievements", "/trust"],
    "legal": ["/impressum", "/imprint", "/legal-notice"],
    "downloads": ["/downloads", "/download", "/resources", "/brochures", "/catalogue", "/catalog", "/publications", "/sustainability", "/impact"],
}
NEG_PATH = re.compile(
    r"(?<![a-z])(?:news|blog|press|magazine|stories|story|interviews?|case-?stud\w*|customers?|events?|webinars?|"
    r"articles?|releases?|podcasts?|careers?|jobs?|terms|privacy|cookies?|polic(?:y|ies)|whatsapp|disclaimer|"
    r"pricing|login|signin|signup|advisory|advisors?|small-?teams?|red-?team|k12-?terms|aup|acceptable-?use)(?![a-z])"
    r"|/research/(?:team/|[a-z0-9-]{20,})")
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
    r"medal(?:s|list)?|laureate|finalist|honou?ree)\b|"
    r"\b(?:named|recogni[sz]ed|ranked|rated|listed|voted|selected)\b.{0,80}\b(?:best|top|leader|leading|one of|winner|No\.? ?1|most\s+\w+|fortune|forbes|time\s+100|gartner|forrester|idc|fast\s+company|cnbc)\b", re.I)
BAD_AWARD_RE = re.compile(
    r"(?i)\b(?:big\s*brother\s*awards?|verschlossene\s*auster|golden\s*raspberry|razzie|ig\s*nobel|pigasus|public\s*eye\s*award|darwin\s*award)\b")
AWARD_HEAD = re.compile(
    r"(?i)^(?:our\s+)?(?:awards?(?:\s*(?:&|and)\s*\w+)?|champions?|achievements?|recognitions?|accolades|honou?rs|trophies)\b.{0,30}$")
CERT_RE = re.compile(
    r"\bISO(?:/IEC)?\s*\d{4,5}|\bSOC\s*[123](?:\s*Type\s*(?:I|II|1|2))?\b|\bcertified\b|\baccredit\w*|"
    r"\bGDPR\b|\bHIPAA\b|\bCMMI\b|\bPCI[- ]?DSS\b|\bFedRAMP\b|\bB[\s-]Corp(?:oration)?\b|"
    r"\bPublic\s+Benefit\s+Corporation\b|\bLEED\b|\bCE\s+Mark\w*\b", re.I)
CERT_DOC = re.compile(
    r"certificat|\biso[-_ ]?\d|accredit|licen[cs]e|\bsoc[-_ ]?[123]\b|compliance[-_ ]?cert|charter|security[-_ ]?web", re.I)
ACH_DOC = re.compile(
    r"award|achievement|recognition|milestone|accomplishment|annual[-_ ]?report|sustainab[-_ ]?report|"
    r"sustainability.*report|csr[-_ ]?(?:report|project|initiativ|highlight|impact)|\besg[-_ ]?report\b|"
    r"highlights|impact[-_ ]?report|transparency[-_ ]?report|government[-_ ]?requests|public[-_ ]?benefit[-_ ]?report|"
    r"system[-_ ]?card|safety[-_ ]?report|risk[-_ ]?report|alignment[-_ ]?risk", re.I)
COLL_DOC = re.compile(
    r"brochure|catalog|datasheet|data-sheet|whitepaper|white-paper|manual|leaflet|flyer|factsheet|presentation|"
    r"prospekt|katalog|constitution|overview|guide|preview", re.I)
HTML_DOC_PATH = re.compile(
    r"/(?:document|publications?|reports?|whitepapers?)/[\w-]+|"
    r"(?:system-card|annual-report|impact-report|sustainability-report|transparency-report|public-benefit-charter)$", re.I)

# Address detection: postal codes (US, UK, Canada, Netherlands, Japan) + street words (multi-language)
POSTAL_RE = re.compile(
    r"\b[A-Z]{2}\s+\d{5}(?:-\d{4})?\b|\b[A-Z]{1,2}\d[A-Z\d]?\s*\d[A-Z]{2}\b|\b[A-Z]\d[A-Z]\s?\d[A-Z]\d\b|"
    r"\b\d{4}\s?[A-Z]{2}\b|〒\s*\d{3}-?\d{4}")
POBOX_RE = re.compile(r"\bP\.?\s?O\.?\s?Box\b|\bPost(?:al)? (?:Box|Code)\b", re.I)
NUM_ZIP = re.compile(r"\b\d{4,6}\b")
STREET_RE = re.compile(
    r"\b(?:street|st|avenue|ave|road|rd|boulevard|blvd|drive|dr|lane|way|court|square|plaza|floor|suite|tower|"
    r"building|park|campus|parkway|highway|sector|phase|block|plot|industrial|estate|salai|nagar|cross|main|"
    r"rue|via|calle|avenida|rua|piazza)\b\.?|"
    r"stra(?:ß|ss)e|straat|gatan|laan|platz|allee|chome|丁目", re.I)
# words that appear in marketing or legal sentences but almost never in a postal address
SENTENCE_WORDS = re.compile(
    r"\b(?:launched|launches|wins?|won|helps?|helping|offers?|provides?|today|platform|customers?|solutions?|"
    r"software|awarded|award|since|welcome|learn|click|read|our|we|you|your|is|are|was|were|has|have|will|that|"
    r"which|who|with|disputes?|arbitrat\w*|pursuant|hereby|thereof|herein|agreement|clause|party|parties|"
    r"jurisdiction|governed|liabilit\w*|warrant\w*|indemnif\w*|shall|must|determined|sole|rules|procedures)\b", re.I)
GENERIC_TITLE = re.compile(
    r"^(?:contact|kontakt|contacto|contatto|get in touch|our offices?|offices?|locations?|find us|address|adresse)\b", re.I)
CUT = re.compile(r"\s*[,;|]?\s*\b(?:Phone|Ph\.?|Tel\.?|Telephone|Fax|Email|E-mail|Toll Free|Website|Mobile|Mob\.?|Call)\b.*$", re.I)
LABELS = [
    ("registered", re.compile(
        r"registered (?:office|address|seat)|regd\.?\s*office|sitz der gesellschaft|firmensitz|si[eè]ge social|domicilio social", re.I)),
    ("hq", re.compile(r"head ?quarters?|head office|corporate (?:office|address|headquarters)|main office|global (?:office|hq|headquarters)|central office|\bhq\b", re.I)),
    ("rep", re.compile(r"representative office", re.I)),
    ("branch", re.compile(r"branch|regional office|local office|subsidiar|plant|factory|works|warehouse|zonal office", re.I)),
]
LABEL_STRIP = re.compile(
    r"^(?:registered (?:office|address|seat)|regd\.?\s*office|sitz der gesellschaft|firmensitz|corporate (?:headquarters|office|address)|"
    r"head ?quarters?|head office|main office|global (?:office|headquarters)|branch office|representative office|regional office)\s*[:\-–]?\s*", re.I)

# People
DESIG = re.compile(
    r"\b(?:chair(?:man|person|woman)?|ceo|cfo|coo|cto|cio|cmo|chro|cpo|cso|cro|chief [a-z&\s]+ officer|"
    r"managing director|executive director|independent director|non-executive director|board director|director|"
    r"president|vice[\s-]president|svp|evp|avp|founder|co-?founder|company secretary|secretary|partner|"
    r"general counsel|head of [a-z&\s]+|geschäftsführer|vorstand|aufsichtsrat|"
    r"directeur|président|presidente|direktor|gerente|whole[\s-]time director|promoter|board member|trustee)\b", re.I)
BOARD_RE = re.compile(
    r"chair(?:man|person|woman)?|independent director|non-executive|board member|board of directors|"
    r"board director|whole[\s-]time director|nominee director|trustee|aufsichtsrat|long-term benefit trust", re.I)
NOT_NAME = re.compile(
    r"(?i)^(?:our|the|about|meet|contact|vision|mission|leadership|board|team|management|we|why|how|what|who|where|"
    r"read|view|learn|click|explore|discover|download|visit|get|find|see|join|follow|connect|share|watch|listen|"
    r"global|corporate|investor|customer|client|product|service|solution|industry|business|company|group|annual|"
    r"privacy|terms|cookie|legal|career|job|press|media|news|event|award|certificate|quality|safety|sustainability|"
    r"united|north|south|east|west|central|latin|middle|asia|europe|africa|america|australia|india|china|japan|"
    r"politics|economy|history|government|ministry|sultanate|kingdom|republic|state|department|authority)\b")
BAD_NAME_TOKENS = {
    "read", "more", "view", "bio", "profile", "full", "story", "learn", "about", "us", "contact", "get", "in",
    "touch", "quick", "links", "useful", "all", "rights", "reserved", "privacy", "policy", "terms", "conditions",
    "use", "cookie", "notice", "disclaimer", "sitemap", "home", "page", "back", "top", "next", "previous",
    "follow", "share", "download", "pdf", "brochure", "report", "annual", "financial", "investor", "relations",
    "corporate", "governance", "social", "responsibility", "sustainability", "board", "directors", "management",
    "team", "leadership", "executive", "committee", "advisory", "council", "officers", "members", "founders",
    "our", "company", "group", "services", "solutions", "products", "industries", "partners", "clients",
    "customers", "testimonials", "reviews", "case", "studies", "news", "press", "releases", "media", "center",
    "events", "webinars", "blog", "articles", "insights", "resources", "support", "help", "faq", "careers",
    "jobs", "openings", "apply", "now", "join", "login", "sign", "up", "register", "subscribe", "newsletter",
    "headquarters", "office", "registered", "branch", "location", "locations", "address", "phone", "email",
    "awards", "recognition", "achievements", "certificates", "certifications", "iso", "quality", "safety",
    # Non-human / political / organizational words (prevents "politics of Oman", "Ministry of Commerce", etc.)
    "of", "for", "and", "the", "with", "from", "into", "under", "over", "between", "through", "by", "at", "on",
    "politics", "economy", "history", "geography", "culture", "demographics", "government", "ministry",
    "sultanate", "kingdom", "republic", "empire", "federation", "state", "province", "territory", "district",
    "department", "authority", "commission", "agency", "bureau", "chamber", "commerce", "industry", "trade",
    "university", "college", "school", "institute", "academy", "hospital", "clinic", "foundation", "trust",
    "association", "society", "union", "bank", "fund", "holdings", "ventures", "enterprises", "corporation",
    "limited", "incorporated", "gateway", "portal", "platform", "network", "system", "systems", "technology",
    "technologies", "international", "national", "federal", "regional", "central", "public", "private",
    "official", "general", "division", "unit", "section", "sector", "centre",
}
_PARTICLES = {"van", "von", "de", "der", "den", "da", "di", "del", "bin", "ibn", "al", "el", "la", "le", "st", "st."}
_W = r"(?:(?:van|von|de|der|den|da|di|del|bin|ibn|al|el|la|le|st\.?)\s+)?[A-ZÀ-ÖØ-Þ][\w'’.-]*"
NAME_RE = re.compile(rf"^(?:(?:Dr|Mr|Mrs|Ms|Miss|Prof|Shri|Smt|Er|CA|CS|Capt|Col|Gen|Sir|Dame)\.?\s+)*{_W}(?:\s+{_W}){{1,4}}$")
HONORIFIC_RE = re.compile(r"^(?:(?:dr|mr|mrs|ms|miss|prof|shri|smt|er|ca|cs|capt|col|gen|sir|dame)\.?\s+)+", re.I)
NAME_SUFFIX_RE = re.compile(r"(?:[\s,]+(?:jr|sr|ii|iii|iv|phd|mba|md|fca|acs|cfa)\.?)+$", re.I)

SOCIAL = {
    "facebook.com": "facebook", "twitter.com": "x", "x.com": "x", "linkedin.com": "linkedin",
    "instagram.com": "instagram", "youtube.com": "youtube", "youtu.be": "youtube", "github.com": "github",
    "t.me": "telegram", "pinterest.com": "pinterest", "threads.net": "threads", "tiktok.com": "tiktok",
}
BAD_SEG = {"status", "statuses", "posts", "post", "p", "watch", "hashtag", "share", "sharer", "intent", "pulse",
           "feed", "reel", "reels", "photo", "photos", "videos", "events", "groups", "login", "embed", " dialog",
           "sharearticle", " privacy", "tos", "help"}

BOT_PAGE = re.compile(
    r"just a moment|attention required|cf-chl|cf-turnstile|verify you are human|are you a robot|"
    r"access denied|pardon our interruption|px-captcha|datadome|incapsula|request unsuccessful", re.I)


# =====================================================================
#  Helpers + crawling
# =====================================================================
def clean(text):
    text = " ".join((text or "").split())
    return re.sub(r"\s+([.,;:!?])", r"\1", text)


def _norm(s):
    return " ".join(re.sub(r"\W+", " ", (s or "").lower()).split())


def host(url):
    return urlparse(url).netloc.lower().removeprefix("www.")


def brand_of(u):
    """nike.com / about.nike.com -> 'nike'.  adidas-group.com -> 'adidas-group'."""
    parts = host(u).split(".")
    if len(parts) >= 3 and parts[-2] in ("co", "com", "org", "net", "gov", "ac"):
        return parts[-3]
    return parts[-2] if len(parts) >= 2 else parts[0]


CORP_SUBS = {"www", "about", "corporate", "investors", "investor", "ir", "group", "company"}


def reg_domain(u):
    """about.nike.com -> nike.com ; india.aramco.com -> aramco.com ; shop.bbc.co.uk -> bbc.co.uk"""
    parts = host(u).split(".")
    if len(parts) >= 3 and parts[-2] in ("co", "com", "org", "net", "gov", "ac"):
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def allowed_host(u, base):
    """Only allow the exact same domain or official corporate subdomains (company.g2.com, about.nike.com)."""
    hu, hb = host(u), host(base)
    if hu == hb:
        return True
    if reg_domain(u) != reg_domain(base):
        return False
    return hu.split(".")[0] in CORP_SUBS


INDEX_SUFFIX_RE = re.compile(r"/(?:index|default|home)\.(?:html?|php|aspx?|jsp)$", re.I)


def nkey(u):
    """www / no-www, index.html, and trailing slash = same page."""
    pu = urlparse(u)
    path = INDEX_SUFFIX_RE.sub("", pu.path).rstrip("/").lower()
    frag = ("#" + pu.fragment.lower()) if pu.fragment.startswith(("/", "!/")) else ""
    return host(u) + path + frag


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

# Matches hex hashes (MD5/SHA1/SHA256), UUIDs, or gibberish asset IDs that are NOT human-readable document titles
HASH_TITLE_RE = re.compile(
    r"^(?:[0-9a-f]{12,64}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}|"
    r"[0-9a-f]{8,}\s+[0-9a-f]{8,}|(?:doc|file|asset|pdf|upload|media)[\s_-]*[0-9a-f]{6,})$", re.I)
SIZE_NOTE = re.compile(
    r"(?i)[\(\[]\s*(?:(?:click\s+(?:here\s+)?to\s+(?:open|view|download|read)|click\s+here|download|open|view|read)"
    r"|(?:pdf|docx?|xlsx?|pptx?)?[\s,;:-]*[\d.,]*\s*(?:kb|mb|bytes)?)\s*[\)\]]")
CTA_PREFIX_RE = re.compile(
    r"(?i)^(?:(?:read|download|view|open|see|explore|check\s+out|access|get|click\s+(?:here\s+)?(?:to\s+)?"
    r"(?:read|download|view|open)?)\s+(?:our|the|this|full|latest|new|complete)?\s*)+")
CTA_SUFFIX_RE = re.compile(
    r"(?i)\s*(?:[-–|:]\s*)?(?:download\s+pdf|read\s+pdf|view\s+pdf|open\s+pdf|full\s+pdf|pdf\s+report|"
    r"click\s+to\s+open|click\s+here|\(pdf\))\s*$")
GENERIC_DOC_TITLE = re.compile(
    r"(?i)^(?:click\s*here|click\s*to\s*open|download|read\s*more|view|open|pdf|here|learn\s*more|see\s*more|know\s*more|"
    r"read\s*report|view\s*report|download\s*pdf|read\s*pdf|full\s*report|link|document|file|paper|article)\b.{0,12}$|"
    r"^(?:fy\s*)?(?:19|20)\d{2}(?:\s*[-–/]\s*(?:19|20)?\d{2,4})?$")
JSON_NEAR_TITLE_RE = re.compile(
    r'"(?:title|label|name|heading|documentTitle|fileTitle|linkText|caption| internalName)"\s*:\s*"([^"\\]{4,140})"')


def is_hash_title(t):
    """True when `t` is a hex hash (like '96721850b17dfa09b4efe674ccf576a68906e508'), UUID, or gibberish ID."""
    s = clean(t or "")
    if not s or len(s) < 3:
        return True
    s_no_ext = re.sub(r"\.(?:pdf|docx?|pptx?|xlsx?)$", "", s, flags=re.I)
    compact = re.sub(r"[\s_-]+", "", s_no_ext)
    if HASH_TITLE_RE.match(s_no_ext) or HASH_TITLE_RE.match(compact):
        return True
    # Split on whitespace, hyphens, underscores, and dots so hyphenated words ("2025-saudi-aramco-report") are separate tokens
    for tok in re.split(r"[\s/_.-]+", s_no_ext):
        if len(tok) >= 16 and sum(c.isdigit() for c in tok) >= 4 and sum(c.isalpha() for c in tok) >= 4:
            return True
    return False


def clean_topic_title(raw_title):
    """Cleans CTA prefixes ('Read our 2026 Public Benefit Report' -> '2026 Public Benefit Report') and size notes."""
    t = clean(SIZE_NOTE.sub("", raw_title or ""))
    t = clean(CTA_PREFIX_RE.sub("", t))
    t = clean(CTA_SUFFIX_RE.sub("", t))
    t = t.strip(" -–|:•·.,")
    if not t or GENERIC_DOC_TITLE.match(t) or is_hash_title(t):
        return ""
    return t[:1].upper() + t[1:]


def _dom_topic_for_link(el):
    """Finds the starting topic / heading for a document link from its parent card or preceding heading."""
    # 1. Check the link's own text / attributes / child image alt
    for cand in (el.get_text(" "), el.get("title"), el.get("aria-label")):
        ct = clean_topic_title(cand)
        if ct:
            return ct
    img = el.find("img")
    if img:
        ct = clean_topic_title(img.get("alt") or img.get("title"))
        if ct:
            return ct
    # 2. Walk up the card/container (up to 4 levels) and look for a heading (h1-h6, strong) inside the same card
    box = el.parent
    for _ in range(4):
        if box is None or box.name in ("body", "html", "main", "nav", "header", "footer"):
            break
        # Only use this container if it doesn't hold many different PDF links
        pdf_links = [a for a in box.find_all("a", href=True) if is_doc_url(a["href"])]
        if len(pdf_links) <= 2:
            for h in box.find_all(H_TAGS + ["strong", "b", "dt"]):
                ht = clean_topic_title(h.get_text(" "))
                if ht and 4 <= len(ht) <= 130:
                    return ht
        box = box.parent
    # 3. Fallback to the nearest preceding heading on the page
    prev_h = el.find_previous(H_TAGS)
    if prev_h:
        ht = clean_topic_title(prev_h.get_text(" "))
        if ht and 4 <= len(ht) <= 130:
            return ht
    return ""


def _json_topic_near_match(raw, start_pos, end_pos):
    """Searches raw HTML/JSON around a regex-matched PDF URL for an adjacent 'title' or 'label' key."""
    win_start = max(0, start_pos - 700)
    win_end = min(len(raw), end_pos + 700)
    window = raw[win_start:win_end]
    rel_pos = start_pos - win_start
    best_title, best_dist = "", 999999
    for m in JSON_NEAR_TITLE_RE.finditer(window):
        cand = clean_topic_title(m.group(1))
        if not cand or len(cand) < 4:
            continue
        dist = abs(m.start() - rel_pos)
        if dist < best_dist:
            best_title, best_dist = cand, dist
    return best_title


def is_doc_url(u):
    return u.lower().split("?")[0].split("#")[0].endswith(DOC_EXT)


def build_page(content, final, cat):
    raw = content.decode("utf-8", "ignore").replace("\\/", "/") if isinstance(content, bytes) else str(content)
    soup = BeautifulSoup(content, "html.parser")
    docs = {}
    for el in soup.find_all(["a", "iframe", "embed", "object"]):
        href = (el.get("href") or el.get("src") or el.get("data") or "").strip()
        if not href or href.startswith(("mailto:", "tel:", "javascript:")):
            continue
        full_doc = urljoin(final, href)
        if is_doc_url(href) or (allowed_host(full_doc, final) and HTML_DOC_PATH.search(urlparse(full_doc).path)):
            doc_u = full_doc.split("#")[0]
            topic = _dom_topic_for_link(el)
            if not docs.get(doc_u) and topic:
                docs[doc_u] = topic
            else:
                docs.setdefault(doc_u, topic)
    for m in DOC_URL_RE.finditer(raw):  # links that JavaScript / CMS JSON builds
        doc_u = urljoin(final, m.group(0))
        if not docs.get(doc_u):
            near_topic = _json_topic_near_match(raw, m.start(), m.end())
            docs[doc_u] = near_topic or docs.get(doc_u, "")
    jsonld = []
    for sc in soup.find_all("script", type="application/ld+json"):
        try:
            jsonld.append(json.loads(sc.string or sc.get_text()))
        except Exception:
            pass
    links = []
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if href.startswith(("mailto:", "tel:", "javascript:")) or (
                href.startswith("#") and not href.startswith(("#/", "#!/"))):
            continue
        full = urljoin(final, href)
        if "#/" not in full and "#!/" not in full:  # keep SPA hash routes (/#/about)
            full = full.split("#")[0]
        links.append((clean(a.get_text(" ")), full))
    # buttons / divs that open a URL through onclick or data-href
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
SKIP = re.compile(r"(?i)\b(log ?in|sign ?in|sign ?up|register|subscribe|submit|send|buy|cart|checkout|search|reject|decline|deny|close|
            cancel|share|print|/resources/|/watch/|/news|/insights|/articles munnaadi |supplier|vendor|procurement|tender)\b")
COOKIE = re.compile(r"(?i)\b(accept|agree|allow|got it|ok)\b")
STEALTH = (
    "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
    "Object.defineProperty(navigator, 'languages', {get: () => ['en-US', 'en']});"
    "window.chrome = window.chrome || {runtime: {}};"
)
DOC_RE = re.compile(
    r'(?:https?:)?//[^\s"<>()\\]+?\.(?:pdf|docx?|pptx?|xlsx?)(?=[\s"<>?#)\\]|$)'
    r'|(?<=")/[\w./%~+@-]+?\.(?:pdf|docx?|pptx?|xlsx?)(?=[?#"\s])', re.I)

KEY_TITLE = [(re.compile(r"(?i)vision"), "Our Vision"), (re.compile(r"(?i)mission|purpose"), "Our Mission"),
             (re.compile(r"(?i)^values?$|core.?values?|company.?values?|our.?values?|principles"), "Our Values")]
TITLE_VAL = re.compile(r"(?i)^(?:our\s+)?(?:vision|mission|purpose|(?:core\s+)?values?|principles)$")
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
    One-time setup: py -m pip install playwright ; py -m playwright install chromium"""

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
        self.reader_site = False   # site is only reachable through the r.jina.ai reader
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
            if not page["docs"].get(k) and v:
                page["docs"][k] = v
            else:
                page["docs"].setdefault(k, v)
        page["extras"].append(vp)


def looks_js_rendered(page, raw_html):
    """True when the plain HTML looks like an empty JavaScript shell."""
    if page["chars"] < 300 or len(page["links"]) < 3:
        return True
    return bool(JS_SHELL.search(raw_html)) and page["chars"] < 1500


def browser_page(url, cat, state, expand=None):
    if expand is None:
        expand = state.deep and cat in ("home", "about", "team", "awards", "contact", "downloads")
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


def reader_page(url, cat):
    """Free last-resort fetch through r.jina.ai (their server downloads the page for us)."""
    try:
        r = SESSION.get("https://r.jina.ai/" + url, timeout=45,
                        headers={"X-Return-Format": "html", "Accept": "text/html"})
        if r.status_code != 200 or len(r.text) < 500:
            return None
        page = build_page(r.content, url, cat)
        if page["chars"] < 200 or (page["chars"] < 1500 and BOT_PAGE.search(r.text[:6000])):
            return None
        page["rendered"] = True
        page["kind"] = "reader"
        return page
    except Exception:
        return None


def load_page(url, cat, state, timeout=12):
    if state.left() <= 0 and cat != "home":
        return None, "time budget over"
    if state.reader_site:
        rp = reader_page(url, cat)
        if rp:
            return rp, None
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
        if code in BLOCK_CODES or (code is None and cat == "home"):
            rp = reader_page(url, cat)
            if rp:
                if cat == "home":
                    state.reader_site = True
                return rp, None
        return None, f"{e} | browser: {berr}"
    page = build_page(r.content, r.url, cat)
    if page["chars"] < 1500 and BOT_PAGE.search(r.text[:8000]):  # challenge page that came with status 200
        bp, berr = browser_page(r.url, cat, state)
        if bp:
            if cat == "home":
                state.js_site = True
            return bp, None
        rp = reader_page(r.url, cat)
        if rp:
            if cat == "home":
                state.reader_site = True
            return rp, None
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
        if rendered and (need_js or rendered["chars"] > page["chars"] or len(rendered["links"]) > len(page["links"])
                         or rendered.get("extras")):
            if cat == "home" and need_js:
                state.js_site = True
            for k, v in page["docs"].items():  # keep what the plain HTML had as well
                if not rendered["docs"].get(k) and v:
                    rendered["docs"][k] = v
                else:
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
    except Exception:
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
        except Exception:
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
        path_only = pu.path.lower().rstrip("/")
        last_seg = path_only.rsplit("/", 1)[-1] if path_only else ""
        path = path_only + " " + pu.fragment.lower()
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
        # If the final path segment is explicitly legal/privacy/terms, force category 'legal' (e.g. /about/legal)
        if re.fullmatch(r"legal|imprint|impressum|privacy|terms", last_seg):
            d = scored.setdefault("legal", {})
            d[url] = max(d.get(url, 0), 3)
            continue
        hay = path + " " + text.lower()
        best, best_score = None, 0
        for cat, rxs in CAT_RX.items():
            # Give extra weight (+2) when the final URL segment matches the category keyword (e.g. /company/leadership -> team)
            sc = sum((3 if rx.search(last_seg) else 1) for _, rx in rxs if rx.search(hay))
            if sc > best_score:
                best, best_score = cat, sc
        if best:
            d = scored.setdefault(best, {})
            d[url] = max(d.get(url, 0), best_score)
    first, rest = [], []
    for cat, d in scored.items():
        limit = 6 if cat in ("contact", "awards", "downloads") else per_cat
        ranked = sorted(d.items(), key=lambda x: (-x[1], urlparse(x[0]).path.count("/"), len(x[0])))[:limit]
        first.append((cat, ranked[0][0]))
        rest += [(cat, u) for u, _ in ranked[1:]]
    order = {"team": 0, "about": 1, "contact": 2, "awards": 3, "legal": 4, "downloads": 5}
    first.sort(key=lambda x: order.get(x[0], 9))  # important pages first
    return first + rest  # one page per category first, then the rest


def add_page(pages, p):
    pages.append(p)
    pages.extend(p.get("extras", []))  # virtual pages (expanded content / popups)


MAX_PAGES = 25  # real pages (virtual snapshots are not counted)

IMG_URL = re.compile(r"\.(?:jpe?g|png|gif|svg|webp|ico|css|js|zip|mp4|mp3|pdf|docx?|pptx?|xlsx?)(?:[?#]|$)", re.I)


def timed_load(url, cat, state, **kw):
    if IMG_URL.search(url):
        return None, "not a web page"
    t0 = _time.time()
    page, err = load_page(url, cat, state, **kw)
    if page and re.search(r"/(?:blocked|captcha|challenge|access-denied)\b", page["url"], re.I):
        state.render_errors.add("Bot protection: site redirected to a blocked page")
        page, err = None, "blocked page"
    if page and cat != "home":
        if urlparse(url).path.rstrip("/") and not urlparse(page["url"]).path.rstrip("/"):
            page, err = None, "redirected to home page"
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
    dom = reg_domain(url)
    first = [f"https://www.{dom}"] if host(url) != dom else []
    return first + [
        f"https://about.{dom}",
        f"https://corporate.{dom}",
        f"https://company.{dom}",
        f"https://investors.{dom}",
        f"https://ir.{dom}",
        f"https://group.{dom}",
    ]


def crawl(url, state):
    home, err = timed_load(url, "home", state)
    if not home:
        home = wayback_page(url, "home") or wayback_page(url.replace("://www.", "://"), "home")
        if home:
            state.render_errors.add("Live site blocked: using an archived copy (may be outdated)")
    if not home:
        raise HTTPException(status_code=502, detail=f"Could not open the website: {err}")
    pages, seen = [], {nkey(home["url"]), nkey(url)}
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
        if p and nkey(p["url"]) not in seen - {nkey(link)}:
            seen.add(nkey(p["url"]))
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
        if p2 and nkey(p2["url"]) not in seen - {nkey(link)}:
            seen.add(nkey(p2["url"]))
            add_page(pages, p2)
    have = {p["cat"] for p in pages if p["chars"] > 300 and host(p["url"]) == host(home["url"])}
    for cat, paths in COMMON_PATHS.items():
        if cat in have:
            continue
        for path in paths[:2]:
            if state.left() <= 0 or real_count() >= MAX_PAGES:
                break
            cand_url = base + path
            if nkey(cand_url) in seen:
                continue
            p, _ = timed_load(cand_url, cat, state, timeout=8)
            if p and urlparse(p["url"]).path not in ("", "/") and nkey(p["url"]) not in seen:
                seen.add(nkey(cand_url))
                seen.add(nkey(p["url"]))
                add_page(pages, p)
                break
    policy_links = [u for _, u in home["links"]
                    if host(u) == host(home["url"]) and not is_doc_url(u)
                    and re.search(r"terms|privacy|imprint|legal", urlparse(u).path.lower())]
    policy_links += [base + p for p in ("/terms", "/terms-of-use", "/privacy")]
    for link in list(dict.fromkeys(policy_links))[:4]:
        if state.left() <= 150 or real_count() >= MAX_PAGES:
            break
        if nkey(link) in seen:
            continue
        seen.add(nkey(link))
        p, _ = timed_load(link, "legal", state, timeout=8)
        if p and p["chars"] > 500 and nkey(p["url"]) not in seen - {nkey(link)}:
            seen.add(nkey(p["url"]))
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


BAD_ABOUT = re.compile(
    r"(?i)investor relations|investors? home|welcome to|cookie|log ?in|sign ?in|governance|quarterly|"
    r"half-yearly|shareholders?|annual report|contact us for|get in touch with|page not found|404|"
    r"terms of (?:your )?agreement|privacy notice|legal resources|acceptable use policy")
BOILERPLATE_META = re.compile(
    r"(?i)^(?:learn more about|find out more about|read about|contact us|get in touch|official website of|review .* terms)\b")
ABOUT_BAD_PATH = re.compile(r"investor|governance|shareholder|financial|report|disclosure|esg|media|press|csr|legal|privacy|terms|aup|values|hotline|search|ethic|policy|compliance|supplier|vendor|contact|sitemap|career|news", re.I)
ABOUT_GOOD_PATH = re.compile(r"about|who-we-are|our-story|company|profile|overview|history|purpose", re.I)


def dedupe_sentences(text):
    """Removes duplicate sentences inside a paragraph while preserving order."""
    if not text:
        return None
    sents = re.split(r"(?<=[.!?])\s+", clean(text))
    out, seen = [], set()
    for s in sents:
        k = _norm(s)
        if not k or k in seen:
            continue
        seen.add(k)
        out.append(s)
    return " ".join(out).strip() or None


def get_about(pages):
    def ok(t, strict_meta=False):
        if not t or len(t) < 40 or "→" in t or BAD_ABOUT.search(t):
            return False
        if strict_meta and (t.endswith(("...", "…")) or BOILERPLATE_META.search(t)):
            return False
        return True

    def path_of(p):
        return urlparse(p["url"]).path.lower()

    cand = [p for p in pages if not re.match(r"(?:investors?|ir)\.", host(p["url"]))
            and not ABOUT_BAD_PATH.search(path_of(p)) and p["cat"] != "legal"]
    good = [p for p in cand if p["cat"] == "about" or ABOUT_GOOD_PATH.search(path_of(p))]
    good.sort(key=lambda p: 0 if ABOUT_GOOD_PATH.search(path_of(p)) else 1)
    for p in good:
        if re.search(r"/[a-z]{2}-[a-z]{2}/", p["url"]):   # localized page: prefer a global one
            continue
        d = meta_desc(p["soup"])
        if ok(d, strict_meta=True):
            return dedupe_sentences(d)
    for p in cand:
        for node in walk(p["jsonld"]):
            if re.search(r"Organization|Corporation|Company", str(node.get("@type", ""))) and ok(node.get("description")):
                return dedupe_sentences(clean(node["description"]))
    for p in good:
        for el in p["soup"].find_all("p"):
            t = clean(el.get_text(" "))
            if 80 <= len(t) <= 600 and not el.find_parent(["nav", "header", "footer"]) \
                    and not re.search(r"cookie|privacy policy|accept all|javascript", t, re.I) and ok(t):
                return dedupe_sentences(t)
    for p in cand:
        d = meta_desc(p["soup"])
        if ok(d):
            return dedupe_sentences(d)
    return None


# ---------------------------------------------------------------------
#  Vision / Mission / Values
# ---------------------------------------------------------------------
VM_TITLE = re.compile(
    r"^(?:(?:our|the|company|core|corporate)\s+)*(?:vision|mission|purpose|values?|principles|philosophy|beliefs?)"
    r"(?:\s*(?:&|and|,|/)\s*(?:(?:our|the|core)\s+)*(?:vision|mission|purpose|values?|principles|philosophy))*\s*:?$", re.I)
VM_WORD = re.compile(r"(?i)\b(vision|mission|purpose|values?|principles|philosophy|beliefs?)\b")
VM_ORDER = ("vision", "mission", "values")
VM_BLOCKS = ["p", "div", "li", "ul", "dd"] + H_TAGS


def _vm_key(t):
    ws = set()
    for w in VM_WORD.findall(t):
        wl = w.lower()
        if wl.startswith(("value", "principle", "philosoph", "belief")):
            ws.add("values")
        elif wl == "purpose":
            ws.add("mission")
        else:
            ws.add(wl)
    return "_and_".join(w for w in VM_ORDER if w in ws)


def _vm_after(el):
    """Text that comes after the title (paragraphs, or a short list like Safety; Integrity ...)."""
    title = clean(el.get_text(" "))
    title_norm = _norm(title)
    lvl = int(el.name[1]) if el.name in H_TAGS else None
    parts, seen_parts, items, seen_items = [], set(), [], set()
    for n in el.find_all_next(["p", "li", "dd", "div", "span"] + H_TAGS, limit=40):
        if n.find(VM_BLOCKS):
            continue  # only leaf elements
        t = clean(n.get_text(" "))
        tn = _norm(t)
        if not t or tn == title_norm:
            continue
        if n.name in H_TAGS and (lvl is None or int(n.name[1]) <= lvl):
            break  # next section
        if len(t) <= 40 and VM_TITLE.match(t):
            break  # next vision / mission / values title
        if len(t) >= 35:
            if tn not in seen_parts and not any(tn in sp or sp in tn for sp in seen_parts):
                seen_parts.add(tn)
                parts.append(t)
                if len(parts) == 2:
                    break
        elif n.name in ("li", "dd") and 3 <= len(t) < 60:
            if tn not in seen_items:
                seen_items.add(tn)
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
        body = clean(box.get_text(" ")).replace(title, "", 1).strip(" :-–|")
        if len(VM_WORD.findall(body)) > 1 or len(body) > 700:
            break
        if len(body) >= 35:
            return dedupe_sentences(body[:600])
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


VM_BAD = re.compile(
    r"(?i)^(?:check|read|learn|click|explore|view|visit|discover)\b|\bblogs?\b|montage|film clips|\bvideo\b")


VM_PATH_TOP = re.compile(r"vision|mission|purpose|values|who-we-are|about|company|our-story|profile|charter", re.I)
VM_PATH_LOW = re.compile(r"investor|governance|shareholder|report|media|press|news|career|contact|legal|privacy|terms|aup", re.I)


def _vm_rank(p):
    """0 = dedicated about / vision page, 1 = about category, 2 = home / other pages, 3 = never trust."""
    path = urlparse(p["url"]).path.lower()
    if VM_PATH_LOW.search(path) or p["cat"] in ("contact", "legal"):
        return 3
    if VM_PATH_TOP.search(path):
        return 0
    return 1 if p["cat"] == "about" else 2


def _foreign_name(text, brand):
    """True when the text names something that is neither the company, nor a place:
    e.g. a subsidiary / product brand card on the home page ("... with Jio")."""
    words = re.findall(r"\b[A-Z][A-Za-z]{2,}\b", text)
    for w in words[1:] if text[:1].isupper() else words:
        k = _k(w)
        if not k or (brand and (brand in k or k in brand)):
            continue
        if k in COUNTRY_MAP or k in REGION_COUNTRY or CITY_RE.search(k):
            continue
        if k in {"our", "the", "and", "for", "with", "world", "global", "india"}:
            continue
        return True
    return False


def _vm_valid(text):
    return bool(text) and len(text.split()) >= 5 and len(text) >= 28


def dedupe_vision_mission(out):
    """Removes duplicate or redundant combined Vision & Mission keys."""
    if not out or not isinstance(out, dict):
        return None
    for comb in list(out.keys()):
        if "_and_" in comb:
            subkeys = comb.split("_and_")
            cn = _norm(out[comb])
            if any(k in out and (_norm(out[k]) in cn or cn in _norm(out[k])) for k in subkeys):
                out.pop(comb, None)
    deduped, seen_vals = {}, set()
    for k, v in out.items():
        v_clean = dedupe_sentences(clean(str(v)))
        vn = _norm(v_clean)
        if not v_clean or not vn or vn in seen_vals:
            continue
        seen_vals.add(vn)
        deduped[k] = v_clean
    return deduped or None


INLINE_MISSION_RE = re.compile(
    r"(?:^|[.!?]\s+)(?:(?:our|the\s+company'?s)\s+(?:mission|purpose|goal)\s*(?:is|:|-|–)\s*|"
    r"(?:we\s+exist|is\s+dedicated|working)\s+to\s+)(.{25,280}?[.!])", re.I)
INLINE_VISION_RE = re.compile(
    r"(?:^|[.!?]\s+)(?:(?:our|the\s+company'?s)\s+(?:vision|ambition)\s*(?:is|:|-|–)\s*|"
    r"we\s+envision\s+)(.{25,280}?[.!])", re.I)


def get_vision_mission(pages):
    brand = _k(brand_of(pages[0]["url"]).split("-")[0]) if pages else ""
    ranked = sorted((p for p in pages if _vm_rank(p) < 3), key=_vm_rank)
    out = {}

    def accept(key, txt, rank):
        txt = dedupe_sentences(txt)
        if not txt or menu_like(txt) or VM_BAD.search(txt) or not _vm_valid(txt):
            return
        if rank >= 2 and _foreign_name(txt, brand):   # home-page cards of other brands are not the company's
            return
        out[key] = txt

    for p in ranked:
        rank = _vm_rank(p)
        for el in p["soup"].find_all(H_TAGS + ["strong", "b", "p", "span", "div", "li", "button", "summary", "dt"]):
            if el.find(VM_BLOCKS) or el.find_parent(["nav", "header", "footer"]) or in_nav(el):
                continue
            t = clean(el.get_text(" "))
            if not t or len(t) > 45 or not VM_TITLE.match(t):
                continue
            key = _vm_key(t)
            if not key or key in out:
                continue
            accept(key, _vm_inside(el, t) or _vm_after(el), rank)
    for p in ranked:  # inline sentences that state mission / purpose / vision
        rank = _vm_rank(p)
        text = clean(p["soup"].get_text(" "))
        if not any("vision" in k for k in out):
            m = INLINE_VISION_RE.search(text)
            if m:
                accept("vision", m.group(0).lstrip(".!? ").strip(), rank)
        if not any("mission" in k for k in out):
            m = INLINE_MISSION_RE.search(text)
            if m:
                accept("mission", m.group(0).lstrip(".!? ").strip(), rank)
    return dedupe_vision_mission(out)


# ---------------------------------------------------------------------
#  Awards / certificates
# ---------------------------------------------------------------------
AWARD_JUNK = re.compile(
    r"(?i)get in touch|schedule a|consultation|contact us|learn more|read more|keen to|interested to|"
    r"view all|see all|subscribe|cookie|privacy|listed below|snapshot of|find out how|fraud|scam|"
    r"we have received several|in addition to those|proud of individual|all rights reserved|copyright")
CAREER_URL = re.compile(r"career|job|vacanc|hiring|apply|recruit", re.I)
IMG_AWARD = re.compile(r"(?i)award|accolade|trophy|winner|medal|recogni|achievement|excellence|champion")
IMG_CERT = re.compile(r"(?i)certificat|iso[-_ ]?\d|accredit|soc[-_ ]?[123]|gdpr|hipaa|asme|cmmi")
IMG_NOISE = re.compile(
    r"(?i)logo|icon|banner|carousel|placeholder|sprite|avatar|favicon|arrow|background|\bbg\b|vision-image")
IMG_WIDGET = re.compile(
    r"(?i)chat|whats|msg|message|messenger|widget|floating|sticky|call[-_ ]?(us|now)|telegram|social|share|cookie|captcha")
YEAR_RE = re.compile(r"\b(?:19|20)\d{2}\b")
PHOTO_ALT = re.compile(
    r"(?i)\b(?:person|people|man|men|woman|women|smil\w+|wearing|standing|sitting|holding|portrait|helmet)\b")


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


def _year(text):
    ys = [y for y in YEAR_RE.findall(text or "") if 1950 <= int(y) <= 2030]  # ignore "Vision 2040"
    return int(ys[-1]) if ys else None


def _norm_no_year(s):
    """Normalized text without 4-digit years, for comparing whether two titles differ only by year."""
    return " ".join(re.sub(r"\W+", " ", YEAR_RE.sub(" ", (s or "").lower())).split())


def award_entry(title, event=None, year=None, verified=None):
    """title always. 'event' and 'year' only when they really exist."""
    d = {"title": clean(title)}
    if event and clean(str(event)) and _norm(str(event)) != _norm(title):
        d["event"] = clean(str(event))
    if year:
        try:
            d["year"] = int(year)
        except (ValueError, TypeError):
            pass
    if verified is not None:
        d["verified"] = bool(verified)
    return d


def merge_awards(items):
    """Text pieces + image captions of the same award become ONE entry {title, event, year}, without duplicates."""
    items = [x for x in (items or []) if isinstance(x, dict) and x.get("title") and not BAD_AWARD_RE.search(x["title"])]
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
        title, event = combined, f.get("event")
        for part in sorted(used_titles.get(id(f), []), key=len):
            words = _norm(part).split()
            if not words:
                continue
            m = re.match(r"^\W*" + r"\W+".join(map(re.escape, words)), combined, re.I)
            if m and m.end() < len(combined):
                title = combined[:m.end()].strip()
                event = combined[m.end():].strip(" ,;:-–|") or None
                if title.count("(") > title.count(")") and event and event.startswith(")"):
                    title += ")"
                    event = event[1:].strip(" ,;:-–|") or None
                break
        out.append(award_entry(title, event, f.get("year") or _year(event) or _year(combined)))
    for t in keep_texts:
        out.append(award_entry(t["title"], t.get("event"), t.get("year") or _year(t["title"]), t.get("verified")))

    # Deduplicate while preserving distinct years (e.g. "Best Employer 2023" vs "Best Employer 2024")
    res = []
    for x in out:
        nx = _norm(x["title"])
        if not nx:
            continue
        yx = x.get("year")
        dup = False
        for existing in res:
            ne = _norm(existing["title"])
            ye = existing.get("year")
            if nx == ne and yx == ye:
                if x.get("event") and not existing.get("event"):
                    existing["event"] = x["event"]
                dup = True
                break
            # Substring or near-identical match with compatible year (same year, or one has no year)
            if yx == ye or yx is None or ye is None:
                sim = difflib.SequenceMatcher(None, nx, ne).ratio()
                if nx in ne or ne in nx or sim >= 0.90:
                    if not existing.get("year") and yx:
                        existing["year"] = yx
                    if not existing.get("event") and x.get("event"):
                        existing["event"] = x["event"]
                    if len(nx) > len(ne) and len(x["title"]) <= 160:
                        existing["title"] = x["title"]
                    dup = True
                    break
        if not dup:
            res.append(x)
    return res


def dedupe_certs(cert_list):
    """Deduplicates certificates (from PDFs and page sentences), merging URL and year into one clean item."""
    if not cert_list:
        return None
    out = []
    for c in cert_list:
        if not isinstance(c, dict) or not c.get("title"):
            continue
        raw_t = clean(c["title"])
        if is_hash_title(raw_t):
            continue
        item = add_year({"title": raw_t})
        if c.get("year"):
            item["year"] = c["year"]
        if c.get("url"):
            item["url"] = c["url"]
        nc = _norm(item["title"])
        if not nc:
            continue
        std_m = re.search(r"\b(iso(?:/iec)?\s*\d{4,5}|soc\s*[123]|cmmi\s*(?:level\s*\d)?|pci[\s-]*dss)\b", nc)
        std_key = re.sub(r"\s+", " ", std_m.group(1)) if std_m else None
        merged = False
        for ex in out:
            ne = _norm(ex["title"])
            codes_a = set(re.findall(r"iso(?:/iec)?\s*\d{4,5}|soc\s*[123]|cmmi|pci[\s-]*dss", nc))
            codes_b = set(re.findall(r"iso(?:/iec)?\s*\d{4,5}|soc\s*[123]|cmmi|pci[\s-]*dss", ne))
            if codes_a and codes_b and codes_a != codes_b:
                continue      # different standards: never merge
            ex_std_m = re.search(r"\b(iso(?:/iec)?\s*\d{4,5}|soc\s*[123]|cmmi\s*(?:level\s*\d)?|pci[\s-]*dss)\b", ne)
            ex_std = re.sub(r"\s+", " ", ex_std_m.group(1)) if ex_std_m else None
            same_std = bool(std_key and ex_std and std_key == ex_std and len(nc) < 60 and len(ne) < 60)
            if nc == ne or nc in ne or ne in nc or same_std or difflib.SequenceMatcher(None, nc, ne).ratio() >= 0.88:
                if item.get("url") and not ex.get("url"):
                    ex["url"] = item["url"]
                if item.get("year") and not ex.get("year"):
                    ex["year"] = item["year"]
                if len(item["title"]) > len(ex["title"]) and len(item["title"]) <= 120:
                    ex["title"] = item["title"]
                merged = True
                break
        if not merged:
            out.append(item)
    return out[:30] or None

STRONG_CERT_RE = re.compile(
    r"\bISO(?:/IEC)?\s*\d{4,5}|\bSOC\s*[123]\b|\bHIPAA\b|\bGDPR\b|\bPCI[- ]?DSS\b|\bFedRAMP\b|\bCMMI\b", re.I)

def get_awards_certs(pages):
    awards, certs = [], []

    def add(bucket, t, **extra):
        t = clean(t).lstrip("|•·-–— ").strip()
        if len(t) < 6 or t.endswith(("…", "...")) or AWARD_JUNK.search(t) or AWARD_HEAD.match(t) or BAD_AWARD_RE.search(t) \
                or EMAIL_RE.search(t) or "www." in t.lower():
            return
        if re.search(r"(?i)\.(?:png|jpe?g|svg|webp|gif)$|placeholder", t):
            return
        nt = _norm(t)
        if not nt or any(_norm(x["title"]) == nt for x in bucket):
            return
        bucket.append({"title": t, **extra})

    for p in pages:
        parsed_url = urlparse(p["url"])
        path_lower = parsed_url.path.lower()

        if p["cat"] in ("contact", "legal", "team") or CAREER_URL.search(path_lower) \
                or re.search(r"magazine|blog|stories|board|director|leadership|governance|aup|terms|privacy"
                             r"|/resources/|/watch/|/news|/insights|/articles", path_lower):
            continue

        soup = p["soup"]
        cert_page = bool(re.search(r"certif|accredit|\biso\b|licen|quality|trust|security|compliance|charter", path_lower))
        award_page = bool(re.search(r"award|recogni|achievement|accolade|honou?r|trophy", path_lower)) \
            or (p["cat"] == "awards" and not cert_page)
        for el in leaf_blocks(soup, ["li", "p", "h3", "h4", "h5", "td"]):
            for sent in re.split(r"(?<=[.!?])\s+", clean(el.get_text(" "))):
                if not 8 < len(sent) < 250:
                    continue
                yr = _year(sent)
                recent = bool(yr and yr >= 1990)
                if CERT_RE.search(sent) and (cert_page or award_page or recent
                                             or (p["cat"] in ("about", "home") and STRONG_CERT_RE.search(sent))):
                    add(certs, sent)
                elif AWARD_RE.search(sent) and (award_page or recent):
                    add(awards, sent)
                elif award_page and recent and len(sent) >= 15:
                    add(awards, sent)          # "Best Employer 2024" style lines     # "Best Employer 2024" style lines
                elif cert_page and len(sent) >= 12 and not award_page and CERT_RE.search(sent):
                    add(certs, sent)

        if award_page or p["cat"] in ("home", "about"):
            for img in soup.find_all("img"):
                if img.find_parent(["nav", "header", "footer"]):
                    continue
                src = img_src(img, p["url"])
                if not src:
                    continue
                alt = clean(img.get("alt") or img.get("title") or "")
                fname = unquote(src.split("?")[0].rsplit("/", 1)[-1])
                hay = alt + " " + fname
                if IMG_NOISE.search(fname) or IMG_WIDGET.search(hay):
                    continue
                if not (award_page or IMG_AWARD.search(hay) or IMG_CERT.search(hay)):
                    continue
                cap = img_caption(img)
                title = cap or (alt if readable_alt(alt) and not PHOTO_ALT.search(alt) else "")
                if not title:
                    continue
                if CERT_RE.search(title) or IMG_CERT.search(hay):
                    add(certs, title, image_url=src)
                else:
                    add(awards, title, image_url=src)

    merged_awards = merge_awards(awards)[:40]
    deduped_certs = dedupe_certs([{"title": c["title"]} for c in certs]) or []
    cert_norms = {_norm(c["title"]) for c in deduped_certs}
    merged_awards = [a for a in merged_awards if _norm(a["title"]) not in cert_norms]
    return merged_awards, deduped_certs


# ---------------------------------------------------------------------
#  Documents
# ---------------------------------------------------------------------
LEGAL_DOC = re.compile(
    r"privacy|terms|cookie|acceptable[-_ ]?use|conditions|imprint|disclaimer|gdpr|datenschutz|slavery|"
    r"agm[-_ ]?notice|annual[-_ ]?general[-_ ]?meeting|egm[-_ ]?notice|\bmgt[-_ ]?\d|\baoc[-_ ]?\d|"
    r"proxy[-_ ]?form|ballot[-_ ]?form|scrutinizer|vigil[-_ ]?mechanism|whistle[-_ ]?blower|posh[-_ ]?policy|"
    r"csr[-_ ]?policy|social[-_ ]?responsibility[-_ ]?policy|remuneration[-_ ]?policy|related[-_ ]?party|"
    r"archival[-_ ]?policy|dividend[-_ ]?distribution|familiarization|code[-_ ]?of[-_ ]?conduct|"
    r"archival[-_ ]?policy|dividend[-_ ]?distribution|familiarization|code[-_ ]?of[-_ ]?conduct|"
    r"sourcing|tender|vendor|template|support[-_ ]sheet|\bsacs\b", re.I)
TRACKING_PARAMS = {"utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "fbclid", "gclid", "mc_cid", "mc_eid"}


def clean_doc_url(u):
    """Strips tracking query parameters and fragments from document URLs."""
    try:
        pu = urlparse(u)
        q = [(k, v) for k, vals in parse_qs(pu.query, keep_blank_values=True).items()
             if k.lower() not in TRACKING_PARAMS for v in vals]
        return urlunparse((pu.scheme, pu.netloc, pu.path, pu.params, urlencode(q), ""))
    except Exception:
        return u.split("#")[0]


def strip_doc_code(t):
    """'S AI POL 006 R1 Sustainability Policy' -> 'Sustainability Policy' (document code removed)."""
    words = t.split()
    i = 0
    while i < len(words) and re.fullmatch(r"[A-Z]{1,4}|\d{1,4}|[A-Z]{1,4}\d{1,4}", words[i]):
        i += 1
    if i >= 3 and len(words) - i >= 2:
        t = " ".join(words[i:])
    return re.sub(r"\s+(?:R|V|Rev)\s?\d+(?:\.\d+)?$", "", t).strip()


PDF_META_BAD = re.compile(r"(?i)^(?:microsoft\s+word|untitled|document\d*|slide\s+\d+|powerpoint\s+presentation|adobe\s+indesign)")


@lru_cache(maxsize=128)
def fetch_pdf_start_topic(u):
    """When a PDF URL has a hash filename (like 96721850b17...pdf), fetches the PDF's first-page start topic or metadata title."""
    if not u.lower().split("?")[0].endswith(".pdf"):
        return ""
    try:
        r = SESSION.get(u, timeout=6, headers={"Range": "bytes=0-262143"})
        if r.status_code not in (200, 206) or not r.content.startswith(b"%PDF"):
            return ""
        raw_bytes = r.content
        # 1. Try pypdf on the downloaded PDF bytes to get the first page's start topic or /Title metadata
        if _pypdf is not None:
            try:
                reader = _pypdf.PdfReader(io.BytesIO(raw_bytes))
                meta_title = clean_topic_title(getattr(reader.metadata, "title", None) or "")
                if meta_title and not PDF_META_BAD.search(meta_title) and len(meta_title) >= 5:
                    return strip_doc_code(meta_title)
                if reader.pages:
                    first_txt = reader.pages[0].extract_text() or ""
                    for line in first_txt.splitlines():
                        line_c = clean_topic_title(line)
                        if 5 <= len(line_c) <= 110 and not re.fullmatch(r"[\d\W]+", line_c) \
                                and not PDF_META_BAD.search(line_c):
                            return strip_doc_code(line_c)
            except Exception:
                pass
        # 2. Fallback: regex scan raw PDF header for XMP <dc:title> or /Title (...)
        txt_latin = raw_bytes[:131072].decode("latin-1", "ignore")
        xmp_m = re.search(r"<dc:title>.*?<rdf:li[^>]*>([^<]{5,120})</rdf:li>", txt_latin, re.S | re.I)
        if xmp_m:
            cand = clean_topic_title(xmp_m.group(1))
            if cand and not PDF_META_BAD.search(cand):
                return strip_doc_code(cand)
        info_m = re.search(r"/Title\s*\(([^()\\]{5,120})\)", txt_latin)
        if info_m:
            cand = clean_topic_title(info_m.group(1))
            if cand and not PDF_META_BAD.search(cand):
                return strip_doc_code(cand)
    except Exception:
        pass
    return ""


VAGUE_HEADING_RE = re.compile(
    r"(?i)^(?:our\s+approach\b|learn\s+more\b|discover\b|explore\b|about\s+us$|overview$|sustainability$|governance$|compliance$)")
SPECIFIC_FILE_RE = re.compile(
    r"(?i)\b(?:report|charter|certificate|whitepaper|system\s+card|brochure|catalog|factsheet|datasheet|constitution)\b")


def _clean_filename_title(u):
    name = unquote(u.split("?")[0].rsplit("/", 1)[-1])
    name = re.sub(r"\.(?:pdf|docx?|pptx?|xlsx?)$", "", name, flags=re.I)
    name = re.sub(r"_uid_[0-9a-f]+$", "", name, flags=re.I)
    name = re.sub(r"(?i)(?:[-_]+(?:full|en|eng|web|final|v\d+|rev\d+))+$", "", name)
    name = clean(re.sub(r"[-_]+", " ", name))
    name = clean_topic_title(strip_doc_code(name))
    if name and not is_hash_title(name):
        if name.islower():
            name = name.title()
        return name[:1].upper() + name[1:]
    return ""


def doc_title(title, u, allow_remote_probe=True):
    """Returns the clean start topic / title of a document, or '' if only a gibberish hash exists."""
    t = clean_topic_title(title)
    fname_title = _clean_filename_title(u)
    if t:
        t = strip_doc_code(t)
        # If DOM title is a vague section header ("Our approach to sustainability") but filename is a specific report title
        if fname_title and len(fname_title.split()) >= 3 and SPECIFIC_FILE_RE.search(fname_title) \
                and (VAGUE_HEADING_RE.search(t) or not SPECIFIC_FILE_RE.search(t)):
            return fname_title
        return t
    if fname_title:
        return fname_title
    if allow_remote_probe and is_doc_url(u):
        probed = fetch_pdf_start_topic(u)
        if probed and not is_hash_title(probed):
            return probed
    return ""


def add_year(d, extra=""):
    """Adds d['year'] only when a year is really found. No year = no 'year' field."""
    txt = re.sub(r"\d{4,5}\s*[:/]\s*(?:19|20)\d{2}", "", f"{d.get('title', '')} {extra}")  # ISO 14001:2015 is a standard
    y = _year(txt)
    if y:
        d["year"] = y
    return d


def dedupe_docs(docs):
    """Deduplicates a list of document dicts by URL (when present), filename, and normalized (title, year), dropping hash titles."""
    if not docs:
        return None
    out, seen_urls, seen_titles = [], set(), set()
    for d in docs:
        if not isinstance(d, dict) or not d.get("title"):
            continue
        cleaned_t = clean_topic_title(d["title"]) or clean(d["title"])
        if not cleaned_t or is_hash_title(cleaned_t):
            continue
        tkey = (_norm(cleaned_t), d.get("year"))
        if not tkey[0] or tkey in seen_titles:
            continue
        raw_u = d.get("url")
        if raw_u and str(raw_u).startswith("http"):
            cu = clean_doc_url(str(raw_u))
            ukey = nkey(cu) + "?" + urlparse(cu).query.lower()
            if ukey in seen_urls:
                continue
            seen_urls.add(ukey)
            item = {"title": cleaned_t, "url": cu}
        else:
            item = {"title": cleaned_t}
        seen_titles.add(tkey)
        if d.get("year"):
            item["year"] = d["year"]
        out.append(item)
    return out or None


def get_documents(pages):
    cert, ach, coll, seen_urls, seen_fnames, seen_titles = [], [], [], set(), set(), set()
    base = pages[0]["url"] if pages else ""
    base_brand = brand_of(base) if base else ""
    probes_done = 0
    # Merge all docs across pages, preferring entries that already have a non-empty topic title
    merged_raw_docs = {}
    for p in pages:
        for raw_u, title in p["docs"].items():
            u = clean_doc_url(raw_u)
            if not merged_raw_docs.get(u) and title:
                merged_raw_docs[u] = title
            else:
                merged_raw_docs.setdefault(u, title)

    for u, title in merged_raw_docs.items():
        ukey = nkey(u) + "?" + urlparse(u).query.lower()
        if ukey in seen_urls:
            continue
        if base and reg_domain(u) != reg_domain(base) and base_brand not in host(u):
            continue
        fname = unquote(u.split("?")[0].rsplit("/", 1)[-1])
        if fname.lower() in seen_fnames:
            continue
        need_probe = not clean_topic_title(title) and is_hash_title(re.sub(r"\.[^.]+$", "", fname))
        resolved_title = doc_title(title, u, allow_remote_probe=(need_probe and probes_done < 8))
        if need_probe and probes_done < 8:
            probes_done += 1
        if not resolved_title or is_hash_title(resolved_title):
            continue  # never output nameless hex-hash PDFs
        d = add_year({"title": resolved_title}, fname if not is_hash_title(fname) else "")
        tkey = (_norm(d["title"]), d.get("year"))
        if not tkey[0] or tkey in seen_titles:
            continue
        seen_urls.add(ukey)
        seen_fnames.add(fname.lower())
        seen_titles.add(tkey)
        d["url"] = u
        blob = d["title"] + " " + u
        if not is_doc_url(u) and not (ACH_DOC.search(blob) or CERT_DOC.search(blob) or COLL_DOC.search(blob)):
            continue   # an ordinary HTML page is not a document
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


CLAUSE_PREFIX_RE = re.compile(r"^(?:[A-Z]\.\d+|\d+\.\d+(?:\.\d+)?|\([a-z0-9]+\))\b")
BAD_CITY_RE = re.compile(
    r"^(?:inc|llc|ltd|corp|corporation|company|co|plc|gmbh|ag|sa|bv|nv|pvt|private|limited|incorporated|services|group|holdings?)\.?$", re.I)


def looks_like_address(t):
    if not 20 <= len(t) <= 240:
        return False
    if CLAUSE_PREFIX_RE.match(t.strip()):
        return False
    # dashboard / product-mockup text is not an address
    if re.search(r"(?i)\b(?:expiry|due in|book renewal|awaiting approval|quote requested|reported by|"
                 r"emergency|view digital report|rating [a-g])\b|\bWO\s?\d{4,}|[●▲·]", t):
        return False
    # marketing / ranking / legal sentences are not addresses
    if re.search(r"(?i)\b(ranked|ranking|brand finance|awarded|certified|top \d+|"
                 r"no\.? ?1\s+(?:in|of|for)|leading|recogni[sz]ed|rated|survey|"
                 r"arbitrat\w*|disputes?|pursuant|jurisdiction|governed by|court of)\b", t):
        return False
    if re.search(r"[“”‘’]", t):  # curly quotes = marketing text (straight ' is fine: O'Connell Street)
        return False
    if len(SENTENCE_WORDS.findall(t)) >= 2:
        return False
    parts = [x.strip() for x in t.split(",") if x.strip()]
    strong, street = bool(POSTAL_RE.search(t)), bool(STREET_RE.search(t))
    pobox = bool(POBOX_RE.search(t)) and "," in t
    country = t.count(",") >= 2 and bool(re.search(r"\b\d+\b", t)) and street \
        and not re.search(r"©|copyright|all rights", t, re.I) and place_known(parts)
    return pobox or (strong and (street or place_known(parts))) \
        or (bool(NUM_ZIP.search(t)) and street and "," in t) or bool(country)


# Third-party share registrars / transfer agents / arbitration services are not the company's own address
AGENT_BLACKLIST = re.compile(
    r"(?i)\b(?:computershare|transfer agent|trust company|bny mellon|equiniti|link intime|kfintech|karvy|"
    r"judicial arbitration|mediation services|american arbitration association|jams)\b")


def valid_address(info, has_parts=False):
    """A real address needs a street number / street word / postal code / PO box."""
    addr_text = info["address"] or ""
    if AGENT_BLACKLIST.search(addr_text) or CLAUSE_PREFIX_RE.match(addr_text.strip()):
        return False
    if info.get("city") and BAD_CITY_RE.match(info["city"].strip()):
        return False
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


EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z]{2,15})+")
BAD_EMAIL_EXT = re.compile(r"\.(?:png|jpe?g|gif|svg|webp|ico|css|js|woff2?|ttf|eot|mp4|mp3|pdf)$", re.I)
BAD_EMAIL_DOM = {"example.com", "domain.com", "email.com", "yoursite.com", "yourdomain.com", "company.com",
                 "sentry.io", "wixpress.com", "sentry-next.wixpress.com"}
PHONE_RE = re.compile(
    r"(?:(?<![A-Za-z])(?P<label>toll[\s-]?free|telephone|phone|ph\.?|tel\.?|fax|mobile|mob\.?|cell|whatsapp|call(?:\s+us)?|[TFMP])\s*[:.\-–]\s*"
    r"|(?<![A-Za-z])(?P<label2>toll[\s-]?free|telephone|phone|ph\.?|tel\.?|fax|mobile|mob\.?|cell|whatsapp|[TFMP])\s+)?"
    r"(?P<num>\+?\(?\d[\d\s().\-–]{5,18}\d)", re.I)


def valid_email(e):
    """True only for genuine email addresses (not @2x.png retina images or placeholder domains)."""
    e = (e or "").strip().lower()
    if not e or "@" not in e or BAD_EMAIL_EXT.search(e):
        return False
    local, _, dom = e.partition("@")
    if not local or not dom or "." not in dom or dom in BAD_EMAIL_DOM:
        return False
    if local in ("example", "yourname", "name", "username", "user") and dom.startswith(("example.", "domain.", "test.")):
        return False
    return True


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
            out["type"] = "landline" if lab in ("tel", "telephone", "t", "phone", "p", "ph") else "landline_or_mobile"
        elif t == NT.TOLL_FREE:
            out["type"] = "toll_free"
        elif t == NT.VOIP:
            out["type"] = "voip"
        elif t == NT.PREMIUM_RATE:
            out["type"] = "premium_rate"
        else:
            out["type"] = "other"
    elif lab in ("tel", "telephone", "t", "phone", "p", "ph"):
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
        tail = d[-8:] if len(d) >= 8 else d
        if not tail or tail in tails:
            continue
        tails.add(tail)
        out.append(p)
    return out[:limit]


LABEL_ONLY = re.compile(
    r"^(?:t|f|m|p|ph|e|w|web|website|www|tel|telephone|phone|fax|mobile|mob|cell|call|e-?mail|toll[\s-]?free)\s*[:.\-–]?$", re.I)
UI_PART = re.compile(
    r"(?i)^(?:contact(?:\s+us)?|visit(?:\s+(?:us|website|site))?|get\s+directions?|directions?|"
    r"view\s+(?:on\s+)?map|show\s+on\s+map|open\s+in\s+maps?|view\s+more|read\s+more|learn\s+more|"
    r"know\s+more|click\s+here|more\s+info|email(?:\s+us)?|call(?:\s+us)?|website)\s*[:.\-–>»]*$")
PREV_LABEL = re.compile(
    r"(?<![A-Za-z])(toll[\s-]?free|telephone|phone|ph\.?|tel\.?|fax|mobile|mob\.?|cell|whatsapp|[TFMP])\s*[:.\-–]?\s*$", re.I)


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
    text = EMAIL_RE.sub(lambda m: "" if valid_email(m.group(0)) else m.group(0), text)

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
        if any(valid_email(e) for e in EMAIL_RE.findall(t)) \
                or sib.find("a", href=re.compile(r"^(?:tel|mailto):", re.I)) \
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
        tail = digits[-8:] if len(digits) >= 8 else digits
        if tail in seen:
            return
        seen.add(tail)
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
            em = unquote(h[7:]).split("?")[0].strip().lower()
            if valid_email(em):
                emails.append(em)
    for em in EMAIL_RE.findall(text):
        if valid_email(em):
            emails.append(em.strip().lower())
    return phones, list(dict.fromkeys(emails))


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
            if isinstance(x, str):
                em = x.replace("mailto:", "").strip().lower()
                if valid_email(em):
                    emails.append(em)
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
    """Title words of official country names ("Kingdom of", "Islamic Republic of" ...) learned from pycountry."""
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
              "australian capital territory,nsw,vic,qld,wa,tas,act")
_GERMANY = ("brandenburg,bayern,bavaria,hessen,hesse,niedersachsen,nordrhein-westfalen,rheinland-pfalz,"
            "sachsen,saxony,schleswig-holstein,thuringen,thuringia,baden-wurttemberg,saarland,mecklenburg-vorpommern")
US_ABBR = {x[:2] for x in _US.split(",")}
AU_ABBR = {"NSW", "VIC", "QLD", "WA", "SA", "TAS", "ACT", "NT"}
US_STATE_NAMES = {_k(x[3:]) for x in _US.split(",")}
REGION_COUNTRY = {_k(x[3:]): "US" for x in _US.split(",")}
for _iso, _names in (("IN", _INDIA), ("CA", _CANADA), ("AU", _AUSTRALIA), ("DE", _GERMANY)):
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
    "US": "new york,houston,chicago,san francisco,los angeles,dallas,boston,seattle,atlanta,austin,san jose,denver,miami,beaverton,palo alto,fremont,sparks,buffalo",
    "DE": "berlin,munich,hamburg,frankfurt,cologne,stuttgart,essen,grunheide,prum", "FR": "paris,lyon,marseille,lille",
    "NL": "amsterdam,rotterdam,the hague,utrecht,tilburg", "ES": "madrid,barcelona", "IT": "milan,rome", "CH": "zurich,geneva",
    "JP": "tokyo,osaka,yokohama", "CN": "beijing,shanghai,shenzhen,guangzhou", "HK": "hong kong",
    "AU": "sydney,melbourne,brisbane,perth,adelaide", "CA": "toronto,vancouver,montreal,calgary", "NG": "lagos,abuja",
    "KE": "nairobi", "ZA": "johannesburg,cape town,durban", "TR": "istanbul,ankara", "SG": "singapore",
    "MY": "kuala lumpur", "TH": "bangkok", "ID": "jakarta", "PH": "manila", "VN": "hanoi,ho chi minh city",
    "KR": "seoul", "MX": "mexico city", "TW": "taipei,taipei city",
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
        r"\b(?:postal|zip|pin)\s*code\b[\s:.#-]*(\d{3}\s?\d{3}|\d{3,8}|[A-Z]{1,2}\d[A-Z\d]?\s?\d[A-Z]{2})", re.I)),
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
    if re.fullmatch(r"(?:19|20)\d{2}", part.strip("()' ")):   # this is a year, not a postal code
        return part, None, None
    au = re.fullmatch(r"([A-Z]{2,3})\s+(\d{4})", part)
    if au and au.group(1) in AU_ABBR:
        return "", au.group(2), au.group(1)
    m = POSTAL_RE.search(part)
    if m:
        place = (part[:m.start()] + " " + part[m.end():]).strip(" -–")
        us = re.fullmatch(r"([A-Z]{2})\s+(\d{5}(?:-\d{4})?)", m.group(0))
        if us and us.group(1) in US_ABBR:
            return place, us.group(2), us.group(1)
        return place, m.group(0), None
    m = re.search(r"(?:^|[\s\-–])(\d{3,6}|\d{3}\s\d{2,3})$", part)  # also "411 013" or "Taipei City 114"
    if m and " " in m.group(1) and re.search(r"\d", part[:m.start(1)]):
        m = None
    if m:
        before = part[:m.start(1)].strip(" -–")
        if not before and len(m.group(1)) >= 4:
            return "", m.group(1), None
        if before and not re.search(r"\d", before) and not STREET_RE.search(before) and not NOT_POSTAL_CTX.search(before):
            return before, m.group(1), None
    m = re.match(r"^(\d{4,5})\s+([^\d]+)$", part)  # "80331 Munich" / "15537 Grunheide"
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


STREET_CITY_SPLIT_RE = re.compile(
    r"^(.+?\b(?:Boulevard|Blvd|Avenue|Ave|Street|St|Road|Rd|Drive|Dr|Lane|Ln|Way|Parkway|Pkwy|Highway|Hwy)\.?)\s+([A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)$")


def analyze_address(text):
    """Splits an address into street / city / country. Everything else (PO box, postal code, state,
    CR number, website ...) goes to `other`."""
    other = {}
    text = strip_junk(text, other)
    raw_parts = [x.strip(" .:;-–") for x in re.split(r"[,;|\n]", text)]
    parts, seen_p = [], set()
    for x in raw_parts:
        if not x or LABEL_ONLY.match(x) or UI_PART.match(x):
            continue
        px = _norm(x)
        if not px or px in seen_p:
            continue
        seen_p.add(px)
        parts.append(x)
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
            st_code = items[i]["state"]
            r = ("AU" if st_code in AU_ABBR else "US") if st_code else REGION_COUNTRY.get(_k(items[i]["text"]))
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
        # Check if street and city were written without a comma (e.g. "45500 Fremont Boulevard Fremont")
        sc_m = STREET_CITY_SPLIT_RE.match(ctext) if cand == 0 else None
        if sc_m:
            info["street"] = sc_m.group(1).strip()
            info["city"] = sc_m.group(2).strip()
        elif STREET_RE.search(ctext) or re.search(r"\d", ctext):  # street-like: city is unknown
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
    if iso in CITY_STATES and (not info["city"] or info["city"].upper() in ("N.T", "NT", "KOWLOON")):
        info["city"] = country_name(iso)  # Singapore, Hong Kong ...
    if extra:
        other["extra"] = extra
    info["country_code"] = iso
    info["other"] = other or None
    return info


def merge_entry(e, label, phones, emails, info=None):
    """Same address found again (other page / JSON-LD): keep one entry, add the extra details."""
    if label and e.get("_type") == "unlabeled":
        e["_type"] = TYPE_NAMES.get(label, label)
    if info:
        for f in ("street", "city", "country"):
            if not e.get(f) and info.get(f):
                e[f] = info[f]
        if info.get("other"):
            e["other"] = {**(info["other"] or {}), **(e.get("other") or {})}
        if len(info.get("address") or "") > len(e.get("address") or "") and len(info["address"]) <= 240:
            e["address"] = info["address"]
    phones, _ = clean_phones(phones)
    have = {re.sub(r"\D", "", p["number"])[-8:] for p in e.get("phones", [])}
    for p in phones:
        tail = re.sub(r"\D", "", p["number"])[-8:]
        if tail and tail not in have:
            have.add(tail)
            e["phones"].append(p)
    e["phones"] = dedupe_phones(e["phones"])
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

CORP_SUFFIX_RE = re.compile(
    r"\b(?:pvt|private|ltd|limited|inc|incorporated|corp|corporation|llc|llp|plc|gmbh|ag|sa|bv|nv|co|company|group|holdings?)\b\.?",
    re.I)


def _addr_core_tokens(e):
    """Significant alphanumeric tokens from an address entry's street and full address."""
    raw = f"{e.get('street') or ''} {e.get('address') or ''}".lower()
    raw = CORP_SUFFIX_RE.sub(" ", raw)
    return {t for t in re.findall(r"[a-z]{2,}|\d+", raw)
            if t not in {"road", "rd", "street", "st", "avenue", "ave", "lane", "floor", "fl", "building", "bldg",
                         "suite", "ste", "plot", "block", "sector", "phase", "no", "number", "the", "and", "of", "in"}}


def _addr_pc(e):
    pc = re.sub(r"[\s-]", "", str((e.get("other") or {}).get("postal_code") or "")).upper()
    if len(pc) >= 4:
        return pc
    m = POSTAL_RE.search(e.get("address") or "")
    if m:
        return re.sub(r"[\s-]", "", m.group(0)).upper()
    nums = re.findall(r"\b(\d{3}\s?\d{3}|\d{5,6})\b", e.get("address") or "")
    return nums[-1].replace(" ", "") if nums else ""


def _same_place(a, b):
    """Accurately determines whether two address dicts refer to the exact same physical location."""
    ca, cb = _k(a.get("country") or ""), _k(b.get("country") or "")
    if ca and cb and ca != cb:
        return False
    city_a, city_b = _k(a.get("city") or ""), _k(b.get("city") or "")
    if city_a and city_b and city_a != city_b and city_a not in city_b and city_b not in city_a:
        return False
    ka = re.sub(r"\W+", "", (a.get("address") or "").lower())
    kb = re.sub(r"\W+", "", (b.get("address") or "").lower())
    if not ka or not kb:
        return False
    if ka == kb or ka in kb or kb in ka:
        return True
    pa, pb = _addr_pc(a), _addr_pc(b)
    if pa and pb and pa != pb:
        return False
    ta, tb = _addr_core_tokens(a), _addr_core_tokens(b)
    place_toks = set((city_a + " " + city_b + " " + ca + " " + cb).split()) | {pa.lower(), pb.lower()}
    sa, sb = ta - place_toks, tb - place_toks
    if not sa or not sb:
        return bool(city_a and city_b and (city_a == city_b or city_a in city_b or city_b in city_a) and (not pa or not pb or pa == pb))
    common = len(sa & sb)
    nums_a = {t for t in sa if any(c.isdigit() for c in t)}
    nums_b = {t for t in sb if any(c.isdigit() for c in t)}
    if nums_a and nums_b and not (nums_a & nums_b):
        return False  # Different building / plot / door numbers!
    if pa and pb and pa == pb:
        return common >= min(2, len(sa), len(sb))
    return common >= max(2, int(min(len(sa), len(sb)) * 0.65))


def get_addresses(pages):
    brand = brand_of(pages[0]["url"]).split("-")[0] if pages else ""
    entries = []

    def add(label, text, parts=None, phones=None, emails=None):
        phones, emails = phones or [], emails or []
        info = analyze_address(text)
        if not valid_address(info, has_parts=bool((parts or {}).get("street"))):
            return  # phone-number list, slogan, country name only ...
        other = dict(info["other"] or {})
        for kk, v in (parts or {}).items():  # JSON-LD gives exact values: they win
            if v and kk in ("street", "city", "country_code"):
                info[kk] = v
            elif v and kk in ("state", "postal_code"):
                other[kk] = v
        if info["country_code"]:  # a phone from another country does not belong to this address
            phones = [x for x in phones if not x.get("_region") or x["_region"] == info["country_code"]]
        phones_copy = [dict(p) for p in phones]
        cleaned_phones, phone_region = clean_phones(phones_copy)
        iso = info["country_code"] or phone_region \
            or next((r for r in (dial_region(p["number"]) for p in cleaned_phones) if r), None)
        cand_entry = {
            "address": info["address"],
            "street": info["street"],
            "city": info["city"],
            "country": country_name(iso),
            "other": other or None,
            "phones": dedupe_phones(cleaned_phones),
            "emails": list(dict.fromkeys(emails)),
            "_type": TYPE_NAMES.get(label, label) if label else "unlabeled",
        }
        idx = next((i for i, existing in enumerate(entries) if _same_place(cand_entry, existing)), None)
        if idx is not None:
            merge_entry(entries[idx], label, [dict(p) for p in phones], emails, info=cand_entry)
            return
        entries.append(cand_entry)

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

        # 2) HTML blocks: full scan on contact/about, only explicit <address>/footer or postal-code blocks on legal pages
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
            if p["cat"] == "legal" and not label and el.name != "address" and not POSTAL_RE.search(text):
                continue  # ignore random unlabelled legal paragraphs without an explicit postal code
            if looks_like_address(text):
                phones, emails = extract_contacts(contact_nodes(el), analyze_address(text)["country_code"])
                if p["cat"] == "legal" and emails and not any(brand in e.split("@")[-1] for e in emails):
                    continue   # another company's legal address (e.g. nykaafashion.com on nike.in)
                add(label, text, phones=phones, emails=emails)

    for p in pages:   # "... registered office at <address> and company number ..." sentences
        if p["cat"] not in ("legal", "contact", "about"):
            continue
        for m in REG_SENT.finditer(clean(p["soup"].get_text(" "))):
            add(label_of(m.group(1)), m.group(2).strip(" ,.;"))

    out = {"registered": [], "headquarters": [], "representative": [], "branch": [], "unlabeled": []}
    for e in entries:
        e["phones"] = dedupe_phones(e["phones"])
        out[e.pop("_type")].append(e)
    return out


# ---------------------------------------------------------------------
#  People / social
# ---------------------------------------------------------------------
def norm_person_name(name):
    """Normalizes a person's name for deduplication (strips titles/suffixes, fixes ALL CAPS)."""
    s = clean(name)
    if s.isupper() and len(s) > 3:
        s = s.title()
    return s


def person_key(name):
    """Canonical lowercase key for comparing two person names (ignores Mr/Dr/Jr/PhD, middle initials, and Al- prefixes)."""
    s = HONORIFIC_RE.sub("", clean(name)).lower()
    s = NAME_SUFFIX_RE.sub("", s)
    # Normalize Arabic article 'al-' / 'el-' before surnames ("Amin H. Al-Nasser" == "Amin H. Nasser")
    s = re.sub(r"\b(?:al|el)[-\s]+([a-z]{3,})", r"\1", s)
    tokens = re.sub(r"[^\w\s]", " ", s).split()
    # Drop single-letter middle initials when there are at least 2 full name words
    full_tokens = [t for t in tokens if len(t) > 1]
    if len(full_tokens) >= 2:
        tokens = full_tokens
    return " ".join(tokens)


def is_valid_person_name(name):
    """True only when `name` looks like an actual human name and not a UI label, heading, organization, or place."""
    s = clean(name)
    if not s or len(s) < 4 or len(s) > 55 or any(c.isdigit() for c in s):
        return False
    if s.isupper() and len(s.split()) >= 2:
        s = s.title()
    # Every word (except particles like van/de/al/bin) in a human name must start with an uppercase letter
    raw_words = HONORIFIC_RE.sub("", NAME_SUFFIX_RE.sub("", s)).split()
    if not raw_words or any(w.lower().rstrip(".") not in _PARTICLES and not w[0].isupper() for w in raw_words):
        return False
    if not NAME_RE.match(s) or NOT_NAME.match(s) or DESIG.search(s):
        return False
    pk = person_key(s)
    words = pk.split()
    if not 2 <= len(words) <= 5:
        return False
    if sum(w in BAD_NAME_TOKENS or w in COUNTRY_MAP for w in words) >= 2:
        return False
    if pk in COUNTRY_MAP or pk in REGION_COUNTRY or pk in CITY_COUNTRY:
        return False
    return True


def _find_name_near_desig(el, txt):
    """Finds the person's name inside the same card/container first, then falls back to nearby previous strings."""
    card = el.parent
    for _ in range(3):
        if card is None or card.name in ("body", "html", "main", "section", "ul", "ol", "tbody", "table"):
            break
        desig_count = sum(1 for sub in card.find_all(["p", "span", "div", "small", "em", "h4", "h5", "h6"])
                          if not sub.find(["p", "div", "li"] + H_TAGS) and DESIG.search(clean(sub.get_text(" "))))
        if desig_count > 1:
            break
        for cand in card.find_all(H_TAGS + ["strong", "b", "a", "p", "span", "div"]):
            if cand is el or cand.find(H_TAGS + ["p", "div", "li"]):
                continue
            t = norm_person_name(cand.get_text(" "))
            if t != txt and is_valid_person_name(t):
                return t
        card = card.parent
    for prev in el.find_all_previous(string=True, limit=6):
        t = norm_person_name(prev)
        if t and t != txt and prev.parent.name not in ("script", "style", "a" if in_nav(prev.parent) else ""):
            if is_valid_person_name(t):
                return t
            if len(t) > 4 and not DESIG.search(t):
                break
    return None


def get_people(pages):
    board, mgmt, seen_keys = [], [], set()
    for p in pages:
        if p["cat"] not in ("team", "about"):
            continue
        path = urlparse(p["url"]).path.lower()
        if re.search(r"advisory|advisor|constitution|research/team", path):
            continue    # advisory council / research sub-team pages are not corporate board or C-suite management
        on_board_page = bool(re.search(r"board|director|governance|aufsichtsrat", path)) \
            and not re.search(r"management|executive-?team|leadership|our-team", path)
        for node in walk(p["jsonld"]):
            if node.get("@type") == "Person" and node.get("name") and node.get("jobTitle"):
                nm = norm_person_name(str(node["name"]))
                jt = clean(str(node["jobTitle"]))
                pk = person_key(nm)
                if is_valid_person_name(nm) and DESIG.search(jt) and pk not in seen_keys:
                    seen_keys.add(pk)
                    is_b = on_board_page or bool(BOARD_RE.search(jt)) or bool(re.search(r"(?i)\bboard director\b|\bdirector\b$", jt))
                    (board if is_b else mgmt).append({"name": nm, "designation": jt})
        for el in p["soup"].find_all(["p", "span", "h4", "h5", "h6", "small", "em", "li", "div", "td"]):
            txt = clean(el.get_text(" "))
            if not 3 < len(txt) < 85 or not DESIG.search(txt) or el.find(["p", "div", "li"] + H_TAGS):
                continue
            if len(txt.split()) > 11 or txt.endswith("."):  # a sentence, not a job title
                continue
            if el.find_parent(["nav", "header", "footer"]) or in_nav(el) or any(
                    NOISE.search(" ".join(a.get("class", [])) + " " + (a.get("id") or "")) for a in el.parents):
                continue
            person_name = _find_name_near_desig(el, txt)
            if person_name:
                pk = person_key(person_name)
                if pk and pk not in seen_keys:
                    seen_keys.add(pk)
                    is_board = on_board_page or bool(BOARD_RE.search(txt)) \
                        or bool(re.search(r"(?i)\bboard director\b|\bdirector\b$", txt))
                    (board if is_board else mgmt).append({"name": person_name, "designation": txt})
    return board[:40], mgmt[:40]


def dedupe_people(people, exclude_keys=None):
    """Deduplicates people list and strictly filters out non-person names (e.g. 'politics of Oman')."""
    if not people:
        return []
    exclude_keys = set(exclude_keys or ())
    keep = []
    for p in sorted(people, key=lambda x: -(len(x.get("name") or "") + len(x.get("designation") or ""))):
        nm = norm_person_name(p.get("name") or "")
        des = clean(p.get("designation") or "")
        if not nm or not is_valid_person_name(nm):
            continue
        pk = person_key(nm)
        if not pk or pk in exclude_keys:
            continue
        if any(pk == person_key(ex["name"])
               or person_key(ex["name"]).startswith(pk + " ")
               or pk.startswith(person_key(ex["name"]) + " ")
               for ex in keep):
            continue
        item = {"name": nm, "designation": des, "_orig_id": id(p)}
        if "verified" in p:
            item["verified"] = bool(p["verified"])
        keep.append(item)
    order = {id(p): i for i, p in enumerate(people)}
    keep.sort(key=lambda x: order.get(x["_orig_id"], 999))
    for x in keep:
        x.pop("_orig_id", None)
    return keep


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
                n = norm_person_name(n.strip(" ."))
                if is_valid_person_name(n):
                    out.append({"name": n, "designation": role})
    return out


def is_profile(u):
    segs = [x for x in urlparse(u).path.lower().split("/") if x]
    return 0 < len(segs) <= 3 and not any(x in BAD_SEG for x in segs)


def clean_social_url(u):
    """Strips tracking query parameters and trailing slashes from social media profile URLs."""
    try:
        pu = urlparse(u.strip())
        path = pu.path.rstrip("/")
        return urlunparse((pu.scheme or "https", pu.netloc.lower(), path, "", "", ""))
    except Exception:
        return u.strip()


def get_social(pages):
    priority_urls, other_urls = [], []
    for p in pages:  # JSON-LD "sameAs" has highest priority
        for node in walk(p["jsonld"]):
            same = node.get("sameAs")
            if same:
                priority_urls += [same] if isinstance(same, str) else [x for x in same if isinstance(x, str)]
        for a in p["soup"].find_all("a", href=True):
            if a.find_parent("footer"):
                priority_urls.append(urljoin(p["url"], a["href"].strip()))
    for p in pages:
        other_urls += [u for _, u in p["links"]]
    out = {}
    for u in priority_urls + other_urls:
        h = host(u)
        for dom, name in SOCIAL.items():
            if (h == dom or h.endswith("." + dom)) and is_profile(u) \
                    and not any(x in u.lower() for x in ("sharer", "/share", "intent/", "dialog/")):
                out.setdefault(name, clean_social_url(u))
    return out


def none_if_empty(v):
    return v if v else None


DATA_KEYS = [
    "About Company", "Vision & Mission", "Support collateral", "Accomplishments Certificate", "Awards list",
    "Achievements Document", "Registered Office Address", "Corporate Headquarters Address",
    "Branch Office Address", "Representative Office Address", "Social Media links", "Board Members",
    "Management Team members",
]

# =====================================================================
#  AI layers (used for any field that is still null after site + free sources)
# =====================================================================
ANTHROPIC_KEY = os.getenv("ANTHROPIC_API_KEY", "").strip()
AI_MODEL = os.getenv("AI_MODEL", "claude-sonnet-4-20250514").strip()

AI_FIELDS = {
    "About Company": "2-3 sentence description of the company (string)",
    "Vision & Mission": 'object {"vision": "...", "mission": "...", "values": "..."} stating the company vision, mission/purpose, and core values/principles',
    "Awards list": 'list of {"title": "...", "event": "...", "year": 2024} notable awards, honors, rankings (e.g. Time 100, Forbes, Fortune, Gartner, Motor Trend, etc.), and recognitions won by the company',
    "Registered Office Address": "list of full postal address strings",
    "Corporate Headquarters Address": "list of full postal address strings",
    "Branch Office Address": "list of full postal address strings (max 5)",
    "Representative Office Address": "list of full postal address strings",
    "Board Members": 'list of {"name": "...", "designation": "..."} current board of directors members (real human names only)',
    "Management Team members": 'list of {"name": "...", "designation": "..."} key executives (CEO, President, CFO, CTO, Founders, etc. — real human names only)',
    "Social Media links": 'object such as {"linkedin": "https://..."} (official accounts only)',
    "Support collateral": 'list of {"title": "...", "url": "https://..."} brochures / catalogues / datasheets / system cards (use actual document topic title, never hash filenames)',
    "Accomplishments Certificate": 'list of {"title": "...", "year": 2024} certifications, compliance standards (e.g. SOC 2 Type II, ISO 27001, ISO 9001, HIPAA, GDPR, B Corp, Public Benefit Corporation), accreditations, and major corporate achievements/milestones',
    "Achievements Document": 'list of {"title": "...", "year": 2024, "url": "https://..."} key published annual/impact/sustainability/transparency/safety reports or milestone publications (include url if known)',
}


def normalize_ai(key, v):
    """Converts the AI answer into the same shape the crawler returns. Bad values become None."""
    if not v:
        return None
    if key == "About Company":
        return dedupe_sentences(clean(v)) if isinstance(v, str) else None
    if key == "Vision & Mission":
        if isinstance(v, str) and len(v.strip()) >= 25:
            return {"mission": dedupe_sentences(clean(v))}
        if not isinstance(v, dict):
            return None
        return dedupe_vision_mission({str(a).lower(): clean(str(b)) for a, b in v.items() if b and str(b).lower() != "null"})
    if key == "Social Media links":
        if not isinstance(v, dict):
            return None
        out = {}
        for a, b in v.items():
            if isinstance(b, str) and b.startswith("http"):
                k = "x" if str(a).lower() == "twitter" else str(a).lower()
                out.setdefault(k, clean_social_url(b))
        return out or None
    if key.endswith("Address"):
        out = []
        for a in (v if isinstance(v, list) else [v]):
            if isinstance(a, dict):
                a = a.get("address") or ", ".join(str(a.get(k)) for k in ("street", "city", "country") if a.get(k))
            if not isinstance(a, str):
                continue
            info = analyze_address(a)
            if not valid_address(info):
                continue
            cand = {"address": info["address"], "street": info["street"], "city": info["city"],
                    "country": country_name(info["country_code"]), "other": info["other"],
                    "phones": [], "emails": []}
            if not any(_same_place(cand, ex) for ex in out):
                out.append(cand)
        return out or None
    if key in ("Board Members", "Management Team members"):
        raw = [{"name": clean(x["name"]), "designation": clean(x.get("designation") or "")}
               for x in (v if isinstance(v, list) else []) if isinstance(x, dict) and x.get("name")]
        return dedupe_people(raw) or None
    if key == "Awards list":
        raw = []
        for x in (v if isinstance(v, list) else []):
            if isinstance(x, str) and len(x.strip()) >= 6:
                raw.append(award_entry(clean(x), None, _year(x)))
            elif isinstance(x, dict) and x.get("title"):
                raw.append(award_entry(clean(x["title"]), x.get("event"), x.get("year")))
        return merge_awards(raw) or None
    if key == "Support collateral":
        raw = [add_year({"title": clean(x["title"]), "url": x["url"]})
               for x in (v if isinstance(v, list) else [])
               if isinstance(x, dict) and x.get("title") and str(x.get("url", "")).startswith("http")]
        return dedupe_docs(raw)
    if key == "Achievements Document":
        raw = []
        for x in (v if isinstance(v, list) else []):
            if isinstance(x, str) and len(x.strip()) >= 6:
                raw.append(add_year({"title": clean(x)}))
            elif isinstance(x, dict) and x.get("title"):
                d = add_year({"title": clean(x["title"]), "year": x.get("year")})
                if str(x.get("url") or "").startswith("http"):
                    d["url"] = x["url"]
                raw.append(d)
        return dedupe_docs(raw)
    if key == "Accomplishments Certificate":
        raw = []
        for x in (v if isinstance(v, list) else []):
            if isinstance(x, str) and len(x.strip()) >= 6:
                raw.append(add_year({"title": clean(x)}))
            elif isinstance(x, dict) and x.get("title"):
                raw.append(add_year({"title": clean(x["title"]), "year": x.get("year")}))
        return dedupe_certs(raw)
    return None


def parse_json_obj(text):
    """Finds the biggest valid JSON object inside any text (ignores narration / markdown)."""
    dec, best, pos = json.JSONDecoder(), {}, 0
    while True:
        i = text.find("{", pos)
        if i < 0:
            return best
        try:
            obj, end = dec.raw_decode(text[i:])
            if isinstance(obj, dict) and len(obj) > len(best):
                best = obj
            pos = i + end
        except ValueError:
            pos = i + 1


def _needs_ai_fallback(data):
    """True when any important corporate field (including Vision & Mission, Awards, Achievements) is still null."""
    has_any_addr = any(data.get(k) for k in ("Corporate Headquarters Address", "Registered Office Address"))
    if not has_any_addr:
        return True
    important = ("About Company", "Vision & Mission", "Awards list", "Accomplishments Certificate",
                 "Achievements Document", "Board Members", "Management Team members", "Social Media links")
    return any(data.get(k) is None for k in important)


_VERIFY = threading.local()   # per-request crawled text (each request runs in its own thread)


def _supported(text, src_words, ratio=0.7):
    words = [w for w in _norm(text).split() if len(w) > 3]
    return bool(words) and sum(w in src_words for w in words) / len(words) >= ratio


def verify_against_source(key, value, source_text):
    """AI answer is kept ONLY when the crawled/Wikipedia text proves it. Otherwise None."""
    full = getattr(_VERIFY, "text", "") or source_text
    if not value or not full:
        return None
    raw_low = full.lower()
    src = set(_norm(full).split())
    if key == "About Company":
        return value if _supported(value, src, 0.6) else None
    if key == "Vision & Mission":
        out = {k: v for k, v in value.items() if _supported(v, src, 0.7)}
        return out or None
    if key in ("Board Members", "Management Team members"):
        keep = [p for p in value if all(t in src for t in person_key(p["name"]).split())]
        return keep or None
    if key in ("Awards list", "Accomplishments Certificate"):
        keep = [a for a in value if _supported(a["title"], src, 0.8)]
        return keep or None
    if key in ("Achievements Document", "Support collateral"):
        keep = [d for d in value if _supported(d["title"], src, 0.8)
                and d.get("url") and d["url"].lower() in raw_low]
        return keep or None
    if key.endswith("Address"):
        keep = []
        for a in value:
            nums = re.findall(r"\d+", a.get("street") or "")
            pc = re.sub(r"\s", "", str((a.get("other") or {}).get("postal_code") or "")).lower()
            city_ok = bool(a.get("city")) and _k(a["city"]) in _k(full)
            num_ok = bool(nums) and all(n in src for n in nums)
            pc_ok = bool(pc) and pc in raw_low.replace(" ", "")
            if city_ok and (num_ok or pc_ok):
                keep.append(a)
        return keep or None
    if key == "Social Media links":
        return None      # AI social links are never trusted (site footer / Wikidata only)
    return None


STRICT_RULES = (
    "STRICT RULES:\n"
    "1. Prefer facts in SOURCE TEXT; use web search only to confirm or fill gaps.\n"
    "2. Only real, verifiable facts about THIS company. Unsure = null. Wrong is worse than null.\n"
    "3. People: real human names, exact current designation, no former employees.\n"
    "4. Awards: year and awarding body only when known. Never invent.\n"
    "5. Addresses: full postal (street+city+country). No city-only guesses as street.\n"
    "6. Never invent URLs. Only give a url if it appeared in SOURCE TEXT or search results.\n"
    "7. JSON only, no markdown.")


def _site_context_snippet(pages, max_chars=9000):
    """Per-category excerpts so the AI answers from real site text."""
    want = {"about": 2500, "team": 2500, "awards": 1800, "contact": 1500, "legal": 800, "home": 1200}
    chunks, used = [], {}
    for p in pages:
        c = "home" if p["cat"] == "home" else p["cat"]
        if p.get("virtual") or c not in want:
            continue
        if used.get(c, 0) >= want[c]:
            continue
        txt = clean(p["soup"].get_text(" "))
        take = txt[: want[c] - used.get(c, 0)]
        if take:
            chunks.append(f"[{c.upper()} | {p['url']}] {take}")
            used[c] = used.get(c, 0) + len(take)
        if sum(len(x) for x in chunks) >= max_chars:
            break
    return "\n".join(chunks)[:max_chars]


def ai_fill(url, data, context_text=""):
    if not ANTHROPIC_KEY:
        return [], "AI web-search fallback is off: set ANTHROPIC_API_KEY to enable it."
    if not _needs_ai_fallback(data):
        return [], None
    missing = [k for k in AI_FIELDS if data.get(k) is None]
    if not missing:
        return [], None
    spec = "\n".join(f'- "{k}": {AI_FIELDS[k]}' for k in missing)
    ctx_block = f"\n=== SOURCE TEXT (crawled from the company's own website / Wikipedia) ===\n{context_text[:8000]}\n=== END SOURCE ===\n" if context_text else ""
    prompt = (
        f"Company website: {url}{ctx_block}\n"
        "Use web search only to confirm facts or fill gaps (if it is a shop or product site, use the parent company).\n"
        f"Return ONLY one JSON object with exactly these keys:\n{spec}\n"
        + STRICT_RULES)
    messages = [{"role": "user", "content": prompt}]
    try:
        text = ""
        for _ in range(3):  # web search can pause the turn: continue up to 2 more times
            r = requests.post(
                "https://api.anthropic.com/v1/messages", timeout=120,
                headers={"x-api-key": ANTHROPIC_KEY, "anthropic-version": "2023-06-01",
                         "content-type": "application/json"},
                json={"model": AI_MODEL, "max_tokens": 4000,
                      "tools": [{"type": "web_search_20250305", "name": "web_search", "max_uses": 5}],
                      "messages": messages})
            if (r.status_code == 400 and "credit balance" in r.text) or r.status_code in (401, 403):
                return [], "AI web-search fallback is off: Anthropic key invalid or no credit."
            if r.status_code != 200:
                return [], f"AI web-search fallback failed: HTTP {r.status_code}: {r.text[:300]}"
            body = r.json()
            blocks = body.get("content", [])
            text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
            if body.get("stop_reason") == "pause_turn":
                messages = messages + [{"role": "assistant", "content": blocks}]
                continue
            break
        got = parse_json_obj(text)
    except Exception as e:
        return [], f"AI web-search fallback failed: {str(e)[:200]}"
    filled = []
    for k in missing:
        v = normalize_ai(k, got.get(k))
        v = verify_against_source(k, v, context_text)
        if v:
            data[k] = v
            filled.append(k)
    return filled, None


GEMINI_KEY = os.getenv("GEMINI_API_KEY", "").strip()
_GEM_CACHE = {"models": None}
_DEAD_GEM_MODELS = {}  # remembers (model, use_search) pairs that returned 429/404 in this process
PREFERRED_GEMINI_MODELS = [
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
    "gemini-2.0-flash",
    "gemini-2.0-flash-lite",
    "gemini-1.5-flash",
    "gemini-1.5-flash-8b",
    "gemma-3-27b-it",
    "gemma-3-12b-it",
]
BAD_GEM_MODEL_RE = re.compile(r"omni|preview|exp|thinking|image|tts|live|audio|embed|vision|veo|imagen|aqa|robotics|learnlm", re.I)

print("ANTHROPIC key set:", bool(ANTHROPIC_KEY), "| GEMINI key set:", bool(GEMINI_KEY),
      "| GEMINI_MODEL env:", os.getenv("GEMINI_MODEL"), flush=True)


def gemini_models():
    """Returns stable free-tier friendly Flash + Gemma 3 models first, filtering out 0-quota omni/preview/exp models."""
    env = [m.strip() for m in os.getenv("GEMINI_MODEL", "").split(",")
           if m.strip().lower().startswith(("gemini", "gemma")) and not BAD_GEM_MODEL_RE.search(m)]
    if _GEM_CACHE["models"] is None:
        found = []
        try:
            r = requests.get("https://generativelanguage.googleapis.com/v1beta/models",
                             params={"pageSize": 200}, headers={"x-goog-api-key": GEMINI_KEY}, timeout=15)
            for m in r.json().get("models", []):
                name = m["name"].removeprefix("models/")
                if "generateContent" in m.get("supportedGenerationMethods", []) \
                        and ("flash" in name or name.startswith("gemma-3-")) \
                        and not BAD_GEM_MODEL_RE.search(name):
                    found.append(name)
        except Exception:
            pass
        ordered = [m for m in PREFERRED_GEMINI_MODELS if m in found] + [m for m in found if m not in PREFERRED_GEMINI_MODELS]
        _GEM_CACHE["models"] = ordered or PREFERRED_GEMINI_MODELS[:6]
    return list(dict.fromkeys(env + _GEM_CACHE["models"]))[:8]


_GEM_ANS = {}   # url -> (answer, grounded)  : repeated tests do not use quota again


def gemini_fill(url, data, context_text=""):
    if not GEMINI_KEY:
        return [], "Gemini web-search fallback is off: set GEMINI_API_KEY."
    if not _needs_ai_fallback(data):
        return [], None
    missing = [k for k in AI_FIELDS if data.get(k) is None and k != "Support collateral"]
    if not missing:
        return [], None
    spec = "\n".join(f'- "{k}": {AI_FIELDS[k]}' for k in missing)
    ctx_block = f"\n=== SOURCE TEXT (crawled from the company's own website / Wikipedia) ===\n{context_text[:8000]}\n=== END SOURCE ===\n" if context_text else ""
    base = (f"Company website: {url}{ctx_block}\n"
            f"Return ONLY one JSON object with exactly these keys:\n{spec}\n"
            + STRICT_RULES)
    got, errs, grounded = {}, [], False
    if url in _GEM_ANS:
        got, grounded = _GEM_ANS[url]
    for use_search in ((True, False) if not got else ()):
        prompt = base + ("\nUse web search to confirm facts." if use_search
                         else "\nAnswer accurately using the provided context and verified facts from your knowledge.")
        for model in gemini_models():
            # gemma models do not support google_search tool; only run them in plain mode
            if use_search and model.startswith("gemma"):
                continue
            if _DEAD_GEM_MODELS.get((model, use_search), 0) > _time.time():
                continue
            body = {"contents": [{"parts": [{"text": prompt}]}],
                    "generationConfig": {"temperature": 0.1, "topP": 0.8}}
            if use_search:
                body["tools"] = [{"google_search": {}}]
            try:
                r = requests.post(
                    f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                    timeout=90, headers={"x-goog-api-key": GEMINI_KEY, "content-type": "application/json"},
                    json=body)
            except Exception as e:
                errs.append(f"{model}: {str(e)[:80]}")
                continue
            if r.status_code != 200:
                try:
                    msg = r.json()["error"]["message"][:100]
                except Exception:
                    msg = ""
                errs.append(f"{model}({'search' if use_search else 'plain'}): {r.status_code} {msg}")
                if r.status_code in (400, 404, 429):
                    _DEAD_GEM_MODELS[(model, use_search)] = _time.time() + (86400 if r.status_code in (400, 404) else 600)
                continue
            try:
                parts = r.json()["candidates"][0]["content"]["parts"]
                got = parse_json_obj("".join(p.get("text", "") for p in parts))
            except Exception:
                errs.append(f"{model}: bad response")
                continue
            if got:
                grounded = use_search
                break
        if got:
            _GEM_ANS[url] = (got, grounded)
            break
    if not got:
        return [], "Gemini fallback failed: " + " ; ".join(errs)[:500]
    filled = []
    for k in missing:
        v = normalize_ai(k, got.get(k))
        v = verify_against_source(k, v, context_text)
        if v:
            data[k] = v
            filled.append(k)
    return filled, None


def ai_any(url, data, context_text=""):
    """Tries the Gemini/Gemma layer first, then the Anthropic layer. 'is off' messages are hidden."""
    filled, errs = [], []
    for fn in (gemini_fill, ai_fill):
        try:
            f, e = fn(url, data, context_text=context_text) or ([], f"{fn.__name__} returned nothing")
        except Exception as ex:
            f, e = [], f"{fn.__name__} crashed: {str(ex)[:150]}"
        filled += f
        if e and "is off" not in e:
            errs.append(e)
    return filled, (" | ".join(errs) or None)


# =====================================================================
#  Free public sources: Wikipedia, Wikidata, SEC EDGAR
# =====================================================================
def wiki_clean(v):
    v = re.sub(r"<ref[^>]*>.*?</ref>|<ref[^>]*/>|<!--.*?-->", "", v, flags=re.S)
    v = re.sub(r"<br\s*/?>", "\n", v, flags=re.I)
    v = re.sub(r"\[\[(?:[^\]|]*\|)?([^\]]*)\]\]", r"\1", v)
    # Convert multi-item templates ({{ubl|a|b}}, {{hlist|a|b}}, {{plainlist|...}}) into newline-separated items
    for _ in range(3):
        v_next = re.sub(
            r"\{\{\s*(?:ubl|unbulleted\s+list|hlist|flatlist|plainlist|bulleted\s+list|blist|csv)\s*\|([^{}]*)\}\}",
            lambda m: "\n".join(m.group(1).split("|")), v, flags=re.I)
        if v_next == v:
            break
        v = v_next
    v = re.sub(r"\{\{[^{}|]*\|", "", v)
    v = re.sub(r"\{\{[^{}]*\}\}|\}\}", "", v)
    return v.strip()


NON_COMPANY_WIKI_RE = re.compile(
    r"^(?:politics|economy|history|geography|demographics|culture|government|list|index|outline|timeline|"
    r"category|template|portal| telecommunications|transport|education|religion|media|foreign\s+relations)\s+(?:of|in)\b", re.I)


@lru_cache(maxsize=256)
def wiki_title(url):
    """Wikipedia article of the company that owns this website (rejects non-company pages like 'Politics of Oman')."""
    label, want = brand_of(url), reg_domain(url)
    label_norm = re.sub(r"[^a-z0-9]", "", label.lower())
    try:
        r = SESSION.get("https://en.wikipedia.org/w/api.php", timeout=8, params={
            "action": "query", "format": "json", "list": "search", "srsearch": label + " company", "srlimit": 5})
        for hit in r.json().get("query", {}).get("search", []):
            cand_title = hit["title"]
            if NON_COMPANY_WIKI_RE.search(cand_title):
                continue
            title_norm = re.sub(r"[^a-z0-9]", "", cand_title.lower())
            # Require the article title to share at least the brand name or a 4+ char prefix with the domain brand
            if label_norm and len(label_norm) >= 4 and label_norm[:4] not in title_norm and title_norm[:4] not in label_norm:
                continue
            r2 = SESSION.get("https://en.wikipedia.org/w/api.php", timeout=8, params={
                "action": "query", "format": "json", "prop": "extlinks", "titles": cand_title, "ellimit": 500})
            for pg in r2.json().get("query", {}).get("pages", {}).values():
                for x in pg.get("extlinks", []):
                    l = x.get("*", "")
                    if reg_domain(l if l.startswith("http") else "https:" + l) == want:
                        return cand_title
    except Exception:
        pass
    return None


def wiki_about(url):
    title = wiki_title(url)
    if not title:
        return None
    try:
        r = SESSION.get("https://en.wikipedia.org/api/rest_v1/page/summary/" + quote(title.replace(" ", "_")), timeout=8)
        return dedupe_sentences(clean(r.json().get("extract", "")))
    except Exception:
        return None


WIKI_VM_SENT_RE = re.compile(
    r"([^.!?]*\b(?:\w+['’]s|its|our)\s+(?:mission|vision)\s+(?:is|was)\b[^.!?]*[.!])", re.I)


def wiki_fill(url, data):
    """Free fallback: details from the Wikipedia article & infobox when the site could not give them."""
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

    plain_wiki = clean(re.sub(r"==+[^=]+=+", " ", wiki_clean(text)))

    # 1. Corporate HQ
    if data.get("Corporate Headquarters Address") is None and data.get("Registered Office Address") is None:
        city, country = field("hq_location_city", "location_city"), field("hq_location_country", "country")
        full = field("headquarters", "hq_location")
        parts = [x for x in (city, country) if x] or ([full] if full else [])
        if parts:
            c = country or parts[-1].split(",")[-1].strip()
            data["Corporate Headquarters Address"] = [{
                "address": ", ".join(parts), "street": None, "city": city or parts[0].split(",")[0].strip(),
                "country": country_name(country_to_iso(c)) or c, "other": None, "phones": [], "emails": [],
                "note": "From Wikipedia infobox"}]
            filled.append("Corporate Headquarters Address")

    # 2. Key people
    if data.get("Management Team members") is None or data.get("Board Members") is None:
        mgmt_people, board_people = [], []
        key_people_text = field("key_people", "founders", "founder")
        if key_people_text:
            # Split on newlines, pipes, bullets, semicolons, or closing paren before a new capitalized name
            raw_lines = re.split(r"\n|\||•|;|<br\s*/?>|(?<=\))\s+(?=[A-Z])", key_people_text)
            for line in raw_lines:
                line = line.strip(" *•|,-")
                if not line:
                    continue
                m = re.match(r"^([^()|]+?)\s*\(([^()|]+)\)\s*$", line)   # Name (Designation)
                if m and is_valid_person_name(m.group(1).strip()):
                    nm = norm_person_name(m.group(1).strip())
                    des = clean(m.group(2).strip(" ()|,-"))
                    is_exec = bool(re.search(r"\b(?:ceo|chief|president|cfo|coo|cto|managing director|founder)\b", des, re.I))
                    if BOARD_RE.search(des) and not is_exec:
                        board_people.append({"name": nm, "designation": des})
                    else:
                        mgmt_people.append({"name": nm, "designation": des})
                elif is_valid_person_name(line):
                    mgmt_people.append({"name": norm_person_name(line), "designation": "Key Executive / Founder"})
        # Upgrade generic 'Board member' designations in Board Members if Wikipedia specifies 'Chairman'
        if board_people and data.get("Board Members"):
            for bp in board_people:
                bpk = person_key(bp["name"])
                for ex in data["Board Members"]:
                    if person_key(ex["name"]) == bpk and ex.get("designation", "").lower() == "board member":
                        ex["designation"] = bp["designation"]
        elif board_people and data.get("Board Members") is None:
            data["Board Members"] = dedupe_people(board_people)[:10]
            filled.append("Board Members")
        if data.get("Management Team members") is None and mgmt_people:
            mgmt_people = dedupe_people(mgmt_people)
            if mgmt_people:
                data["Management Team members"] = mgmt_people[:10]
                filled.append("Management Team members")

    # 3. About
    about_text = wiki_about(url)
    if data.get("About Company") is None and about_text:
        data["About Company"] = about_text
        filled.append("About Company")

    # 4. Vision & Mission from Wikipedia / About summary when missing on site
    if data.get("Vision & Mission") is None:
        vm = {}
        # motto = field("motto", "purpose")
        # if motto and len(motto) >= 15:
        #     vm["mission"] = clean(motto)
        search_pool = (about_text or "") + " " + plain_wiki[:15000]
        for m in WIKI_VM_SENT_RE.finditer(search_pool):
            sent = clean(m.group(1))
            if not 30 <= len(sent) <= 300:
                continue
            if re.search(r"\bvision\b", sent, re.I) and "vision" not in vm:
                vm["vision"] = sent
            elif "mission" not in vm:
                vm["mission"] = sent
            if "vision" in vm and "mission" in vm:
                break
        # if not vm and data.get("About Company"):
        #     ab = data["About Company"]
        #     if re.search(r"\b(?:working to|dedicated to|mission|build|accelerate|develop|create)\b", ab, re.I):
        #         vm["mission"] = ab
        vm = dedupe_vision_mission(vm)
        if vm:
            data["Vision & Mission"] = vm
            filled.append("Vision & Mission")

    # # 5. Awards & Certifications from Wikipedia article text when missing on site
    # if data.get("Awards list") is None or data.get("Accomplishments Certificate") is None:
    #     w_awards, w_certs = [], []
    #     for sent in re.split(r"(?<=[.!?])\s+", plain_wiki[:40000]):
    #         sent = clean(sent)
    #         if not 20 <= len(sent) <= 220 or BAD_AWARD_RE.search(sent):
    #             continue
    #         yr = _year(sent)
    #         if CERT_RE.search(sent) and len(w_certs) < 10:
    #             w_certs.append({"title": sent, **({"year": yr} if yr else {})})
    #         elif AWARD_RE.search(sent) and yr and len(w_awards) < 15:
    #             w_awards.append(award_entry(sent, None, yr))
    #     if data.get("Awards list") is None and w_awards:
    #         merged_w = merge_awards(w_awards)
    #         if merged_w:
    #             data["Awards list"] = merged_w[:15]
    #             filled.append("Awards list")
    #     if data.get("Accomplishments Certificate") is None and w_certs:
    #         deduped_c = dedupe_certs(w_certs)
    #         if deduped_c:
    #             data["Accomplishments Certificate"] = deduped_c[:10]
    #             filled.append("Accomplishments Certificate")

    return filled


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
        award_ids = wd_ids(claims, "P166")[:25]
        # roles = [("P169", "Chief Executive Officer", "mgmt"), ("P112", "Founder", "mgmt"),
        #          ("P488", "Chairperson", "board"), ("P3320", "Board member", "board")]
        people = {p: wd_ids(claims, p)[:12] for p, _, _ in roles}
        labels = wd_labels(hq_ids + ctry_ids + award_ids + [i for v in people.values() for i in v])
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
    # if data.get("Vision & Mission") is None:
    #     motto = wd_text(claims, "P1451")  # P1451 = motto / slogan text on Wikidata
    #     if motto and len(motto) >= 15:
    #         data["Vision & Mission"] = {"mission": motto}
    #         filled.append("Vision & Mission")
    if data.get("Social Media links") is None:
        social = {}
        for prop, fmt, name in (("P2002", "https://x.com/{}", "x"),
                                ("P2003", "https://www.instagram.com/{}", "instagram"),
                                ("P2013", "https://www.facebook.com/{}", "facebook"),
                                ("P4264", "https://www.linkedin.com/company/{}", "linkedin"),
                                ("P2397", "https://www.youtube.com/channel/{}", "youtube")):
            v = wd_text(claims, prop)
            if v:
                social[name] = fmt.format(v)
        if social:
            data["Social Media links"] = social
            filled.append("Social Media links")
    if data.get("Awards list") is None and award_ids:
        years = {}
        for st in claims.get("P166", []):
            v = (st.get("mainsnak", {}).get("datavalue") or {}).get("value")
            q = st.get("qualifiers", {}).get("P585")
            if isinstance(v, dict) and v.get("id") and q:
                t = ((q[0].get("datavalue") or {}).get("value") or {}).get("time", "")
                m = re.search(r"(\d{4})", t)
                if m:
                    years[v["id"]] = int(m.group(1))
        awards = merge_awards([award_entry(labels[i], None, years.get(i)) for i in award_ids if labels.get(i)])
        if awards:
            data["Awards list"] = awards
            filled.append("Awards list")
    mgmt, board = [], []
    for prop, role, kind in roles:
        for pid in people[prop]:
            cand_nm = labels.get(pid)
            if cand_nm and is_valid_person_name(cand_nm):
                (mgmt if kind == "mgmt" else board).append({"name": cand_nm, "designation": role})

    board_existing = {person_key(p["name"]) for p in (data.get("Board Members") or [])}
    mgmt_existing = {person_key(p["name"]) for p in (data.get("Management Team members") or [])}
    # Prioritize executive roles (CEO / Founder) for Management Team so the CEO isn't swallowed as a generic 'Board member'
    mgmt = dedupe_people(mgmt, exclude_keys=board_existing)
    if mgmt and data.get("Management Team members") is None:
        data["Management Team members"] = mgmt
        mgmt_existing = {person_key(p["name"]) for p in mgmt}
        filled.append("Management Team members")
    board = dedupe_people(board, exclude_keys=mgmt_existing)
    if board and data.get("Board Members") is None:
        data["Board Members"] = board
        filled.append("Board Members")
    return filled


def free_layers(url, data):
    filled = []
    for fn in (free_fill, wiki_fill):
        try:
            filled += fn(url, data)
        except Exception as ex:
            print(f"[free layer failed] {fn.__name__}: {ex}", flush=True)
            traceback.print_exc()
    return filled


def dedupe_addresses(data):
    """Deduplicates addresses within and across all address categories, merging phones/emails into the kept entry."""
    fields = ("Registered Office Address", "Corporate Headquarters Address",
              "Representative Office Address", "Branch Office Address")
    primary_known = []
    for f in fields:
        keep = []
        for e in data.get(f) or []:
            pool = keep + (primary_known if f in ("Representative Office Address", "Branch Office Address") else [])
            match = next((k for k in pool if _same_place(e, k)), None)
            if match is not None:
                merge_entry(match, None, [dict(p) for p in e.get("phones", [])], e.get("emails", []), info=e)
            else:
                e["phones"] = dedupe_phones(e.get("phones", []))
                e["emails"] = list(dict.fromkeys(e.get("emails", [])))
                keep.append(e)
        data[f] = keep or None
        if f in ("Registered Office Address", "Corporate Headquarters Address") and keep:
            primary_known.extend(keep)


def finalize_data(data):
    """Final pass across all 13 fields to guarantee accuracy and zero duplicates regardless of source."""
    if data.get("About Company"):
        data["About Company"] = dedupe_sentences(data["About Company"])
    if data.get("Vision & Mission"):
        data["Vision & Mission"] = dedupe_vision_mission(data["Vision & Mission"])
    for doc_field in ("Support collateral", "Achievements Document"):
        if data.get(doc_field):
            data[doc_field] = dedupe_docs(data[doc_field])
    if data.get("Accomplishments Certificate"):
        data["Accomplishments Certificate"] = dedupe_certs(data["Accomplishments Certificate"])
    if data.get("Awards list"):
        cert_norms = {_norm(c["title"]) for c in (data.get("Accomplishments Certificate") or [])}
        merged_aw = merge_awards(data["Awards list"])
        data["Awards list"] = [a for a in merged_aw if _norm(a["title"]) not in cert_norms] or None
    dedupe_addresses(data)
    if data.get("Management Team members"):
        data["Management Team members"] = dedupe_people(data["Management Team members"]) or None
    if data.get("Board Members"):
        mgmt_keys = {person_key(m["name"]) for m in (data.get("Management Team members") or [])}
        # If someone is in Management Team (e.g. CEO) and also listed in Board Members only as generic 'Board member', keep them in Management
        filtered_board = [
            b for b in data["Board Members"]
            if person_key(b.get("name", "")) not in mgmt_keys
            or re.search(r"\b(?:chair(?:man|person|woman)?|independent|trustee)\b", b.get("designation") or "", re.I)
        ]
        data["Board Members"] = dedupe_people(filtered_board) or None
        board_keys = {person_key(b["name"]) for b in (data["Board Members"] or [])}
        if data.get("Management Team members"):
            data["Management Team members"] = dedupe_people(data["Management Team members"], exclude_keys=board_keys) or None
    if data.get("Social Media links") and isinstance(data["Social Media links"], dict):
        soc = {}
        for k, v in data["Social Media links"].items():
            if isinstance(v, str) and v.startswith("http"):
                nk = "x" if k.lower() == "twitter" else k.lower()
                soc.setdefault(nk, clean_social_url(v))
        data["Social Media links"] = soc or None
    return data

def solid_addr(u):
    """A complete address: street + place + a postal code / PO box / street number."""
    o = u.get("other") or {}
    return bool(u.get("street") and (u.get("city") or u.get("country"))
                and (o.get("postal_code") or o.get("po_box") or re.search(r"\d", u["street"])))

def blocked_response(url, reason):
    data = {k: None for k in DATA_KEYS}
    hints = [reason, "This site blocks automated access, so only public fallback data is returned."]
    about = wiki_about(url)
    if about:
        data["About Company"] = about
        hints.append("'About Company' is from Wikipedia (the website itself could not be read).")
    free_filled = free_layers(url, data)
    if not free_filled:
        hints.append("Free fallback (Wikidata / SEC / Wikipedia) found no HQ or key people.")
        _VERIFY.text = about or ""
    ai_filled, ai_err = ai_any(url, data, context_text=about or "")
    finalize_data(data)
    filled = list(dict.fromkeys(free_filled + ai_filled))
    if filled:
        hints.append("Filled from public sources, not read from the site: " + ", ".join(filled))
    if ai_err:
        hints.append(ai_err)
    return {"url": url, "pages_crawled": [], "data": data,
            "diagnostics": {"blocked": True, "filled_by_web_search": filled, "hints": hints}}


# =====================================================================
#  API
# =====================================================================
def normalize_url(raw):
    """Accepts almost any input: 'nike', 'www.nike.com', 'HTTP://Nike.com/', '//nike.com', 'info@nike.com' ..."""
    u = (raw or "").strip().strip("\"'<>[]() ")
    u = re.sub(r"\s+", "", u)
    u = re.sub(r"^mailto:", "", u, flags=re.I)
    if "@" in u and "/" not in u:          # email -> its domain
        u = u.split("@")[-1]
    scheme = "https"
    m = re.match(r"^(https?):/{1,3}", u, re.I)
    if m:
        scheme, u = m.group(1).lower(), u[m.end():]
    else:
        u = u.lstrip("/")
    if not u:
        raise HTTPException(status_code=400, detail="URL is empty")
    netloc, sep, rest = u.partition("/")
    if "." not in netloc and netloc.lower() != "localhost":
        netloc += ".com"                    # 'nike' -> nike.com
    try:
        netloc = netloc.encode("idna").decode("ascii")   # unicode domains
    except Exception:
        pass
    return f"{scheme}://{netloc}{sep}{rest}"


def url_variants(u):
    """https://x.com -> also https://www.x.com and http://x.com (some sites work only with one of them)."""
    p = urlparse(u)
    rest = u[len(p.scheme) + 3 + len(p.netloc):]
    other = p.netloc.removeprefix("www.") if p.netloc.startswith("www.") else "www." + p.netloc
    other_scheme = "http" if p.scheme == "https" else "https"
    return list(dict.fromkeys([u, f"{p.scheme}://{other}{rest}", f"{other_scheme}://{p.netloc}{rest}"]))


@app.get("/extract", response_model=CorporateDataResponse)
def extract_data(url: str = Query(..., description="Any company website URL")):
    clean_url = normalize_url(url)
    _VERIFY.text = ""
    try:
        return _extract(clean_url)
    except Exception as ex:                 # never return a 500: use the public-source fallback
        traceback.print_exc()
        return blocked_response(clean_url, f"Extraction error: {str(getattr(ex, 'detail', ex))[:200]}")


def _extract(url: str):
    state = CrawlState(deep=True, budget=400)
    pages, crawl_err = [], None
    for cand in url_variants(url):
        try:
            pages = crawl(cand, state)
            url, crawl_err = cand, None
            break
        except Exception as ex:
            crawl_err = str(getattr(ex, "detail", ex))
            print(f"[crawl failed] {cand}: {crawl_err}", flush=True)
            if re.search(r"HTTP (?:Error )?(?:40\d|429|451|503)|bot", crawl_err, re.I):
                break   # site is blocking us: other variants will not help, only waste time
    real = [p for p in pages if not p.get("virtual")]

    # blocked, or a shop / product site without About / Contact pages: also look for the corporate site
    has_about_or_team = any(p["cat"] in ("about", "team") for p in real)
    has_contact_or_legal = any(p["cat"] in ("contact", "legal") for p in real)
    if not has_about_or_team or (host(url) != reg_domain(url) and not has_contact_or_legal):
        seen_real_keys = {nkey(p["url"]) for p in real}
        for cu in corporate_candidates(url):
            if state.left() <= 30 or nkey(cu) in seen_real_keys:
                break
            try:
                SESSION.get(cu, timeout=5)   # quick check: skip sub-domains that do not exist
            except Exception:
                continue
            try:
                probe, _ = timed_load(cu, "about", state, timeout=8)
                if probe and probe["chars"] > 500:
                    for cp in crawl(cu, state):
                        if cp.get("virtual") or nkey(cp["url"]) not in seen_real_keys:
                            if not cp.get("virtual"):
                                seen_real_keys.add(nkey(cp["url"]))
                            pages.append(cp)
                    real = [p for p in pages if not p.get("virtual")]
                    state.render_errors.add(f"Corporate site used: {cu}")
                    break
            except Exception:
                continue

    if not pages:
        return blocked_response(url, crawl_err or "No page could be read")
    crawl_time_over = state.left() <= 0
    awards, cert_sentences = get_awards_certs(pages)
    doc_cert, doc_ach, doc_coll = get_documents(pages)
    addr = get_addresses(pages)
    board, mgmt = get_people(pages)
    board = dedupe_people(board)
    board_keys = {person_key(b["name"]) for b in board}
    mgmt = dedupe_people(mgmt + get_legal_people(pages), exclude_keys=board_keys)

    hq = addr["headquarters"][:1]
    unlabeled = list(addr["unlabeled"])
    has_contact = any(p["cat"] == "contact" for p in real)
    branch = addr["branch"] + addr["headquarters"][1:]

    data = {
        "About Company": get_about(pages),
        "Vision & Mission": get_vision_mission(pages),
        "Support collateral": dedupe_docs(doc_coll),
        "Accomplishments Certificate": dedupe_certs(doc_cert + cert_sentences),
        "Awards list": none_if_empty(awards),
        "Achievements Document": dedupe_docs(doc_ach),
        "Registered Office Address": none_if_empty(addr["registered"]),
        "Corporate Headquarters Address": none_if_empty(hq),
        "Branch Office Address": none_if_empty(branch + [
            u for u in unlabeled
            if u.get("street") and u.get("city") and (u.get("other") or {}).get("postal_code")]),
        "Representative Office Address": none_if_empty(addr["representative"]),
        "Social Media links": none_if_empty(get_social(pages)),
        "Board Members": none_if_empty(board),
        "Management Team members": none_if_empty(mgmt),
    }
    free_filled = free_layers(url, data)

    # Only use unlabeled[0] as HQ guess when it has a real street + postal code on a dedicated contact page
    hq_now = data["Corporate Headquarters Address"]
    city_only = bool(hq_now) and all(
        "city level only" in (x.get("note") or "") or "Wikipedia infobox" in (x.get("note") or "") for x in hq_now)
    if (hq_now is None or city_only) and unlabeled and not addr["registered"] and has_contact:
        u0 = unlabeled[0]
        if u0.get("street") and (u0.get("other") or {}).get("postal_code"):
            guess = dict(u0)
            guess["note"] = "HQ inferred: first address found on the contact page (no 'headquarters' label)"
            data["Corporate Headquarters Address"] = [guess]
            data["Branch Office Address"] = none_if_empty(branch + [
                u for u in unlabeled[1:]
                if u.get("street") and u.get("city") and (u.get("other") or {}).get("postal_code")])
            free_filled = [k for k in free_filled if k != "Corporate Headquarters Address"]

    ctx_snippet = _site_context_snippet(pages)
    wiki_txt = wiki_about(url) or ""
    if wiki_txt:
        ctx_snippet += f"\n[WIKIPEDIA] {wiki_txt}"
    _VERIFY.text = " ".join(clean(p["soup"].get_text(" ")) for p in pages if not p.get("virtual"))[:400000] + " " + wiki_txt
    ai_filled, ai_err = ai_any(url, data, context_text=ctx_snippet)
    finalize_data(data)
    ai_filled = list(dict.fromkeys(free_filled + ai_filled))
    hints = []
    if crawl_time_over:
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
    n_docs = len({clean_doc_url(u) for p in pages for u in p["docs"]})
    if n_docs == 0 and not data.get("Support collateral") and not data.get("Achievements Document"):
        hints.append("No document links (pdf / doc / ppt / xls) were found on the crawled pages.")
    if ai_filled:
        hints.append("Filled from public sources (Wikidata / SEC / Wikipedia / AI models), not read from the site: "
                     + ", ".join(ai_filled))
    if ai_err:
        hints.append(ai_err)
    crawled_urls = list(dict.fromkeys(p["url"] for p in real))
    diagnostics = {
        "deep_mode": True,
        "javascript_site": state.js_site,
        "reader_site": state.reader_site,
        "expanded_snapshots": len(pages) - len(real),
        "document_links_found": n_docs,
        "pages": [{"url": p["url"], "type": p["cat"], "kind": p.get("kind", "page"),
                   "text_chars": p["chars"], "rendered": p["rendered"]} for p in pages],
        "home_links_sample": list(dict.fromkeys(
            u for _, u in pages[0]["links"] if allowed_host(u, pages[0]["url"])))[:40],
        "filled_by_web_search": ai_filled,
        "hints": hints,
    }
    return {"url": url, "pages_crawled": crawled_urls, "data": data, "diagnostics": diagnostics}