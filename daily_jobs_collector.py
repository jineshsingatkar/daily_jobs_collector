#!/usr/bin/env python3
"""
daily_jobs_collector.py

Automates a daily 09:00 IST job search pipeline for entry-level roles:
- Cloud Engineer, Cloud Administration, Cloud Developer, Cloud Support
- Junior Linux Administrator, Linux Support Technician, Linux Developer
- Python Developer, Java Developer, DevOps Engineer

Sources by mode:
1. Aggregator-only (fast/safe): Remotive, Arbeitnow, RemoteOK (public APIs)
2. Aggregator + Light scraping: adds Naukri + Internshala (best-effort static HTML parsing)
3. Full mode: adds LinkedIn via Playwright automation with login (may violate ToS; use responsibly)

Outputs:
- Unified CSV: today_jobs.csv
- HTML summary: today_jobs.html
- Email report: via SendGrid (if SENDGRID_API_KEY) else Gmail SMTP (SMTP_USER/SMTP_PASS)

Environment variables:
- MANTIKS_KEY (optional; not used by default, placeholder for easy extension)
- SENDGRID_API_KEY (optional)
- SMTP_USER, SMTP_PASS (optional, used if no SENDGRID_API_KEY)
- REPORT_TO (optional; comma-separated recipients, defaults to SMTP_USER if present)
- LINKEDIN_USER, LINKEDIN_PASS (required for MODE=3)
- MODE ("1", "2", or "3"; default "1")

Notes:
- Uses IST (UTC+05:30) and filters postings from the last 24 hours.
- Respects site ToS; adds throttling and conservative parsing.
- LinkedIn scraping/automation can violate LinkedIn ToS—use with permission and at your own risk.
- Designed to be easily extended with more sources.

Requirements (pip):
- requests, beautifulsoup4, playwright, python-dotenv
- Playwright browsers: run once: `playwright install`
"""

from __future__ import annotations

import base64
import csv
import json
import os
import re
import sys
import time
import traceback
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Set, Tuple
from urllib.parse import quote_plus

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv

# For MODE=3 only (import lazily)
try:
    from playwright.sync_api import sync_playwright  # type: ignore
except Exception:
    sync_playwright = None  # Will validate at runtime for MODE=3

# -------------------------------
# Constants and configuration
# -------------------------------

IST = timezone(timedelta(hours=5, minutes=30))

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/119.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "Accept": "text/html,application/json;q=0.9,*/*;q=0.8",
    "Connection": "keep-alive",
}

KEYWORDS = [
    "Cloud Engineer",
    "Cloud Administrator",
    "Cloud Developer",
    "Cloud Support",
    "Junior Linux Administrator",
    "Linux Support Technician",
    "Linux Developer",
    "Python Developer",
    "Java Developer",
    "DevOps Engineer",
    "SRE",
]

INDIAN_LOCATIONS = [
    "Bengaluru", "Bangalore", "Hyderabad", "Pune", "Mumbai", "Navi Mumbai", "Thane",
    "Delhi", "New Delhi", "NCR", "Noida", "Gurgaon", "Gurugram", "Chennai", "Kolkata",
    "Ahmedabad", "Surat", "Jaipur", "Indore", "Kochi", "Coimbatore", "Nagpur", "Remote",
    "India", "Work From Home",
]

SKILL_HINTS = [
    # Cloud
    "AWS", "Azure", "GCP", "Google Cloud", "CloudFormation", "Terraform", "Ansible",
    "Kubernetes", "K8s", "Docker", "EKS", "AKS", "GKE",
    # Linux / DevOps
    "Linux", "Bash", "Shell", "CI/CD", "Jenkins", "GitLab", "GitHub Actions", "Prometheus", "Grafana",
    # Backend
    "Python", "Java", "Go", "Node.js", "Flask", "Django", "Spring", "REST", "Microservices",
    # Databases
    "MySQL", "PostgreSQL", "MongoDB", "Redis",
    # Cloud ops
    "Monitoring", "Logging", "ELK", "OpenSearch",
    # Others
    "Networking", "TCP/IP", "DNS", "SLA", "SLO",
]

CSV_FILENAME = "today_jobs.csv"
HTML_FILENAME = "today_jobs.html"


# -------------------------------
# Data model
# -------------------------------

@dataclass
class JobPosting:
    source: str
    title: str
    company: str
    company_type: str
    location: str
    key_skills: str
    apply_url: str
    date_posted_ist: Optional[datetime]
    posted_text: str
    summary: str
    salary_benefits: str
    contact: str

    def dedupe_key(self) -> str:
        return normalize_text(f"{self.title}|{self.company}|{self.location}")


# -------------------------------
# Utility functions
# -------------------------------

def now_ist() -> datetime:
    return datetime.now(tz=IST)


def is_recent(posted: Optional[datetime], threshold_hours: int = 24) -> bool:
    if not posted:
        return False
    return (now_ist() - posted) <= timedelta(hours=threshold_hours)


def derive_company_type(company_name: str) -> str:
    name = company_name.lower()
    # Simple heuristic; adjust as needed
    if any(k in name for k in ["labs", "ventures", "start-up", "startup", "studios"]):
        return "Startup"
    if any(k in name for k in ["pvt", "private", "ltd", "llp", "inc", "corp", "limited"]):
        return "Private/MNC"
    if any(k in name for k in ["technologies", "systems", "solutions", "services"]):
        return "Private/MNC"
    return "Unknown"


def clean_salary(text: str) -> str:
    text = text.replace("\n", " ").strip()
    m = re.findall(r"(\d[\d,\.]*(?:\s*(?:LPA|PA|per\s+annum|CTC|INR|USD|₹|\$)))", text, re.I)
    return ", ".join(m) if m else text[:160]


def extract_contact(text: str) -> str:
    # email, phone (basic)
    emails = re.findall(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", text)
    phones = re.findall(r"(?:\+?\d{1,3}[\s-]?)?(?:\d{10})", re.sub(r"[^\d\+]", "", text))
    parts = []
    if emails:
        parts.append(f"Emails: {', '.join(sorted(set(emails)))}")
    if phones:
        parts.append(f"Phones: {', '.join(sorted(set(phones)))}")
    return " | ".join(parts)


def normalize_text(s: str) -> str:
    return re.sub(r"\s+", " ", s.strip().lower())


def extract_skills(text: str) -> str:
    text_low = " " + normalize_text(text) + " "
    found = []
    for k in SKILL_HINTS:
        pattern = r"\b" + re.escape(k.lower()) + r"\b"
        if re.search(pattern, text_low):
            found.append(k)
    # Unique preserve order
    seen: Set[str] = set()
    ordered = []
    for x in found:
        if x.lower() not in seen:
            seen.add(x.lower())
            ordered.append(x)
    return ", ".join(ordered)


def parse_relative_text_to_ist(text: str) -> Optional[datetime]:
    """
    Converts strings like 'Just posted', '1 day ago', '23 hours ago', 'Yesterday' to IST datetime.
    Returns None if cannot parse.
    """
    t = text.strip().lower()
    now = now_ist()

    if not t:
        return None

    if "just" in t or "today" in t:
        return now

    if "yesterday" in t:
        return now - timedelta(days=1)

    # e.g., 'posted 3 hours ago', '2 days ago', '1 hour ago'
    m = re.search(r"(\d+)\s*(hour|hours|hr|hrs|day|days|minute|minutes|min|mins)\s*ago", t)
    if m:
        num = int(m.group(1))
        unit = m.group(2)
        if unit.startswith("hour") or unit.startswith("hr"):
            return now - timedelta(hours=num)
        if unit.startswith("day"):
            return now - timedelta(days=num)
        if unit.startswith("min"):
            return now - timedelta(minutes=num)

    # dd MMM yyyy or yyyy-mm-dd
    # Attempt to parse common absolute dates (assumed local)
    for fmt in ("%d %b %Y", "%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%b %d, %Y"):
        try:
            dt = datetime.strptime(text.strip(), fmt)
            return dt.replace(tzinfo=IST)
        except Exception:
            pass

    return None


def parse_date_flexible_to_ist(value: object) -> Optional[datetime]:
    """
    Accepts epoch seconds (int/float) or ISO8601 strings (with optional Z),
    or human relative strings handled by parse_relative_text_to_ist.
    Returns IST datetime or None.
    """
    try:
        if value is None:
            return None
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(float(value), tz=timezone.utc).astimezone(IST)
        if isinstance(value, str):
            v = value.strip()
            # Try ISO8601
            try:
                return datetime.fromisoformat(v.replace("Z", "+00:00")).astimezone(IST)
            except Exception:
                pass
            # Try relative/date text
            return parse_relative_text_to_ist(v)
    except Exception:
        return None
    return None


def looks_like_indian_location(loc: str) -> bool:
    if not loc:
        return False
    l = loc.lower()
    return any(city.lower() in l for city in INDIAN_LOCATIONS)


def is_remote_location_string(loc: str) -> bool:
    if not loc:
        return False
    s = loc.lower()
    return any(k in s for k in ["remote", "anywhere", "worldwide", "work from home", "wfh", "global"])


def throttle(seconds: float = 1.0) -> None:
    time.sleep(seconds)


# -------------------------------
# Aggregator sources (public APIs)
# -------------------------------

def aggregator_remotive(keywords: List[str]) -> List[JobPosting]:
    """
    Remotive public API: https://remotive.com/api/remote-jobs
    Note: skewed to remote roles; we filter to India or remote explicitly later.
    """
    results: List[JobPosting] = []
    try:
        url = "https://remotive.com/api/remote-jobs"
        resp = requests.get(url, headers=HEADERS, timeout=20)
        resp.raise_for_status()
        data = resp.json()
        jobs = data.get("jobs", [])
        for j in jobs:
            title = j.get("title") or ""
            if not any(k.lower() in title.lower() for k in keywords):
                continue

            company = j.get("company_name") or ""
            location = j.get("candidate_required_location") or j.get("job_type") or "Remote"
            desc = j.get("description") or ""
            date_str = j.get("publication_date")  # e.g. '2023-10-12T13:00:00'
            posted_dt = None
            if date_str:
                try:
                    # Remotive dates are UTC ISO8601
                    dt = datetime.fromisoformat(date_str.replace("Z", "+00:00"))
                    posted_dt = dt.astimezone(IST)
                except Exception:
                    posted_dt = None

            posting = JobPosting(
                source="Remotive",
                title=title.strip(),
                company=company.strip(),
                company_type=derive_company_type(company or ""),
                location=location.strip(),
                key_skills=extract_skills(title + " " + desc),
                apply_url=j.get("url") or "",
                date_posted_ist=posted_dt,
                posted_text=date_str or "",
                summary=BeautifulSoup(desc, "html.parser").get_text(" ", strip=True)[:600],
                salary_benefits=(j.get("salary") or ""),
                contact=extract_contact(desc),
            )
            results.append(posting)
    except Exception as e:
        print(f"[WARN] Remotive fetch failed: {e}", file=sys.stderr)
    return results


def aggregator_remoteok(keywords: List[str]) -> List[JobPosting]:
    """
    RemoteOK JSON: https://remoteok.com/api
    """
    results: List[JobPosting] = []
    try:
        url = "https://remoteok.com/api"
        resp = requests.get(url, headers=HEADERS, timeout=20)
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, list):
            # First element often metadata
            jobs = [x for x in data if isinstance(x, dict) and x.get("position")]
        else:
            jobs = []
        for j in jobs:
            title = (j.get("position") or j.get("title") or "").strip()
            if not any(k.lower() in title.lower() for k in keywords):
                continue
            company = (j.get("company") or "").strip()
            location = (j.get("location") or "Remote").strip()
            url_apply = j.get("url") or j.get("apply_url") or j.get("slug") or ""
            desc = j.get("description") or ""
            date_str = j.get("date") or j.get("epoch")
            posted_dt = None
            try:
                if isinstance(j.get("epoch"), (int, float)):
                    posted_dt = datetime.fromtimestamp(float(j["epoch"]), tz=timezone.utc).astimezone(IST)
                elif date_str:
                    posted_dt = datetime.fromisoformat(date_str.replace("Z", "+00:00")).astimezone(IST)
            except Exception:
                posted_dt = None
            posting = JobPosting(
                source="RemoteOK",
                title=title,
                company=company,
                company_type=derive_company_type(company),
                location=location,
                key_skills=extract_skills(title + " " + desc),
                apply_url=(f"https://remoteok.com{url_apply}" if url_apply and url_apply.startswith("/") else url_apply),
                date_posted_ist=posted_dt,
                posted_text=str(date_str or ""),
                summary=BeautifulSoup(desc, "html.parser").get_text(" ", strip=True)[:600],
                salary_benefits=(j.get("salary") or ""),
                contact=extract_contact(desc),
            )
            results.append(posting)
    except Exception as e:
        print(f"[WARN] RemoteOK fetch failed: {e}", file=sys.stderr)
    return results


def aggregator_arbeitnow(keywords: List[str]) -> List[JobPosting]:
    """
    Arbeitnow public API: https://www.arbeitnow.com/api/job-board-api
    """
    results: List[JobPosting] = []
    try:
        url = "https://www.arbeitnow.com/api/job-board-api"
        resp = requests.get(url, headers=HEADERS, timeout=20)
        resp.raise_for_status()
        data = resp.json()
        jobs = data.get("data", [])
        for j in jobs:
            try:
                # Coerce fields defensively
                raw_title = j.get("title")
                title = (raw_title if isinstance(raw_title, str) else str(raw_title or "")).strip()
                if not title:
                    continue
                if not any(k.lower() in title.lower() for k in keywords):
                    continue

                raw_company = j.get("company")
                company = (raw_company if isinstance(raw_company, str) else str(raw_company or "")).strip()

                raw_loc = j.get("location")
                location = (raw_loc if isinstance(raw_loc, str) else str(raw_loc or "Remote")).strip() or "Remote"

                raw_desc = j.get("description")
                desc = raw_desc if isinstance(raw_desc, str) else str(raw_desc or "")

                raw_date = j.get("created_at") or j.get("date")
                posted_dt = parse_date_flexible_to_ist(raw_date)
                posted_text = str(raw_date or "")

                raw_url = j.get("url") or j.get("apply_url") or j.get("slug")
                apply = raw_url if isinstance(raw_url, str) else str(raw_url or "")

                posting = JobPosting(
                    source="Arbeitnow",
                    title=title,
                    company=company,
                    company_type=derive_company_type(company),
                    location=location,
                    key_skills=extract_skills(title + " " + desc),
                    apply_url=apply,
                    date_posted_ist=posted_dt,
                    posted_text=posted_text,
                    summary=BeautifulSoup(desc, "html.parser").get_text(" ", strip=True)[:600],
                    salary_benefits="",
                    contact=extract_contact(desc),
                )
                results.append(posting)
            except Exception:
                # Skip malformed entries without crashing entire source
                continue
    except Exception as e:
        print(f"[WARN] Arbeitnow fetch failed: {e}", file=sys.stderr)
    return results


def fetch_from_aggregator(mantiks_key: Optional[str]) -> List[JobPosting]:
    """
    Aggregator mode: Uses multiple public APIs. If MANTIKS_KEY is present, this function is
    easy to extend to include that vendor's API. For now, we use Remotive, RemoteOK, Arbeitnow.
    """
    print("[INFO] Fetching from aggregators...")
    all_jobs: List[JobPosting] = []

    # Public APIs
    all_jobs.extend(aggregator_remotive(KEYWORDS))
    throttle(0.6)
    all_jobs.extend(aggregator_remoteok(KEYWORDS))
    throttle(0.6)
    all_jobs.extend(aggregator_arbeitnow(KEYWORDS))

    # Placeholder for Mantiks (not used by default; uncomment/extend when API available)
    # if mantiks_key:
    #     more_jobs = aggregator_mantiks(KEYWORDS, mantiks_key)  # Implement when API details available
    #     all_jobs.extend(more_jobs)

    print(f"[INFO] Aggregators returned {len(all_jobs)} raw jobs")
    return all_jobs


# -------------------------------
# Light scraping (HTML best-effort)
# -------------------------------

def scrape_naukri() -> List[JobPosting]:
    """
    Best-effort static HTML parsing for Naukri search results.
    Dynamic content or anti-bot can prevent scraping; this function handles failures gracefully.
    """
    print("[INFO] Scraping Naukri (light HTML)...")
    session = requests.Session()
    session.headers.update(HEADERS)
    results: List[JobPosting] = []

    for kw in KEYWORDS:
        for loc in INDIAN_LOCATIONS:
            # Construct a conservative search URL
            # Note: public search endpoints may change; this is best-effort.
            base = "https://www.naukri.com"
            path = f"/{quote_plus(kw)}-jobs-in-{quote_plus(loc)}"
            url = base + path
            try:
                resp = session.get(url, timeout=20)
                if resp.status_code != 200:
                    throttle(0.5)
                    continue
                soup = BeautifulSoup(resp.text, "html.parser")
                # Many pages use 'article' tags or divs with role=listitem
                job_cards = soup.select("article, div[class*='jobTuple'], div[role='listitem']")

                for card in job_cards:
                    title_el = card.select_one("a.title, a[href*='/job-listings/'], a[href^='https://www.naukri.com/']")
                    company_el = card.select_one(".subTitle, .companyInfo a, span.companyName, a[href*='company']")
                    loc_el = card.select_one(".locWdth, li.location span, span.location, .loc")
                    posted_el = card.select_one(".job-post-day, .type, .time, .jobPosted")
                    sal_el = card.select_one(".salary, .sal, .salaryInfo")
                    desc_el = card.select_one(".job-description, .job-desc, .jobDescription, .jobCard_jobDescription__yZWY2")

                    title = (title_el.get_text(strip=True) if title_el else "").strip()
                    company = (company_el.get_text(strip=True) if company_el else "").strip()
                    location = (loc_el.get_text(strip=True) if loc_el else loc).strip()
                    posted_text = (posted_el.get_text(strip=True) if posted_el else "").strip()
                    salary = (sal_el.get_text(strip=True) if sal_el else "").strip()
                    summary = (desc_el.get_text(" ", strip=True) if desc_el else "").strip()
                    apply_url = ""
                    if title_el and title_el.has_attr("href"):
                        href = title_el["href"]
                        apply_url = href if href.startswith("http") else f"https://www.naukri.com{href}"

                    if not title or not company:
                        continue

                    posted_dt = parse_relative_text_to_ist(posted_text)
                    posting = JobPosting(
                        source="Naukri",
                        title=title,
                        company=company,
                        company_type=derive_company_type(company),
                        location=location,
                        key_skills=extract_skills(f"{title} {summary}"),
                        apply_url=apply_url,
                        date_posted_ist=posted_dt,
                        posted_text=posted_text,
                        summary=summary[:700],
                        salary_benefits=salary,
                        contact="",  # rarely available on listing pages
                    )
                    results.append(posting)
                throttle(0.7)
            except Exception as e:
                print(f"[WARN] Naukri scrape failed for kw={kw}, loc={loc}: {e}", file=sys.stderr)
                throttle(0.8)

    print(f"[INFO] Naukri returned {len(results)} raw jobs")
    return results


def scrape_internshala() -> List[JobPosting]:
    """
    Best-effort Internshala 'fresher jobs' parsing. Internshala focuses on internships and fresher jobs.
    """
    print("[INFO] Scraping Internshala (light HTML)...")
    session = requests.Session()
    session.headers.update(HEADERS)
    results: List[JobPosting] = []

    # Fresher jobs landing
    urls = set()
    for kw in KEYWORDS:
        urls.add(f"https://internshala.com/fresher-jobs/{quote_plus(kw.lower().replace(' ', '-'))}-jobs")
        urls.add(f"https://internshala.com/jobs/{quote_plus(kw.lower().replace(' ', '-'))}-jobs")

    for url in urls:
        try:
            resp = session.get(url, timeout=20)
            if resp.status_code != 200:
                throttle(0.5)
                continue
            soup = BeautifulSoup(resp.text, "html.parser")
            cards = soup.select("div.container-fluid.individual_internship, div.job_meta, div.job_component")

            for c in cards:
                title_el = c.select_one("a.view_detail_button, a.stretched-link, div.profile")
                company_el = c.select_one("a.link_display_like_text, div.company_name, div.company")
                loc_el = c.select_one("a.location_link, div.location, span.location")
                posted_el = c.select_one("div.status, div.other_detail_item, div.statuses, span.posted_by")
                stipend_el = c.select_one("span.stipend, div.ctc, span.salary")
                desc_el = c.select_one("div.about_company_text, div.job_descripton, div.about_company")

                title = (title_el.get_text(strip=True) if title_el else "").strip()
                company = (company_el.get_text(strip=True) if company_el else "").strip()
                location = (loc_el.get_text(strip=True) if loc_el else "India").strip()
                posted_text = (posted_el.get_text(strip=True) if posted_el else "").strip()
                stipend = (stipend_el.get_text(strip=True) if stipend_el else "").strip()
                summary = (desc_el.get_text(" ", strip=True) if desc_el else "").strip()
                apply_url = ""
                if title_el and title_el.has_attr("href"):
                    href = title_el["href"]
                    if href.startswith("/"):
                        apply_url = f"https://internshala.com{href}"
                    else:
                        apply_url = href

                if not title or not company:
                    continue

                posted_dt = parse_relative_text_to_ist(posted_text)
                posting = JobPosting(
                    source="Internshala",
                    title=title,
                    company=company,
                    company_type=derive_company_type(company),
                    location=location,
                    key_skills=extract_skills(f"{title} {summary}"),
                    apply_url=apply_url,
                    date_posted_ist=posted_dt,
                    posted_text=posted_text,
                    summary=summary[:700],
                    salary_benefits=stipend,
                    contact="",  # typically hidden
                )
                results.append(posting)
            throttle(0.7)
        except Exception as e:
            print(f"[WARN] Internshala scrape failed for url={url}: {e}", file=sys.stderr)
            throttle(0.8)

    print(f"[INFO] Internshala returned {len(results)} raw jobs")
    return results


# -------------------------------
# LinkedIn via Playwright (MODE=3)
# -------------------------------

def fetch_linkedin(username: str, password: str) -> List[JobPosting]:
    """
    Automate LinkedIn Jobs using Playwright. Use sparingly and only if allowed.
    This function is conservative: paginates a small number of jobs per query.
    """
    print("[INFO] Fetching LinkedIn (Playwright automation)...")
    results: List[JobPosting] = []

    if sync_playwright is None:
        print("[ERROR] Playwright not available. Install and run `playwright install`.", file=sys.stderr)
        return results

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(
                viewport={"width": 1280, "height": 800},
                user_agent=HEADERS["User-Agent"],
                locale="en-US",
            )
            page = context.new_page()

            # Login
            page.goto("https://www.linkedin.com/login", timeout=60000)
            page.fill("input#username", username)
            page.fill("input#password", password)
            page.click("button[type='submit']")
            page.wait_for_load_state("networkidle", timeout=60000)
            throttle(1.5)

            # For each keyword and location, search
            for kw in KEYWORDS:
                for loc in ["India", "Remote", "Bengaluru", "Hyderabad", "Pune", "Mumbai", "Chennai", "Delhi"]:
                    search_url = (
                        "https://www.linkedin.com/jobs/search/?"
                        f"keywords={quote_plus(kw)}&location={quote_plus(loc)}"
                        "&f_TPR=r86400"  # past 24 hours
                        "&f_E=2,3"      # Entry/Associate (approx)
                    )
                    page.goto(search_url, timeout=60000)
                    page.wait_for_selector("ul.scaffold-layout__list-container", timeout=60000)
                    throttle(1.2)

                    job_items = page.query_selector_all("ul.scaffold-layout__list-container li")
                    # Limit to avoid aggressive scraping
                    for item in job_items[:25]:
                        try:
                            title = (item.query_selector("a.job-card-list__title") or item.query_selector("a")).inner_text().strip()
                            company_el = item.query_selector("a.job-card-container__company-name") or item.query_selector("span.job-card-container__primary-description")
                            company = company_el.inner_text().strip() if company_el else ""
                            loc_el = item.query_selector("span.job-card-container__metadata-item")
                            location = loc_el.inner_text().strip() if loc_el else loc
                            time_el = item.query_selector("time")
                            posted_text = time_el.get_attribute("datetime").strip() if (time_el and time_el.get_attribute("datetime")) else (time_el.inner_text().strip() if time_el else "")
                            posted_dt = parse_relative_text_to_ist(posted_text) or now_ist()

                            # Open details pane
                            link_el = item.query_selector("a.job-card-list__title") or item.query_selector("a")
                            apply_url = ""
                            summary = ""
                            salary = ""
                            if link_el:
                                link_el.click()
                                page.wait_for_selector("div.jobs-search__job-details--container", timeout=60000)
                                throttle(0.8)
                                # Extract details
                                apply_btn = page.query_selector("a[data-control-name='jobdetails_topcard_inapply']") or page.query_selector("a[href*='easyApply']")
                                if apply_btn:
                                    href = apply_btn.get_attribute("href") or ""
                                    apply_url = href if href.startswith("http") else f"https://www.linkedin.com{href}"
                                else:
                                    # fallback
                                    apply_url = page.url
                                desc_el = page.query_selector("div.jobs-description__content")
                                summary = desc_el.inner_text().strip()[:1000] if desc_el else ""
                                salary_el = page.query_selector("span.salary, div.job-details-jobs-unified-top-card__job-insight-view-model")
                                salary = salary_el.inner_text().strip() if salary_el else ""

                            posting = JobPosting(
                                source="LinkedIn",
                                title=title,
                                company=company,
                                company_type=derive_company_type(company),
                                location=location,
                                key_skills=extract_skills(f"{title} {summary}"),
                                apply_url=apply_url,
                                date_posted_ist=posted_dt,
                                posted_text=str(posted_text),
                                summary=summary,
                                salary_benefits=salary,
                                contact=extract_contact(summary),
                            )
                            results.append(posting)
                        except Exception:
                            # Skip card on errors
                            continue
                    throttle(1.5)

            context.close()
            browser.close()
    except Exception as e:
        print(f"[WARN] LinkedIn automation failed: {e}", file=sys.stderr)
        traceback.print_exc()

    print(f"[INFO] LinkedIn returned {len(results)} raw jobs")
    return results


# -------------------------------
# Filtering, dedupe, export
# -------------------------------

def filter_jobs_last_24h_and_location(jobs: List[JobPosting], hours: int = 24) -> List[JobPosting]:
    filtered: List[JobPosting] = []
    for j in jobs:
        if not is_recent(j.date_posted_ist, hours):
            continue
        # Keep Indian cities or remote; allow international remotes too
        if looks_like_indian_location(j.location) or is_remote_location_string(j.location):
            filtered.append(j)
    return filtered


def dedupe_jobs(jobs: List[JobPosting]) -> List[JobPosting]:
    seen: Set[str] = set()
    unique: List[JobPosting] = []
    for j in jobs:
        key = j.dedupe_key()
        if key in seen:
            continue
        seen.add(key)
        unique.append(j)
    return unique


def to_csv(jobs: List[JobPosting], filepath: str = CSV_FILENAME) -> None:
    fieldnames = [
        "source",
        "title",
        "company",
        "company_type",
        "location",
        "key_skills",
        "apply_url",
        "date_posted_ist",
        "posted_text",
        "summary",
        "salary_benefits",
        "contact",
    ]
    with open(filepath, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for j in jobs:
            row = asdict(j)
            row["date_posted_ist"] = j.date_posted_ist.isoformat() if j.date_posted_ist else ""
            writer.writerow(row)


def to_html(jobs: List[JobPosting], filepath: str = HTML_FILENAME) -> None:
    rows = []
    for j in jobs:
        date_str = j.date_posted_ist.strftime("%Y-%m-%d %H:%M IST") if j.date_posted_ist else ""
        rows.append(
            f"""
            <tr>
                <td>{html_escape(j.source)}</td>
                <td><a href="{html_escape(j.apply_url)}" target="_blank" rel="noopener">{html_escape(j.title)}</a></td>
                <td>{html_escape(j.company)}</td>
                <td>{html_escape(j.company_type)}</td>
                <td>{html_escape(j.location)}</td>
                <td>{html_escape(j.key_skills)}</td>
                <td>{html_escape(date_str)}<br/><small>{html_escape(j.posted_text)}</small></td>
                <td>{html_escape(j.salary_benefits)}</td>
                <td>{html_escape(j.summary)}</td>
                <td>{html_escape(j.contact)}</td>
            </tr>
            """
        )

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<title>Jobs (Last 24h, IST)</title>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<style>
body {{ font-family: Arial, sans-serif; color: #222; }}
table {{ border-collapse: collapse; width: 100%; }}
th, td {{ border: 1px solid #ddd; padding: 8px; vertical-align: top; }}
th {{ background: #f4f4f4; position: sticky; top: 0; }}
tr:nth-child(even) {{ background: #fafafa; }}
a {{ color: #0645ad; text-decoration: none; }}
code.badge {{ background: #eef; padding: 2px 6px; border-radius: 4px; border: 1px solid #ccd; }}
.small {{ color: #666; font-size: 12px; }}
</style>
</head>
<body>
<h2>Daily Jobs (Last 24 hours, IST)</h2>
<p class="small">Generated at {html_escape(now_ist().strftime("%Y-%m-%d %H:%M IST"))}</p>
<table>
<thead>
<tr>
<th>Source</th>
<th>Title</th>
<th>Company</th>
<th>Type</th>
<th>Location</th>
<th>Key Skills</th>
<th>Posted</th>
<th>Salary/Benefits</th>
<th>Summary</th>
<th>Contact</th>
</tr>
</thead>
<tbody>
{''.join(rows)}
</tbody>
</table>
</body>
</html>"""
    with open(filepath, "w", encoding="utf-8") as f:
        f.write(html)


def html_escape(s: str) -> str:
    return (
        s.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&#39;")
    )


# -------------------------------
# Email sending
# -------------------------------

def send_email_report(
    subject: str,
    html_body: str,
    csv_path: str,
    sendgrid_api_key: Optional[str],
    smtp_user: Optional[str],
    smtp_pass: Optional[str],
    recipients: List[str],
) -> None:
    if sendgrid_api_key:
        try:
            send_via_sendgrid(subject, html_body, csv_path, sendgrid_api_key, recipients, sender=None)
            print("[INFO] Email sent via SendGrid")
            return
        except Exception as e:
            print(f"[WARN] SendGrid failed: {e}", file=sys.stderr)

    if smtp_user and smtp_pass:
        try:
            send_via_smtp(subject, html_body, csv_path, smtp_user, smtp_pass, recipients)
            print("[INFO] Email sent via SMTP")
            return
        except Exception as e:
            print(f"[ERROR] SMTP failed: {e}", file=sys.stderr)
            return

    print("[WARN] No email credentials provided; skipping email.", file=sys.stderr)


def send_via_sendgrid(
    subject: str,
    html_body: str,
    csv_path: str,
    api_key: str,
    recipients: List[str],
    sender: Optional[str] = None,
) -> None:
    url = "https://api.sendgrid.com/v3/mail/send"
    if not sender:
        # Default sender if not provided
        sender = "no-reply@daily-jobs.local"

    # Read CSV and base64 encode
    with open(csv_path, "rb") as f:
        csv_b64 = base64.b64encode(f.read()).decode("utf-8")

    to_list = [{"email": r.strip()} for r in recipients if r.strip()]
    payload = {
        "personalizations": [{"to": to_list, "subject": subject}],
        "from": {"email": sender},
        "content": [{"type": "text/html", "value": html_body}],
        "attachments": [
            {
                "content": csv_b64,
                "type": "text/csv",
                "filename": os.path.basename(csv_path),
                "disposition": "attachment",
            }
        ],
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    resp = requests.post(url, headers=headers, data=json.dumps(payload), timeout=30)
    if resp.status_code >= 300:
        raise RuntimeError(f"SendGrid error: {resp.status_code} {resp.text}")


def send_via_smtp(
    subject: str,
    html_body: str,
    csv_path: str,
    smtp_user: str,
    smtp_pass: str,
    recipients: List[str],
) -> None:
    import smtplib
    from email.mime.base import MIMEBase
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText
    from email import encoders

    msg = MIMEMultipart()
    msg["From"] = smtp_user
    msg["To"] = ", ".join(recipients)
    msg["Subject"] = subject

    msg.attach(MIMEText(html_body, "html", _charset="utf-8"))

    part = MIMEBase("application", "octet-stream")
    with open(csv_path, "rb") as f:
        part.set_payload(f.read())
    encoders.encode_base64(part)
    part.add_header("Content-Disposition", f"attachment; filename={os.path.basename(csv_path)}")
    msg.attach(part)

    with smtplib.SMTP("smtp.gmail.com", 587) as server:
        server.ehlo()
        server.starttls()
        server.login(smtp_user, smtp_pass)
        server.sendmail(smtp_user, recipients, msg.as_string())


# -------------------------------
# Main pipeline
# -------------------------------

def main() -> None:
    load_dotenv()  # load environment from .env if present

    mode = os.getenv("MODE", "1").strip()
    mantiks_key = os.getenv("MANTIKS_KEY")
    sendgrid_key = os.getenv("SENDGRID_API_KEY")
    smtp_user = os.getenv("SMTP_USER")
    smtp_pass = os.getenv("SMTP_PASS")
    report_to = os.getenv("REPORT_TO") or smtp_user or ""
    recipients = [r.strip() for r in report_to.split(",") if r.strip()]
    # Always include the owner's email unless explicitly removed
    recipients = list(dict.fromkeys(recipients + ["j.singatkar1008@gmail.com"]))

    linkedin_user = os.getenv("LINKEDIN_USER")
    linkedin_pass = os.getenv("LINKEDIN_PASS")

    print(f"[INFO] Running in MODE={mode}. IST now: {now_ist().strftime('%Y-%m-%d %H:%M:%S')}")
    filter_hours_env = os.getenv("FILTER_HOURS")
    try:
        filter_hours = int(filter_hours_env) if filter_hours_env else 24
    except Exception:
        filter_hours = 24

    all_jobs: List[JobPosting] = []

    # 1) Aggregator sources
    try:
        agg_jobs = fetch_from_aggregator(mantiks_key)
        all_jobs.extend(agg_jobs)
    except Exception as e:
        print(f"[ERROR] Aggregator failed: {e}", file=sys.stderr)

    # 2) Light scraping (Naukri + Internshala) for MODE >= 2
    if mode in ("2", "3"):
        try:
            all_jobs.extend(scrape_naukri())
        except Exception as e:
            print(f"[ERROR] Naukri scraping failed: {e}", file=sys.stderr)
        try:
            all_jobs.extend(scrape_internshala())
        except Exception as e:
            print(f"[ERROR] Internshala scraping failed: {e}", file=sys.stderr)

    # 3) LinkedIn Playwright for MODE == 3
    if mode == "3":
        if not (linkedin_user and linkedin_pass):
            print("[ERROR] MODE=3 requires LINKEDIN_USER and LINKEDIN_PASS; skipping LinkedIn.", file=sys.stderr)
        else:
            try:
                all_jobs.extend(fetch_linkedin(linkedin_user, linkedin_pass))
            except Exception as e:
                print(f"[ERROR] LinkedIn fetch failed: {e}", file=sys.stderr)

    print(f"[INFO] Total collected (raw): {len(all_jobs)}")

    # Filter last 24 hours and target locations
    filtered = filter_jobs_last_24h_and_location(all_jobs, hours=filter_hours)
    print(f"[INFO] After time/location filter ({filter_hours}h): {len(filtered)}")

    # If nothing after strict filter, try a relaxed fallback: widen to 72h and allow any location that is remote-like
    if len(filtered) == 0 and len(all_jobs) > 0:
        print("[INFO] No results after strict filter; applying relaxed fallback (72h, remote-anywhere).")
        relaxed = []
        for j in all_jobs:
            if is_recent(j.date_posted_ist, 72) and (looks_like_indian_location(j.location) or is_remote_location_string(j.location)):
                relaxed.append(j)
        filtered = relaxed
        print(f"[INFO] After relaxed filter: {len(filtered)}")

    # Dedupe
    deduped = dedupe_jobs(filtered)
    print(f"[INFO] After dedupe: {len(deduped)}")

    # Sort by posted date desc
    deduped.sort(key=lambda j: j.date_posted_ist or datetime.min.replace(tzinfo=IST), reverse=True)

    # If still empty, take up to top 20 most recent overall as a last resort preview
    if len(deduped) == 0 and len(all_jobs) > 0:
        print("[INFO] No jobs after filtering; including top 20 most recent overall as preview.")
        preview = sorted(all_jobs, key=lambda j: j.date_posted_ist or datetime.min.replace(tzinfo=IST), reverse=True)[:20]
        deduped = dedupe_jobs(preview)

    # Export (date-wise filenames)
    date_str = now_ist().strftime('%Y-%m-%d')
    csv_filename = f"jobs_{date_str}.csv"
    html_filename = f"jobs_{date_str}.html"
    try:
        to_csv(deduped, csv_filename)
        to_html(deduped, html_filename)
        print(f"[INFO] Wrote {csv_filename} and {html_filename}")
    except Exception as e:
        print(f"[ERROR] Export failed: {e}", file=sys.stderr)
    # Ensure files exist to avoid downstream failures
    try:
        if not os.path.exists(csv_filename):
            to_csv([], csv_filename)
        if not os.path.exists(html_filename):
            to_html([], html_filename)
    except Exception:
        pass

    # Email
    subject = f"Daily Jobs Report (Last 24h, IST) - {now_ist().strftime('%Y-%m-%d')}"
    with open(html_filename, "r", encoding="utf-8") as f:
        html_body = f.read()

    if recipients:
        send_email_report(subject, html_body, csv_filename, sendgrid_key, smtp_user, smtp_pass, recipients)
    else:
        print("[WARN] No recipients configured; skipping email.", file=sys.stderr)

    print("[INFO] Done.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n[INFO] Interrupted by user.")
    except Exception as e:
        print(f"[FATAL] {e}", file=sys.stderr)
        traceback.print_exc()
        sys.exit(1)