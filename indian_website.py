"""
Advanced Corporate Data Extractor API (FastAPI + BeautifulSoup)

Install : py -m pip install fastapi uvicorn requests beautifulsoup4 pydantic
Run     : py -m uvicorn app1:app --reload
Run - IP Address : http://192.168.23.152:8000/docs
Swagger : http://127.0.0.1:8000/docs
"""

import re
from urllib.parse import urljoin, urlparse
import requests
from bs4 import BeautifulSoup
from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel

app = FastAPI(
    title="Advanced Corporate Data Extractor API",
    description="Extracts deep corporate profile, multi-region addresses, team members, and awards into structured JSON."
)


HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
}

class CorporateDataResponse(BaseModel):
    url: str
    mode: str = "rule-based (advanced heuristics)"
    pages_crawled: list[str] = []
    data: dict


def fetch_page(url: str) -> BeautifulSoup | None:
    try:
        resp = requests.get(url, headers=HEADERS, timeout=12)
        if resp.status_code == 200:
            resp.encoding = "utf-8"
            return BeautifulSoup(resp.text, "html.parser")
    except Exception:
        pass
    return None


def extract_social_links(soup: BeautifulSoup, base_url: str) -> dict[str, str]:
    social_platforms = ["linkedin", "twitter", "x.com", "facebook", "instagram", "youtube", "github"]
    links = {}
    for a in soup.find_all("a", href=True):
        href = a["href"]
        for platform in social_platforms:
            if platform in href.lower() and platform not in links:
                full_link = urljoin(base_url, href)
                links[platform] = full_link
    return links


def find_target_subpages(soup: BeautifulSoup, base_url: str) -> dict[str, str]:
    subpages = {}
    keywords = {
        "about": ["about", "company", "who-we-are", "profile"],
        "contact": ["contact", "office", "locations", "reach-us"],
        "team": ["team", "leadership", "board", "management", "people", "founders"],
        "awards": ["award", "achievement", "recognition", "accomplishment", "milestones"]
    }
    
    for a in soup.find_all("a", href=True):
        text = a.get_text(strip=True).lower()
        href = a["href"].lower()
        
        for category, keys in keywords.items():
            if category not in subpages and any(k in text or k in href for k in keys):
                full_url = urljoin(base_url, a["href"])
                if urlparse(full_url).netloc == urlparse(base_url).netloc:
                    subpages[category] = full_url
                    
    return subpages


@app.get("/extract", response_model=CorporateDataResponse)
def extract_data(url: str = Query(..., description="Target company website URL")):
    main_soup = fetch_page(url)
    if not main_soup:
        raise HTTPException(status_code=502, detail="Failed to access the provided website URL.")
    
    crawled_pages = [url]
    subpages = find_target_subpages(main_soup, url)
    
    all_soups = [main_soup]
    for cat, link in subpages.items():
        page_soup = fetch_page(link)
        if page_soup:
            all_soups.append(page_soup)
            crawled_pages.append(link)

    # Dictionary containers for parsed data
    about_text = ""
    vision_mission = ""
    certificates = []
    awards = []
    addresses = []
    board_members = []
    management_team = []

    # 1. Extract About / Vision / Mission
    for s in all_soups:
        for p in s.find_all(["p", "div"]):
            text = p.get_text(strip=True)
            if not about_text and len(text) > 60 and any(w in text.lower() for w in ["software is our craft", "we build", "our mission", "company profile"]):
                about_text = text
            if "vision" in text.lower() or "mission" in text.lower():
                if len(text) < 250:
                    vision_mission += text + " "

    # 2. Extract Awards & Certifications
    for s in all_soups:
        for item in s.find_all(["li", "p", "div", "h4"]):
            text = item.get_text(strip=True)
            text_lower = text.lower()
            if any(c in text_lower for c in ["iso 27001", "iso 27018", "certified", "compliance"]):
                if {"title": text} not in certificates and len(text) < 120:
                    certificates.append({"title": text})
            if any(a in text_lower for a in ["award", "winner", "recognized", "honors", "best enterprise", "padma shri"]):
                if {"title": text} not in awards and len(text) < 180:
                    awards.append({"title": text})

    # 3. Extract Addresses (using regex patterns for postal codes / country matches)
    for s in all_soups:
        for tag in s.find_all(["address", "div", "p", "li"]):
            text = tag.get_text(separator=", ", strip=True)
            if any(k in text for k in ["India", "USA", "UK", "District", "Road", "Floor", "Suite", "Tower"]) and 15 < len(text) < 250:
                clean_addr = re.sub(r'\s+', ' ', text)
                if clean_addr not in addresses:
                    addresses.append(clean_addr)

    # 4. Extract Team & Board Members (Heuristic keyword scan)
    for s in all_soups:
        for heading in s.find_all(["h3", "h4", "h5", "strong"]):
            name_candidate = heading.get_text(strip=True)
            parent_text = heading.find_parent().get_text(strip=True).lower()
            if any(role in parent_text for role in ["director", "ceo", "founder", "board", "president", "chief"]):
                if len(name_candidate.split()) in [2, 3] and name_candidate not in management_team:
                    management_team.append(name_candidate)

    # Social links
    social_links = extract_social_links(main_soup, url)

    response_data = {
        "url": url,
        "mode": "rule-based (advanced heuristics)",
        "pages_crawled": crawled_pages,
        "data": {
            "About Company": about_text if about_text else None,
            "Vision & Mission": vision_mission.strip() if vision_mission else None,
            "Support collateral": None,
            "Accomplishments Certificate": certificates if certificates else None,
            "Awards list": awards if awards else None,
            "Achievements Document": None,
            "Registered Office Address": addresses[0] if addresses else None,
            "Corporate Headquarters Address": addresses[1] if len(addresses) > 1 else None,
            "Branch Office Address": addresses[2:] if len(addresses) > 2 else None,
            "Representative Office Address": None,
            "Social Media links": social_links if social_links else None,
            "Board Members": list(set(board_members)) if board_members else None,
            "Management Team members": list(set(management_team)) if management_team else None
        }
    }
    return response_data