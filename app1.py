import atexit
import difflib
import json
import queue
import re
import subprocess
import sys
import tempfile
import threading
from urllib.parse import unquote, urljoin, urlparse

import requests
from bs4 import BeautifulSoup, Comment
from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel

app = FastAPI(
    title="Advanced Corporate Data Extractor API",
    description="Returns corporate profile, addresses, team members and awards as JSON (any country).",
)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}
SESSION = requests.Session()
SESSION.headers.update(HEADERS)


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

CATEGORIES = {
    "about": ["about", "company", "who-we-are", "who we are", "our-story", "profile", "über uns", "ueber-uns",
              "unternehmen", "qui-sommes-nous", "quienes-somos", "chi-siamo", "sobre-nos", "empresa",
              "vision", "mission", "values", "history", "overview", "purpose"],
    "contact": ["contact", "office", "location", "reach-us", "find-us", "get-in-touch", "kontakt", "standort",
                "contacto", "contatto", "nous-contacter"],
    "team": ["team", "leadership", "board", "management", "people", "founder", "directors", "executive",
             "vorstand", "geschaeftsfuehrung", "geschäftsführung", "equipo", "equipe", "direzione"],
    "awards": ["award", "achievement", "recognition", "accomplishment", "milestone", "certificat",
               "accredit", "auszeichnung"],
    "legal": ["impressum", "imprint", "legal-notice", "legal notice", "legal", "terms", "rechtliches",
              "mentions-legales", "aviso-legal"],
    "downloads": ["download", "brochure", "catalog", "catalogue", "resource", "publication", "literature",
                  "datasheet", "collateral", "media-kit", "leaflet", "factsheet", "prospekt", "katalog"],
}
COMMON_PATHS = {  # paths to try when no link is found
    "about": ["/about", "/about-us", "/company", "/who-we-are", "/our-story"],
    "contact": ["/contact", "/contact-us", "/contacts", "/locations", "/offices"],
    "team": ["/leadership", "/team", "/management", "/our-team", "/board-of-directors"],
    "awards": ["/awards", "/recognition", "/achievements"],
    "legal": ["/impressum", "/imprint", "/legal", "/legal-notice", "/terms"],
    "downloads": ["/downloads", "/download", "/resources", "/brochures", "/catalogue", "/catalog", "/publications"],
}
NEG_PATH = re.compile(
    r"(?<![a-z])(?:news|blog|press|case-?stud\w*|customers?|events?|webinars?|articles?|releases?|podcasts?|careers?|jobs?)(?![a-z])")
NOISE = re.compile(r"testimonial|quote|review|customer|client|blog|news|press", re.I)
DOC_EXT = (".pdf", ".doc", ".docx", ".ppt", ".pptx", ".xls", ".xlsx")

AWARD_RE = re.compile(
    r"\b(?:awards?|awarded|winner|won|wins?|honou?rs?)\b|"
    r"\b(?:named|recogni[sz]ed|ranked|rated)\b.{0,80}\b(?:best|top|leader|leading|one of|winner|No\.? ?1)\b", re.I)
CERT_RE = re.compile(r"\bISO(?:/IEC)?\s*\d{4,5}|\bSOC ?[123]\b|\bcertified\b|\bcertification\b|\baccredit|\bGDPR\b|\bHIPAA\b", re.I)
CERT_DOC = re.compile(r"certificat|\biso\b|accredit|licen", re.I)
ACH_DOC = re.compile(r"award|achievement|recognition|milestone", re.I)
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


# =====================================================================
#  Helpers + crawling
# =====================================================================
def clean(text):
    text = " ".join((text or "").split())
    return re.sub(r"\s+([.,;:!?])", r"\1", text)  # fixes the "areISO" / "word ." spacing bug


def host(url):
    return urlparse(url).netloc.lower().removeprefix("www.")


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
        docs.setdefault(urljoin(final, m.group(0)), "")  # bytes -> encoding auto-detected (Japanese, German, etc. OK)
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
    for t in soup(["script", "style", "noscript", "svg"]):
        t.decompose()
    return {"url": final, "cat": cat, "soup": soup, "jsonld": jsonld, "links": links, "docs": docs,
            "chars": len(clean(soup.get_text(" "))), "rendered": False}


# Pages that need a real browser are detected automatically (no manual flag).
BLOCK_CODES = (401, 403, 406, 429, 451, 503)
JS_SHELL = re.compile(
    r'id="(?:root|app|__next|__nuxt)"|<app-root|ng-version|data-reactroot|__NEXT_DATA__|__NUXT__', re.I)

# Long-lived worker: launches Chromium once, then loads every requested URL in a new tab.
# It reads one JSON line per URL from stdin and writes one JSON line per result to stdout.
WORKER_SCRIPT = """
import sys, json
from playwright.sync_api import sync_playwright
ua = sys.argv[1]


def send(obj):
    sys.stdout.write(json.dumps(obj) + chr(10))
    sys.stdout.flush()


with sync_playwright() as pw:
    browser = pw.chromium.launch(headless=True)
    context = browser.new_context(user_agent=ua)
    send({"ready": True})
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        url = json.loads(line)["url"]
        page = None
        try:
            page = context.new_page()
            resp = page.goto(url, wait_until="domcontentloaded", timeout=30000)
            status = resp.status if resp else 200
            if status >= 400:
                send({"status": status})
            else:
                try:
                    page.wait_for_load_state("networkidle", timeout=10000)
                except Exception:
                    pass
                page.wait_for_timeout(1500)
                try:
                    page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                    page.wait_for_timeout(1000)
                    page.evaluate("window.scrollTo(0, 0)")
                except Exception:
                    pass
                send({"html": page.content(), "url": page.url, "status": status})
        except Exception as e:
            send({"error": str(e)[:200]})
        finally:
            if page:
                try:
                    page.close()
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
        return err.strip()[-200:] or "browser failed to start"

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

    def fetch(self, url):
        """Returns (html, final_url, error)."""
        with self.lock:
            if self.start_error:
                return None, None, self.start_error
            if self.proc is None or self.proc.poll() is not None:
                err = self._start()
                if err:
                    self.start_error = err
                    return None, None, err
            try:
                self.proc.stdin.write((json.dumps({"url": url}) + "\n").encode("ascii"))
                self.proc.stdin.flush()
            except Exception as e:
                self.stop()
                return None, None, f"browser crashed: {e}"
            resp = self._read(90)
            if resp is None:
                self.stop()
                return None, None, "browser timed out or crashed"
            if resp.get("error"):
                return None, None, resp["error"]
            if resp.get("status", 200) >= 400:
                return None, None, f"HTTP {resp['status']}"
            if not resp.get("html"):
                return None, None, "empty response from browser"
            return resp["html"], resp.get("url", url), None


BROWSER = BrowserWorker()
atexit.register(BROWSER.stop)


class CrawlState:
    """Per-request state. js_site becomes True when the homepage needed a real browser,
    and then every other page of that site is loaded with the browser directly."""

    def __init__(self):
        self.js_site = False
        self.render_errors = set()


def looks_js_rendered(page, raw_html):
    """True when the plain HTML looks like an empty JavaScript shell."""
    if page["chars"] < 300 or len(page["links"]) < 3:
        return True
    return bool(JS_SHELL.search(raw_html)) and page["chars"] < 1500


def browser_page(url, cat, state):
    html, final, err = BROWSER.fetch(url)
    if html:
        page = build_page(html.encode("utf-8"), final, cat)
        page["rendered"] = True
        return page, None
    if err and err == BROWSER.start_error:
        state.render_errors.add(err)  # setup problem (Playwright / Chromium missing)
    return None, err


def load_page(url, cat, state, timeout=12):
    if state.js_site:  # JavaScript site: use the browser directly
        page, err = browser_page(url, cat, state)
        if page or (err and err.startswith("HTTP ")):
            return page, err
    try:
        r = SESSION.get(url, timeout=timeout)
        r.raise_for_status()
    except requests.RequestException as e:
        code = e.response.status_code if getattr(e, "response", None) is not None else None
        # 404 = page does not exist. Use the browser only when the site blocks plain requests.
        if code in BLOCK_CODES:
            page, _ = browser_page(url, cat, state)
            if page:
                if cat == "home":
                    state.js_site = True
                return page, None
        return None, str(e)
    page = build_page(r.content, r.url, cat)
    if looks_js_rendered(page, r.text):  # little text / few links = JavaScript site
        rendered, _ = browser_page(r.url, cat, state)
        if rendered and (rendered["chars"] > page["chars"] or len(rendered["links"]) > len(page["links"])):
            if cat == "home":
                state.js_site = True
            return rendered, None
    return page, None


def sitemap_urls(base, limit=3000):
    """Reads sitemap.xml (also the ones listed in robots.txt) and collects all page URLs."""
    queue, seen, urls = [base + "/sitemap.xml"], set(), []
    try:
        rb = SESSION.get(base + "/robots.txt", timeout=6)
        if rb.ok:
            queue = re.findall(r"(?im)^sitemap:\s*(\S+)", rb.text) + queue
    except requests.RequestException:
        pass
    while queue and len(seen) < 4 and len(urls) < limit:
        sm = queue.pop(0)
        if sm in seen:
            continue
        seen.add(sm)
        try:
            r = SESSION.get(sm, timeout=8)
            if not r.ok:
                continue
        except requests.RequestException:
            continue
        for loc in re.findall(r"<loc>\s*(.*?)\s*</loc>", r.text, re.S):
            low = loc.lower().split("?")[0]
            if low.endswith(".gz"):
                continue
            (queue if low.endswith(".xml") else urls).append(loc)
    return urls[:limit]


def find_target_subpages(links, base_url, per_cat=2):
    scored = {}
    for text, url in links:
        pu = urlparse(url)
        path = pu.path.lower() + " " + pu.fragment.lower()
        if host(url) != host(base_url) or (pu.path in ("", "/") and not pu.fragment) \
                or url.lower().split("?")[0].endswith(DOC_EXT):
            continue
        if NEG_PATH.search(path):
            continue
        hay = path + " " + text.lower()
        best, best_score = None, 0
        for cat, keys in CATEGORIES.items():
            sc = sum(1 for k in keys if k in hay)
            if sc > best_score:
                best, best_score = cat, sc
        if best:
            d = scored.setdefault(best, {})
            d[url] = max(d.get(url, 0), best_score)
    first, rest = [], []
    for cat, d in scored.items():
        ranked = sorted(d.items(), key=lambda x: (-x[1], urlparse(x[0]).path.count("/"), len(x[0])))[:per_cat]
        first.append((cat, ranked[0][0]))
        rest += [(cat, u) for u, _ in ranked[1:]]
    return first + rest  # one page per category first, then the rest


def crawl(url, state):
    home, err = load_page(url, "home", state)
    if not home:
        raise HTTPException(status_code=502, detail=f"Could not open the website: {err}")
    pages, seen = [home], {home["url"].rstrip("/")}
    base = f"{urlparse(home['url']).scheme}://{urlparse(home['url']).netloc}"
    extra = [("", u) for u in sitemap_urls(base)]  # also finds pages that are not in the menu
    for cat, link in find_target_subpages(home["links"] + extra, home["url"]):
        if link.rstrip("/") in seen:
            continue
        seen.add(link.rstrip("/"))
        p, _ = load_page(link, cat, state)
        if p:
            pages.append(p)
    # 2nd level: links inside About / Team pages (About > Vision & Values, About > Management)
    links2 = [l for p in pages[1:] for l in p["links"]]
    for cat, link in find_target_subpages(links2, home["url"], per_cat=3):
        if link.rstrip("/") in seen:
            continue
        seen.add(link.rstrip("/"))
        p2, _ = load_page(link, cat, state)
        if p2:
            pages.append(p2)
    # For categories not found through links, try the common paths
    have = {p["cat"] for p in pages}
    for cat, paths in COMMON_PATHS.items():
        if cat in have:
            continue
        for path in paths:
            p, _ = load_page(base + path, cat, state, timeout=8)
            if p and urlparse(p["url"]).path not in ("", "/") and p["url"].rstrip("/") not in seen:
                seen.add(p["url"].rstrip("/"))
                pages.append(p)
                break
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


VM_TITLE = re.compile(
    r"^(?:our\s+|the\s+|company\s+|core\s+)?(?:vision|mission|values?)"
    r"(?:\s*(?:&|and|,|/)\s*(?:our\s+)?(?:vision|mission|values?))*\s*:?$", re.I)


def text_after_title(strings, i):
    """Takes the paragraph after the title (or a short list: Safety; Integrity...)."""
    j = i + 1
    if j < len(strings) and len(strings[j][1]) >= 40:  # paragraph
        parts = [strings[j][1]]
        if j + 1 < len(strings) and len(strings[j + 1][1]) >= 40 and strings[j + 1][0].parent.name not in H_TAGS \
                and not VM_TITLE.match(strings[j + 1][1]):
            parts.append(strings[j + 1][1])
        return " ".join(parts)[:600]
    items = []  # list (Safety, Integrity...)
    while j < len(strings) and len(items) < 8:
        node, t = strings[j]
        if node.parent.name in H_TAGS or VM_TITLE.match(t) or len(t) >= 60 or len(t) < 3:
            break
        items.append(t)
        j += 1
    return "; ".join(items) if len(items) >= 2 else None


def get_vision_mission(pages):
    out = {}
    order = ["vision", "mission", "values"]
    for p in pages:
        strings = [(n, clean(str(n))) for n in p["soup"].find_all(string=True)
                   if not isinstance(n, Comment) and clean(str(n)) and not n.find_parent(["nav", "header", "footer", "a", "button"])]
        for i, (node, t) in enumerate(strings):
            if len(t) > 30 or not VM_TITLE.match(t):
                continue
            words = {w.lower().rstrip("s") + ("s" if w.lower().startswith("value") else "") for w in re.findall(r"vision|mission|values?", t, re.I)}
            words = {"values" if w.startswith("value") else w for w in words}
            key = "_and_".join(w for w in order if w in words)
            if not key or key in out:
                continue
            txt = text_after_title(strings, i)
            if txt:
                out[key] = txt
    text = clean(" ".join(clean(str(n)) for n in pages[0]["soup"].find_all(string=True))) if False else ""
    for p in pages:  # inline sentences like "Mission- Our aim is ..." / "Our vision is ..."
        text = clean(p["soup"].get_text(" "))
        for key in ("vision", "mission"):
            if not any(key in k for k in out):
                m = re.search(rf"\b(?:our\s+)?{key}\s*(?:is|:|-|–)\s*(.{{20,300}}?[.!])", text, re.I)
                if m:
                    out[key] = m.group(1).strip()
    return out or None


def get_awards_certs(pages):
    awards, certs = [], []
    for p in pages:
        if p["cat"] not in ("about", "awards"):
            continue
        for el in leaf_blocks(p["soup"], ["li", "p", "h3", "h4", "h5", "td"]):
            for sent in re.split(r"(?<=[.!?])\s+", clean(el.get_text(" "))):
                if not 15 < len(sent) < 250:
                    continue
                bucket = certs if CERT_RE.search(sent) else awards if AWARD_RE.search(sent) else None
                if bucket is not None and {"title": sent} not in bucket:
                    bucket.append({"title": sent})
    for p in pages:  # awards shown as images: use the alt text
        if p["cat"] != "awards":
            continue
        for img in p["soup"].find_all("img", alt=True):
            alt = clean(img["alt"])
            if not 6 <= len(alt) <= 120 or img.find_parent(["nav", "header", "footer"]):
                continue
            if re.fullmatch(r"(?i)(?:company |site )?(?:logo|image|icon|banner|photo|picture|badge)s?", alt) or \
                    (re.search(r"\blogo\b", alt, re.I) and not AWARD_RE.search(alt)):
                continue
            if alt not in [a["title"] for a in awards]:
                awards.append({"title": alt, "source": "image alt text"})
    return awards[:30], certs[:30]


LEGAL_DOC = re.compile(r"privacy|terms|cookie|policy|conditions|imprint|disclaimer|gdpr|datenschutz", re.I)


def get_documents(pages):
    cert, ach, coll, seen = [], [], [], set()
    for p in pages:
        for u, title in p["docs"].items():
            if u in seen:
                continue
            seen.add(u)
            d = {"title": title or unquote(u.split("?")[0].rsplit("/", 1)[-1]), "url": u}
            blob = d["title"] + " " + u
            if CERT_DOC.search(blob):
                cert.append(d)
            elif ACH_DOC.search(blob):
                ach.append(d)
            elif COLL_DOC.search(blob) or not LEGAL_DOC.search(blob):  # brochure, profile, price list ...
                coll.append(d)
    return cert, ach, coll


def label_of(*texts):
    blob = " ".join(t for t in texts if t)
    return next((k for k, rx in LABELS if rx.search(blob)), None)


def looks_like_address(t):
    if not 20 <= len(t) <= 300:
        return False
    strong, street = bool(POSTAL_RE.search(t)), bool(STREET_RE.search(t))
    pobox = bool(POBOX_RE.search(t)) and "," in t
    # postal-style number + country name at the end also counts (e.g. "No. 5, Anna Salai, Chennai - 600002, India")
    country = t.count(",") >= 2 and bool(re.search(r"\d", t)) and not re.search(r"©|copyright|all rights", t, re.I) \
        and place_known([x.strip() for x in t.split(",") if x.strip()])
    return pobox or (strong and (street or "," in t)) or (bool(NUM_ZIP.search(t)) and street and "," in t) or bool(country)


# =====================================================================
#  Address + contact helpers (office name, country, phones, emails ...)
# =====================================================================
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


LABEL_ONLY = re.compile(r"^(?:t|f|m|p|e|w|web|website|www|tel|telephone|phone|fax|mobile|mob|cell|call|e-?mail|toll[\s-]?free)\s*[:.\-–]?$", re.I)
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
    "GB": "london,manchester,birmingham,edinburgh,glasgow,leeds,bristol,liverpool",
    "US": "new york,houston,chicago,san francisco,los angeles,dallas,boston,seattle,atlanta,austin,san jose,denver,miami",
    "DE": "berlin,munich,hamburg,frankfurt,cologne,stuttgart", "FR": "paris,lyon,marseille",
    "NL": "amsterdam,rotterdam,the hague", "ES": "madrid,barcelona", "IT": "milan,rome", "CH": "zurich,geneva",
    "JP": "tokyo,osaka", "CN": "beijing,shanghai,shenzhen,guangzhou", "HK": "hong kong",
    "AU": "sydney,melbourne,brisbane,perth", "CA": "toronto,vancouver,montreal,calgary", "NG": "lagos,abuja",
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
    parts = [x for x in parts if x and not LABEL_ONLY.match(x)]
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
        if it["postal"]:
            other.setdefault("postal_code", it["postal"])
        if it["state"]:
            other.setdefault("state", it["state"])
            state_seen = True
        if not it["text"]:
            continue
        if not state_seen and _k(it["text"]) in REGION_COUNTRY:  # skip at most one state name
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


def get_addresses(pages):
    entries, keys = [], []

    def add(label, text, parts=None, phones=None, emails=None):
        phones, emails = phones or [], emails or []
        info = analyze_address(text)
        k = re.sub(r"\W+", "", info["address"].lower())
        if not k:
            return
        idx = next((i for i, x in enumerate(keys) if k in x or x in k or k[:24] == x[:24]), None)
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
        entries.append({
            "address": info["address"],
            "street": info["street"],
            "city": info["city"],
            "country": country_name(iso),
            "other": other or None,
            "phones": phones,
            "emails": list(emails),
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
        # 2) HTML blocks: full scan on the contact page, only footer / <address> on other pages
        for el in p["soup"].find_all(["address", "li", "div", "p", "td"]):
            if el.find(["li", "div", "ul", "address", "table"]) or (el.name == "p" and el.find_parent("li")):
                continue
            if p["cat"] not in ("contact", "legal") and not (el.name == "address" or el.find_parent("footer")):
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

    out = {"registered": [], "headquarters": [], "representative": [], "branch": [], "unlabeled": []}
    for e in entries:
        out[e.pop("_type")].append(e)
    return out


def get_people(pages):
    board, mgmt, seen = [], [], set()
    for p in pages:
        if p["cat"] not in ("team", "about"):
            continue
        on_board_page = bool(re.search(r"board|director|governance|aufsichtsrat", urlparse(p["url"]).path.lower()))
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
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    state = CrawlState()
    pages = crawl(url, state)

    awards, cert_sentences = get_awards_certs(pages)
    doc_cert, doc_ach, doc_coll = get_documents(pages)
    addr = get_addresses(pages)
    board, mgmt = get_people(pages)
    known = {m["name"] for m in board + mgmt}
    mgmt += [m for m in get_legal_people(pages) if m["name"] not in known]

    hq = addr["headquarters"][:1]
    unlabeled = list(addr["unlabeled"])
    if not hq and len(unlabeled) == 1:  # if there is only one address, treat it as the HQ
        hq = [unlabeled.pop(0)]
    branch = addr["branch"] + addr["headquarters"][1:] + unlabeled

    data = {
        "About Company": get_about(pages),
        "Vision & Mission": get_vision_mission(pages),
        "Support collateral": none_if_empty(doc_coll),
        "Accomplishments Certificate": none_if_empty(doc_cert + cert_sentences),
        "Awards list": none_if_empty(awards),
        "Achievements Document": none_if_empty(doc_ach),
        "Registered Office Address": none_if_empty(addr["registered"]),
        "Corporate Headquarters Address": none_if_empty(hq),
        "Branch Office Address": none_if_empty(branch),
        "Representative Office Address": none_if_empty(addr["representative"]),
        "Social Media links": none_if_empty(get_social(pages)),
        "Board Members": none_if_empty(board),
        "Management Team members": none_if_empty(mgmt),
    }

    hints = []
    if len(pages) == 1:
        hints.append("Only the homepage was crawled. No About / Contact links were found.")
    if state.render_errors:
        hints.append("This site needs a real browser but it could not start: " + " | ".join(state.render_errors))
    elif any(p["chars"] < 300 for p in pages):
        hints.append("Very little text on some pages even after browser rendering: the site may be blocking bots, "
                     "or the content loads only after a click / login.")
    if all(v is None for v in data.values()):
        hints.append("All fields are null: the site may be bot-protected, or the content may be in another language.")
    n_docs = len({u for p in pages for u in p["docs"]})
    if n_docs == 0:
        hints.append("No document links (pdf / doc / ppt / xls) were found on the crawled pages, so "
                     "'Support collateral', 'Accomplishments Certificate' and 'Achievements Document' are empty.")
    diagnostics = {
        "javascript_site": state.js_site,
        "document_links_found": n_docs,
        "pages": [{"url": p["url"], "type": p["cat"], "text_chars": p["chars"], "rendered": p["rendered"]} for p in pages],
        "hints": hints,
    }
    return {"url": url, "pages_crawled": [p["url"] for p in pages], "data": data, "diagnostics": diagnostics}