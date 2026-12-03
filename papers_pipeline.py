#!/usr/bin/env python3
"""
Hebrew University Paper Evaluation Pipeline
- Reads existing papers from public Google Sheet (CSV export, no auth)
- Fetches new HUJI-affiliated papers from PubMed + Europe PMC + Semantic Scholar
- Evaluates with Gemini (score, summary, commercial opportunity, field tags)
- Writes updated papers back via Apps Script web app (no service account needed)
- Generates standalone papers_reader.html committed to the repo
"""

import argparse
import base64
import csv
import io
import json
import os
import re
import time
import datetime
import xml.etree.ElementTree as ET
import requests
import ftfy
from google import genai
from google.genai import types
from pathlib import Path


def _asset_data_uri(fname, mime):
    """Base64 data URI for a bundled brand asset (empty string if missing)."""
    try:
        p = Path(__file__).resolve().parent / "assets" / fname
        return f"data:{mime};base64," + base64.b64encode(p.read_bytes()).decode()
    except Exception:
        return ""


YISSUM_LOGO_URI = _asset_data_uri("yissum_logo.svg", "image/svg+xml")
HUJI_LOGO_URI = _asset_data_uri("huji_logo.png", "image/png")

# ── Config ─────────────────────────────────────────────────────────────────────
GEMINI_API_KEY   = os.environ["GEMINI_API_KEY"]
GOOGLE_SHEET_ID  = os.environ["GOOGLE_SHEET_ID"]
APPS_SCRIPT_URL  = os.environ["APPS_SCRIPT_URL"]   # deployed Apps Script web app URL
GROQ_API_KEY     = os.environ.get("GROQ_API_KEY", "")  # optional last-resort fallback, runs on Groq's own infra
GROQ_MODEL       = "openai/gpt-oss-20b"   # llama-3.1-8b-instant was shut down 2026-08-16 (404 model_not_found)
OUTPUT_HTML      = Path("papers_reader.html")
OUTPUT_JSON      = Path("papers_data.json")
ARCHIVE_JSON     = Path("papers_archive.json")   # append-only: every paper ever seen, never shown in the monitor
RESEARCHERS_JSON = Path("researchers_data.json")  # produced by researcher_pipeline.py
MAX_RESULTS      = int(os.environ.get("MAX_RESULTS", "50"))    # per source

def _parse_args():
    p = argparse.ArgumentParser()
    p.add_argument("--period", choices=["week", "month"], default="week",
                   help="Fetch window: week=7 days, month=30 days")
    p.add_argument("--backfill-metadata", action="store_true",
                   help="One-off: refresh pi_affiliation/date precision for existing "
                        "papers only, skipping new-paper fetch and evaluation")
    p.add_argument("--reeval-to-gemma", "--reeval-groq", dest="reeval_to_gemma", action="store_true",
                   help="One-off: re-score any paper NOT currently scored by a Gemma "
                        "model (i.e. scored by gemini-3.1-flash-lite or Groq) using "
                        "Gemma only, so every paper converges on the same model over "
                        "time (skips new-paper fetch). The paper's previous score/model "
                        "are kept in prev_score/prev_eval_model for comparison. Papers "
                        "whose Gemma re-score still fails (e.g. it's still down) are "
                        "left untouched, so it is safe to run repeatedly. "
                        "--reeval-groq is a deprecated alias for the same flag.")
    p.add_argument("--complete-dimensions", action="store_true",
                   help="Score only the missing score dimensions (novelty, commercial "
                        "potential, ...) of existing Gemma-scored papers and recompute "
                        "their total. Older runs saved partial scores (a failed "
                        "dimension counted as 0). Skips new-paper fetch. Safe to repeat.")
    p.add_argument("--backfill-authors", action="store_true",
                   help="One-off: re-fetch the full author list for every existing "
                        "paper from its source (PubMed/EuropePMC/Semantic Scholar), "
                        "skipping new-paper fetch and evaluation. Needed for papers "
                        "fetched before author lists stopped being truncated to 3.")
    p.add_argument("--backfill-hts", action="store_true",
                   help="One-off: score every existing paper missing an HTS "
                        "(High-Throughput Screening) collaboration-fitness score, "
                        "skipping new-paper fetch and the regular 50-point "
                        "evaluation. Safe to run repeatedly — only targets papers "
                        "without an hts_score yet.")
    # parse_known_args so this module stays importable from other scripts
    # (e.g. researcher_pipeline.py) that define their own unrelated CLI flags.
    return p.parse_known_args()[0]

ARGS     = _parse_args()
DAYS_BACK = int(os.environ.get("DAYS_BACK", "7" if ARGS.period == "week" else "30"))

HUJI_AFFILIATIONS = [
    "Hebrew University of Jerusalem",
    "Hebrew University",
    "Hadassah",
    "Einstein Institute of Mathematics",
    "Silberman Institute",
]

EMAIL_RE = re.compile(r'[\w.+\-]+@[\w\-]+\.[\w.\-]+')

FIELD_TAGS = [
    "Drug Discovery", "Medical Device", "Diagnostics", "Vaccines",
    "AgriTech", "FoodTech", "Materials", "Clean Energy",
    "Software/AI", "Quantum", "Neuroscience", "Genomics",
    "Imaging", "Synthetic Biology", "Proteomics", "Immunology",
    "Clinical", "Other",
]

# Three main Yissum TTO branches — each field tag belongs to exactly one branch
BRANCHES = {
    "Healthcare": [
        "Drug Discovery", "Medical Device", "Diagnostics", "Vaccines",
        "Neuroscience", "Genomics", "Imaging", "Synthetic Biology",
        "Proteomics", "Immunology", "Clinical",
    ],
    "Agriculture & Food": ["AgriTech", "FoodTech"],
    "Exact & Social Sciences": ["Materials", "Clean Energy", "Software/AI", "Quantum", "Other"],
}

SHEET_COLUMNS = [
    "id", "title", "authors", "journal", "date", "url", "source",
    "score", "summary", "opportunity", "fields", "added_date", "score_breakdown", "pi",
    "pi_full_name", "pi_email", "pi_affiliation", "eval_model",
    "prev_score", "prev_eval_model",
    "hts_score", "hts_reason", "hts_eval_model",
]

SCORE_PARAMS = [
    ("novelty",              "Scientific novelty and innovation — how groundbreaking is this research compared to prior art?"),
    ("commercial_potential", "Commercial opportunity strength — how clearly does this translate to a product, service, or licensable technology?"),
    ("market_size",          "Market size and addressable demand — how large and valuable is the target market?"),
    ("trl",                  "Technology readiness — how close is this to real-world application or commercialization (lab-stage vs. near-market)?"),
    ("ip_strength",          "IP and defensibility — how patentable or otherwise defensible is the underlying innovation?"),
]

client = genai.Client(
    api_key=GEMINI_API_KEY,
    http_options=types.HttpOptions(timeout=30_000),  # ms — prevent an indefinite hang on a stalled call
)

# ── Google Sheets (no service account) ────────────────────────────────────────

def fix_encoding(text):
    """Repair mojibake using ftfy (handles multi-level UTF-8/Latin-1 mismatches)."""
    if not isinstance(text, str):
        return text
    return ftfy.fix_text(text)


def load_from_sheet():
    """Read all papers from the public Google Sheet via CSV export."""
    url = (
        f"https://docs.google.com/spreadsheets/d/{GOOGLE_SHEET_ID}"
        f"/export?format=csv&gid=0"
    )
    r = requests.get(url, timeout=20)
    r.raise_for_status()
    # Force UTF-8 decode — requests may misdetect text/csv as latin-1
    reader = csv.DictReader(io.StringIO(r.content.decode("utf-8")))
    papers = []
    for row in reader:
        p = {k: fix_encoding(v) for k, v in row.items()}
        for f in ("authors", "fields"):
            val = p.get(f, "")
            if isinstance(val, str) and val.strip():
                try:
                    p[f] = json.loads(val)
                except Exception:
                    p[f] = []
            else:
                p[f] = []
        try:
            p["score"] = int(p.get("score", 0))
        except Exception:
            p["score"] = 0
        try:
            p["hts_score"] = int(p.get("hts_score", 0)) if str(p.get("hts_score", "")).strip() else 0
        except Exception:
            p["hts_score"] = 0
        sb = p.get("score_breakdown", "")
        if isinstance(sb, str) and sb.strip():
            try:
                p["score_breakdown"] = json.loads(sb)
            except Exception:
                p["score_breakdown"] = {}
        else:
            p["score_breakdown"] = {}
        papers.append(p)
    return papers


def save_to_sheet(papers):
    """Rewrite the sheet via the Apps Script web app."""
    rows = [SHEET_COLUMNS]
    for p in papers:
        rows.append([
            p.get("id", ""),
            p.get("title", ""),
            json.dumps(p.get("authors", []), ensure_ascii=False),
            p.get("journal", ""),
            p.get("date", ""),
            p.get("url", ""),
            p.get("source", ""),
            p.get("score", 0),
            p.get("summary", ""),
            p.get("opportunity", ""),
            json.dumps(p.get("fields", []), ensure_ascii=False),
            p.get("added_date", today_str()),
            json.dumps(p.get("score_breakdown", {}), ensure_ascii=False),
            p.get("pi", ""),
            p.get("pi_full_name", ""),
            p.get("pi_email", ""),
            p.get("pi_affiliation", ""),
            p.get("eval_model", ""),
            p.get("prev_score", ""),
            p.get("prev_eval_model", ""),
            p.get("hts_score", ""),
            p.get("hts_reason", ""),
            p.get("hts_eval_model", ""),
        ])
    backoffs = [3, 8, 15]
    for attempt, delay in enumerate([0] + backoffs):
        if delay:
            time.sleep(delay)
        try:
            r = requests.post(
                APPS_SCRIPT_URL,
                json={"action": "replace_all", "rows": rows},
                timeout=120,
            )
            r.raise_for_status()
            print(f"Sheet updated: {r.text[:200]}")
            return
        except requests.exceptions.RequestException as e:
            if attempt == len(backoffs):
                raise
            print(f"  save_to_sheet attempt {attempt+1} failed ({e}), retrying...")


# ── Helpers ────────────────────────────────────────────────────────────────────

def today_str():
    return datetime.date.today().isoformat()

def days_ago(n):
    return (datetime.date.today() - datetime.timedelta(days=n)).isoformat()

def norm_title(t):
    return re.sub(r"\W+", " ", (t or "").lower()).strip()


def is_huji_paper(authors_with_affs):
    """True if the last author OR the majority of authors are HUJI/Hadassah-affiliated.

    Hadassah is the clinical arm of HUJI and is treated identically to HUJI:
    keep if the last author or >50% of authors are from Hadassah or Hebrew University.

    authors_with_affs: list (one element per author) of lists of affiliation strings.
    """
    if not authors_with_affs:
        return False

    def has_huji(affs):
        return any(h.lower() in af.lower() for h in HUJI_AFFILIATIONS for af in affs)

    if has_huji(authors_with_affs[-1]):
        return True
    huji_count = sum(1 for affs in authors_with_affs if has_huji(affs))
    return huji_count > len(authors_with_affs) / 2

def existing_ids(papers):
    return {p["id"] for p in papers}

def dedup_by_title(papers):
    """Deduplicate a list of papers by normalised title.

    When two papers share a title, keep the one with the most data
    (prefers: has score_breakdown > higher score > has email > PubMed source).
    Merges email/pi_full_name from the dropped copy into the kept one.
    """
    best = {}  # norm_title → paper
    for p in papers:
        key = norm_title(p.get("title", ""))
        if not key:
            continue
        if key not in best:
            best[key] = p
        else:
            existing = best[key]
            # Decide which copy to keep
            e_bd = bool(existing.get("score_breakdown"))
            p_bd = bool(p.get("score_breakdown"))
            keep, drop = (existing, p) if (
                (e_bd and not p_bd) or
                (e_bd == p_bd and existing.get("score", 0) >= p.get("score", 0))
            ) else (p, existing)
            # Merge contact info from the dropped copy
            keep.setdefault("pi_full_name", drop.get("pi_full_name", ""))
            keep.setdefault("pi_email", drop.get("pi_email", ""))
            best[key] = keep
    return list(best.values())

def _pmid_from_paper_id(paper_id):
    """Return the PMID string if paper_id is pubmed_NNNN or epmc_NNNN (numeric = PMID for MED-source papers)."""
    for prefix in ("pubmed_", "epmc_"):
        if paper_id.startswith(prefix):
            suffix = paper_id[len(prefix):]
            if suffix.isdigit():
                return suffix
    return None


def _verify_huji_pubmed(papers, batch_size=50):
    """Remove papers where HUJI is not the last/majority author.

    Covers pubmed_* and epmc_* papers (EuropePMC MED-source IDs are PMIDs).
    Uses batch PubMed efetch for per-author affiliation data.
    Non-PMID papers (ss_* etc.) are kept unchanged.
    """
    base = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
    # Map PMID → paper for all papers with a verifiable PMID
    pmid_map = {}
    for p in papers:
        pmid = _pmid_from_paper_id(p["id"])
        if pmid and pmid not in pmid_map:
            pmid_map[pmid] = p

    if not pmid_map:
        return papers

    print(f"  Verifying HUJI affiliation for {len(pmid_map)} papers via PubMed efetch...")
    verified_pmids = set()
    ids = list(pmid_map.keys())
    for i in range(0, len(ids), batch_size):
        batch = ids[i:i + batch_size]
        try:
            r = requests.get(f"{base}/efetch.fcgi", params={
                "db": "pubmed", "id": ",".join(batch),
                "rettype": "xml", "retmode": "xml",
            }, timeout=30)
            r.raise_for_status()
            root = ET.fromstring(r.text)
            for article in root.findall(".//PubmedArticle"):
                uid = article.findtext(".//PMID", "")
                author_affs = [
                    [el.text or "" for el in a.findall(".//AffiliationInfo/Affiliation")]
                    for a in article.findall(".//AuthorList/Author")
                ]
                if is_huji_paper(author_affs):
                    verified_pmids.add(uid)
        except Exception as e:
            print(f"  PubMed affiliation check error (batch {i}): {e}")
            verified_pmids.update(batch)   # keep on transient error
        time.sleep(0.3)

    # Build set of paper IDs to drop
    drop_ids = {p["id"] for pmid, p in pmid_map.items() if pmid not in verified_pmids}
    if drop_ids:
        print(f"  Removed {len(drop_ids)} paper(s) with no HUJI last/majority author:")
        for p in papers:
            if p["id"] in drop_ids:
                print(f"    - {p['title'][:70]}")
    return [p for p in papers if p["id"] not in drop_ids]


def backfill_metadata(papers, batch_size=50):
    """One-off: refresh pi_affiliation and date precision for existing papers
    that are missing them, without touching score/summary/opportunity."""
    needs = [p for p in papers if not p.get("pi_affiliation") or len(p.get("date", "")) <= 4]
    if not needs:
        print("  No papers need metadata backfill.")
        return
    print(f"  Backfilling metadata for {len(needs)} papers...")

    pmid_map = {}
    for p in needs:
        pmid = _pmid_from_paper_id(p["id"])
        if pmid:
            pmid_map[pmid] = p

    if pmid_map:
        base = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
        ids = list(pmid_map.keys())
        for i in range(0, len(ids), batch_size):
            batch = ids[i:i + batch_size]
            try:
                r = requests.get(f"{base}/efetch.fcgi", params={
                    "db": "pubmed", "id": ",".join(batch),
                    "rettype": "xml", "retmode": "xml",
                }, timeout=30)
                r.raise_for_status()
                root = ET.fromstring(r.text)
                for article in root.findall(".//PubmedArticle"):
                    uid = article.findtext(".//PMID", "")
                    p = pmid_map.get(uid)
                    if not p:
                        continue
                    if len(p.get("date", "")) <= 4:
                        p["date"] = _paper_date(article)
                    if not p.get("pi_affiliation"):
                        all_authors, author_affs = [], []
                        for a in article.findall(".//AuthorList/Author"):
                            last = a.findtext("LastName", "")
                            fore = a.findtext("ForeName", "") or a.findtext("Initials", "")
                            all_authors.append(f"{fore} {last}".strip() if fore else last)
                            author_affs.append([el.text or "" for el in a.findall(".//AffiliationInfo/Affiliation")])
                        pi_aff = ""
                        for name, affs in reversed(list(zip(all_authors, author_affs))):
                            if any(h.lower() in af.lower() for h in HUJI_AFFILIATIONS for af in affs):
                                pi_aff = "; ".join(a for a in affs if a)
                                break
                        if not pi_aff and author_affs:
                            pi_aff = "; ".join(a for a in author_affs[-1] if a)
                        if pi_aff:
                            p["pi_affiliation"] = pi_aff
            except Exception as e:
                print(f"  Metadata backfill PubMed error (batch {i}): {e}")
            time.sleep(0.3)

    ss_map = {p["id"][3:]: p for p in needs if p["id"].startswith("ss_")}
    if ss_map:
        try:
            r = requests.post(
                "https://api.semanticscholar.org/graph/v1/paper/batch",
                params={"fields": "publicationDate,year,authors.name,authors.affiliations"},
                json={"ids": list(ss_map.keys())},
                timeout=30,
            )
            r.raise_for_status()
            for item in r.json():
                if not item:
                    continue
                p = ss_map.get(item.get("paperId", ""))
                if not p:
                    continue
                pub_date = item.get("publicationDate") or (f"{item['year']}-01-01" if item.get("year") else "")
                if pub_date and len(p.get("date", "")) <= 4:
                    p["date"] = pub_date
                if not p.get("pi_affiliation"):
                    all_author_objs = item.get("authors") or []
                    pi_aff = ""
                    for a in reversed(all_author_objs):
                        affs = a.get("affiliations") or []
                        if any(h.lower() in (aff or "").lower() for h in HUJI_AFFILIATIONS for aff in affs):
                            pi_aff = "; ".join(aff for aff in affs if aff)
                            break
                    if not pi_aff and all_author_objs:
                        pi_aff = "; ".join(aff for aff in (all_author_objs[-1].get("affiliations") or []) if aff)
                    if pi_aff:
                        p["pi_affiliation"] = pi_aff
        except Exception as e:
            print(f"  Metadata backfill Semantic Scholar error: {e}")

    print("  Metadata backfill done.")


def backfill_authors(papers, batch_size=50):
    """One-off: re-fetch the full author list for every existing paper.

    Papers fetched before authors[:3] truncation was removed only ever had
    up to 3 authors persisted; re-fetching from source is the only way to
    recover the rest. Free-tier NCBI/EuropePMC/Semantic Scholar calls, not
    Gemini — cheap to run over the whole dataset in one pass.
    """
    print(f"  Re-fetching author lists for {len(papers)} papers...")
    updated = 0

    pmid_map = {}
    for p in papers:
        pmid = _pmid_from_paper_id(p["id"])
        if pmid:
            pmid_map[pmid] = p

    if pmid_map:
        base = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
        ids = list(pmid_map.keys())
        for i in range(0, len(ids), batch_size):
            batch = ids[i:i + batch_size]
            try:
                r = requests.get(f"{base}/efetch.fcgi", params={
                    "db": "pubmed", "id": ",".join(batch),
                    "rettype": "xml", "retmode": "xml",
                }, timeout=30)
                r.raise_for_status()
                root = ET.fromstring(r.text)
                for article in root.findall(".//PubmedArticle"):
                    uid = article.findtext(".//PMID", "")
                    p = pmid_map.get(uid)
                    if not p:
                        continue
                    all_authors = []
                    for a in article.findall(".//AuthorList/Author"):
                        last = a.findtext("LastName", "")
                        fore = a.findtext("ForeName", "") or a.findtext("Initials", "")
                        name = f"{fore} {last}".strip() if fore else last
                        if name:
                            all_authors.append(name)
                    if all_authors:
                        p["authors"] = all_authors
                        updated += 1
            except Exception as e:
                print(f"  Author backfill PubMed error (batch {i}): {e}")
            time.sleep(0.3)

    ss_map = {p["id"][3:]: p for p in papers if p["id"].startswith("ss_")}
    if ss_map:
        try:
            r = requests.post(
                "https://api.semanticscholar.org/graph/v1/paper/batch",
                params={"fields": "authors.name"},
                json={"ids": list(ss_map.keys())},
                timeout=30,
            )
            r.raise_for_status()
            for item in r.json():
                if not item:
                    continue
                p = ss_map.get(item.get("paperId", ""))
                if not p:
                    continue
                names = [a.get("name", "") for a in (item.get("authors") or []) if a.get("name")]
                if names:
                    p["authors"] = names
                    updated += 1
        except Exception as e:
            print(f"  Author backfill Semantic Scholar error: {e}")

    # epmc_ ids that are PMID-shaped (EuropePMC MED-source articles) were
    # already covered by the pmid_map batch above — _pmid_from_paper_id()
    # matches both pubmed_ and epmc_ prefixes when the suffix is numeric.
    # Re-querying them here would double-count `updated` and waste calls.
    epmc_papers = [p for p in papers
                   if p["id"].startswith("epmc_") and not _pmid_from_paper_id(p["id"])]
    for p in epmc_papers:
        eid = p["id"].split("_", 1)[1]
        try:
            r = requests.get(
                "https://www.ebi.ac.uk/europepmc/webservices/rest/search",
                params={"query": f"EXT_ID:{eid}", "resultType": "core", "format": "json"},
                timeout=30,
            )
            r.raise_for_status()
            items = r.json().get("resultList", {}).get("result", [])
            if not items:
                continue
            all_author_objs = (items[0].get("authorList") or {}).get("author", [])
            names = []
            for a in all_author_objs:
                name = f"{a.get('firstName','')} {a.get('lastName','')}".strip()
                if name:
                    names.append(name)
            if names:
                p["authors"] = names
                updated += 1
        except Exception as e:
            print(f"  Author backfill EuropePMC error for {eid}: {e}")
        time.sleep(0.3)

    print(f"  Author backfill done: {updated}/{len(papers)} papers updated.")
    return updated


# ── PI Contact Enrichment ──────────────────────────────────────────────────────

def _pubmed_efetch_pi(pmid):
    """Return (full_name, email) for the HUJI PI from PubMed full XML."""
    base = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
    try:
        r = requests.get(f"{base}/efetch.fcgi", params={
            "db": "pubmed", "id": pmid, "rettype": "xml", "retmode": "xml",
        }, timeout=15)
        r.raise_for_status()
        root = ET.fromstring(r.text)
    except Exception:
        return None, None

    candidates = []
    for a in root.findall(".//AuthorList/Author"):
        last = a.findtext("LastName", "")
        fore = a.findtext("ForeName", "") or a.findtext("Initials", "")
        full = f"{fore} {last}".strip() if fore else last
        affs = [el.text or "" for el in a.findall(".//AffiliationInfo/Affiliation")]
        is_huji = any(h.lower() in af.lower() for h in HUJI_AFFILIATIONS for af in affs)
        m = next((EMAIL_RE.search(af) for af in affs if EMAIL_RE.search(af)), None)
        candidates.append((full, is_huji, m.group() if m else None))

    # Prefer last HUJI author with email, then without, then last author
    for full, is_huji, email in reversed(candidates):
        if is_huji and email:
            return full, email
    for full, is_huji, email in reversed(candidates):
        if is_huji and full:
            return full, None
    if candidates:
        full, _, email = candidates[-1]
        return full, email
    return None, None


def _crossref_pi_email(doi):
    """Try CrossRef for a corresponding-author email (best-effort)."""
    try:
        r = requests.get(
            f"https://api.crossref.org/works/{doi}",
            headers={"User-Agent": "HUJI-Pipeline/1.0"},
            timeout=10,
        )
        if r.status_code != 200:
            return None
        for author in r.json().get("message", {}).get("author", []):
            email = author.get("email", "")
            if email:
                return email
    except Exception as e:
        print(f"  CrossRef lookup error: {e}")
    return None


def _orcid_lookup(name):
    """Search ORCID public API for a researcher's public email by name + HUJI affiliation."""
    parts = name.strip().split()
    if not parts:
        return None, None
    last = parts[-1]
    first = parts[0] if len(parts) > 1 else ""
    query = f'family-name:{last} AND affiliation-org-name:"Hebrew University"'
    if first:
        query += f" AND given-names:{first}"
    try:
        r = requests.get(
            "https://pub.orcid.org/v3.0/search",
            params={"q": query, "rows": 3},
            headers={"Accept": "application/json"},
            timeout=10,
        )
        if r.status_code != 200:
            return None, None
        results = r.json().get("result") or []
        for res in results:
            orcid_id = (res.get("orcid-identifier") or {}).get("path")
            if not orcid_id:
                continue
            # Try to get a public email for this ORCID profile
            er = requests.get(
                f"https://pub.orcid.org/v3.0/{orcid_id}/email",
                headers={"Accept": "application/json"},
                timeout=10,
            )
            if er.status_code != 200:
                continue
            email_data = er.json() or {}
            # ORCID v3 wraps emails under {"email": [...]} or {"emails": {"email": [...]}}
            entries = email_data.get("email") or (email_data.get("emails") or {}).get("email") or []
            if not isinstance(entries, list):
                entries = []
            for entry in entries:
                addr = entry.get("email")
                if addr:
                    return addr, orcid_id
    except Exception as e:
        print(f"  ORCID lookup error: {e}")
    return None, None


def enrich_pi_contact(paper):
    """Resolve full name and email for the PI. Updates paper dict in-place.

    Strategy (in order):
    1. PubMed full-XML efetch  — extracts email from affiliation strings
    2. CrossRef                — corresponding-author email via DOI
    3. ORCID public API        — searches by name + institution, reads public email
    """
    pid = paper.get("id", "")

    pmid = _pmid_from_paper_id(pid)
    if pmid:
        full_name, email = _pubmed_efetch_pi(pmid)
        if full_name:
            paper.setdefault("pi_full_name", full_name)
        if email:
            paper.setdefault("pi_email", email)
        if paper.get("pi_full_name") or paper.get("pi_email"):
            if paper.get("pi_email"):
                return  # have both name and email — done

    # CrossRef: try DOI URL for corresponding-author email
    url = paper.get("url", "")
    if "doi.org/" in url and not paper.get("pi_email"):
        doi = url.split("doi.org/", 1)[-1].rstrip("/")
        email = _crossref_pi_email(doi)
        if email:
            paper["pi_email"] = email
            return

    # ORCID: search by PI name + HUJI affiliation for a public email
    if not paper.get("pi_email"):
        name = paper.get("pi_full_name") or paper.get("pi", "")
        if name:
            email, _ = _orcid_lookup(name)
            if email:
                paper["pi_email"] = email


# ── Fetchers ───────────────────────────────────────────────────────────────────

_PUBMED_MONTHS = {
    "jan": "01", "feb": "02", "mar": "03", "apr": "04", "may": "05", "jun": "06",
    "jul": "07", "aug": "08", "sep": "09", "oct": "10", "nov": "11", "dec": "12",
}

def _pubmed_pub_date(article):
    """Build the most precise ISO date available from a PubmedArticle's <PubDate>."""
    year = article.findtext(".//PubDate/Year", "")
    month = article.findtext(".//PubDate/Month", "")
    day = article.findtext(".//PubDate/Day", "")
    if not year:
        return article.findtext(".//PubDate/MedlineDate", "")[:4]
    if month:
        month = month.strip().lower()
        month = _PUBMED_MONTHS.get(month[:3], month if month.isdigit() else "")
    if year and month and day:
        return f"{year}-{month.zfill(2)}-{day.zfill(2)}"
    if year and month:
        return f"{year}-{month.zfill(2)}"
    return year

def _pubmed_entrez_date(article):
    """Date the record was added to PubMed (YYYY-MM-DD), or ''."""
    for status in ("entrez", "pubmed"):
        for d in article.findall(".//PubmedData/History/PubMedPubDate"):
            if d.get("PubStatus") == status and d.findtext("Year") and d.findtext("Month") and d.findtext("Day"):
                return f"{d.findtext('Year')}-{d.findtext('Month').zfill(2)}-{d.findtext('Day').zfill(2)}"
    return ""


def _paper_date(article):
    """Official publication date; PubMed's entrez date only as a fallback.

    The publication date is used when it's a full day (YYYY-MM-DD). When it's
    missing, only year/month (which would read as the 1st of the month) or in
    the future, fall back to the date the record was added to PubMed.
    """
    pub = _pubmed_pub_date(article)
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", pub or "") and pub <= today_str():
        return pub   # (a future issue date, e.g. "Nov 1" on an Oct paper, falls through)
    return _pubmed_entrez_date(article) or pub


def fetch_pubmed(max_results=MAX_RESULTS):
    base = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
    # The *search window* uses EDAT (date added to PubMed), not PDAT: PDAT is
    # often month-only ("2026 Sep" = Sep 1), so a 7-day PDAT window silently
    # skips most papers. EDAT puts each paper in exactly one window; +3 days of
    # overlap guards against a missed run (known ids/titles dedupe the repeats).
    # The date *stored on the paper* is still the official publication date —
    # see _paper_date().
    since = days_ago(DAYS_BACK + 3)
    query = (
        '("Hebrew University"[Affiliation] OR "Hadassah"[Affiliation]) '
        f'AND ("{since}"[EDAT] : "{today_str()}"[EDAT])'
    )
    # HUJI+Hadassah yield ~70-120 PubMed records a week, so the old per-source
    # cap of 50 dropped a third of them. Always ask for plenty.
    r = requests.get(f"{base}/esearch.fcgi", params={
        "db": "pubmed", "term": query,
        "retmax": max(max_results, 2000), "retmode": "json",
    }, timeout=20)
    r.raise_for_status()
    ids = r.json().get("esearchresult", {}).get("idlist", [])
    if not ids:
        return []

    # Use efetch (full XML) so we have per-author affiliations for HUJI validation.
    # POST in batches — a few hundred ids overflow a GET URL.
    xml_parts = []
    for i in range(0, len(ids), 100):
        r2 = requests.post(f"{base}/efetch.fcgi", data={
            "db": "pubmed", "id": ",".join(ids[i:i + 100]), "rettype": "xml", "retmode": "xml",
        }, timeout=60)
        r2.raise_for_status()
        xml_parts.append(ET.fromstring(r2.text))
        time.sleep(0.4)
    root = ET.Element("root")
    for part in xml_parts:
        root.extend(part.findall(".//PubmedArticle"))

    papers = []
    for article in root.findall(".//PubmedArticle"):
        uid = article.findtext(".//PMID", "")
        title = article.findtext(".//ArticleTitle", "")
        journal = article.findtext(".//Journal/Title", "") or article.findtext(".//MedlineTA", "")
        pub_date = _paper_date(article)

        # Collect per-author affiliations for HUJI validation
        author_affs = []
        all_authors = []
        for a in article.findall(".//AuthorList/Author"):
            last = a.findtext("LastName", "")
            fore = a.findtext("ForeName", "") or a.findtext("Initials", "")
            name = f"{fore} {last}".strip() if fore else last
            if name:
                all_authors.append(name)
            affs = [el.text or "" for el in a.findall(".//AffiliationInfo/Affiliation")]
            author_affs.append(affs)

        # Require last author or majority to be HUJI-affiliated
        if not is_huji_paper(author_affs):
            continue

        pi = ""
        pi_affiliation = ""
        for name, affs in reversed(list(zip(all_authors, author_affs))):
            if any(h.lower() in af.lower() for h in HUJI_AFFILIATIONS for af in affs):
                pi = name
                pi_affiliation = "; ".join(a for a in affs if a)
                break
        if not pi and all_authors:
            pi = all_authors[-1]
            pi_affiliation = "; ".join(a for a in author_affs[-1] if a) if author_affs else ""

        papers.append({
            "id":       f"pubmed_{uid}",
            "title":    title,
            "abstract": "",
            "authors":  all_authors,
            "journal":  journal,
            "date":     pub_date,
            "url":      f"https://pubmed.ncbi.nlm.nih.gov/{uid}/",
            "source":   "PubMed",
            "pi":       pi,
            "pi_affiliation": pi_affiliation,
        })
    return papers


def fetch_europepmc(max_results=MAX_RESULTS):
    since = days_ago(DAYS_BACK + 3)   # small overlap; known ids/titles dedupe repeats
    query = (
        '(AFF:"Hebrew University of Jerusalem" OR AFF:"Hadassah") '
        f'AND FIRST_PDATE:[{since} TO {today_str()}]'
    )
    r = requests.get("https://www.ebi.ac.uk/europepmc/webservices/rest/search", params={
        "query": query, "resultType": "core",
        "pageSize": min(max(max_results, 500), 1000), "format": "json",
    }, timeout=20)
    r.raise_for_status()
    items = r.json().get("resultList", {}).get("result", [])
    papers = []
    for item in items:
        all_author_objs = (item.get("authorList") or {}).get("author", [])
        all_authors = []
        for a in all_author_objs:
            name = f"{a.get('firstName','')} {a.get('lastName','')}".strip()
            if name:
                all_authors.append(name)
        # Build per-author affiliation lists for HUJI validation
        author_affs = [
            [x.get("affiliation", "") for x in
             (a.get("authorAffiliationDetailsList") or {}).get("authorAffiliation", [])]
            for a in all_author_objs
        ]
        if not is_huji_paper(author_affs):
            continue

        # Find last HUJI-affiliated author as PI
        pi = ""
        pi_affiliation = ""
        for a, affs in reversed(list(zip(all_author_objs, author_affs))):
            if any(h.lower() in af.lower() for h in HUJI_AFFILIATIONS for af in affs):
                pi = f"{a.get('firstName','')} {a.get('lastName','')}".strip()
                pi_affiliation = "; ".join(x for x in affs if x)
                break
        if not pi and all_authors:
            pi = all_authors[-1]
            pi_affiliation = "; ".join(x for x in author_affs[-1] if x) if author_affs else ""
        papers.append({
            "id":       f"epmc_{item.get('id','')}",
            "title":    item.get("title", ""),
            "abstract": item.get("abstractText", ""),
            "authors":  all_authors,
            "journal":  item.get("journalTitle", ""),
            "date":     item.get("firstPublicationDate", ""),
            "url":      f"https://europepmc.org/article/{item.get('source','')}/{item.get('id','')}",
            "source":   "Europe PMC",
            "pi":       pi,
            "pi_affiliation": pi_affiliation,
        })
    return papers


def fetch_semantic_scholar(max_results=MAX_RESULTS):
    r = requests.get("https://api.semanticscholar.org/graph/v1/paper/search", params={
        "query": "Hebrew University of Jerusalem",
        "fields": "title,abstract,authors,year,venue,externalIds,publicationDate,authors.affiliations",
        "limit": max_results,
    }, timeout=20)
    r.raise_for_status()
    since = days_ago(DAYS_BACK)
    papers = []
    for item in r.json().get("data", []):
        pub_date = item.get("publicationDate") or f"{item.get('year','')}-01-01"
        if pub_date < since:
            continue
        all_author_objs = item.get("authors") or []
        all_authors = [a.get("name", "") for a in all_author_objs]
        author_affs = [a.get("affiliations") or [] for a in all_author_objs]

        if not is_huji_paper(author_affs):
            continue

        pid = item.get("paperId", "")
        ext = item.get("externalIds") or {}
        url = (f"https://doi.org/{ext['DOI']}" if ext.get("DOI")
               else f"https://www.semanticscholar.org/paper/{pid}")

        # Find last HUJI-affiliated author as PI
        pi = ""
        pi_affiliation = ""
        for a, affs in reversed(list(zip(all_author_objs, author_affs))):
            if any(h.lower() in (aff or "").lower() for h in HUJI_AFFILIATIONS for aff in affs):
                pi = a.get("name", "")
                pi_affiliation = "; ".join(aff for aff in affs if aff)
                break
        if not pi and all_authors:
            pi = all_authors[-1]
            pi_affiliation = "; ".join(aff for aff in author_affs[-1] if aff) if author_affs else ""
        papers.append({
            "id":       f"ss_{pid}",
            "title":    item.get("title", ""),
            "abstract": item.get("abstract", "") or "",
            "authors":  all_authors,
            "journal":  item.get("venue", ""),
            "date":     pub_date,
            "url":      url,
            "source":   "Semantic Scholar",
            "pi":       pi,
            "pi_affiliation": pi_affiliation,
        })
    return papers

# ── Gemini Evaluation ──────────────────────────────────────────────────────────

META_PROMPT = """You are a life-science and deep-tech investment analyst.
Evaluate this paper from Hebrew University of Jerusalem researchers
for relevance to emerging commercial opportunities in biotech, medtech,
agritech, materials, clean energy, or AI/software tools for science.

Title: {title}
Abstract: {abstract}

Return a JSON object (no markdown) with these exact keys:
- summary: 2-sentence plain-English summary
- opportunity: 1-sentence commercial angle
- fields: list of 1-4 tags from: {fields}
"""

PARAM_PROMPT = """You are a life-science and deep-tech investment analyst.
Score this paper on ONE specific dimension only.

Dimension: {param_name}
Definition: {param_desc}

Title: {title}
Abstract: {abstract}

Use the full 1-10 scale. Scores of 8-10 are appropriate for clearly protectable,
clinically or industrially relevant, platform-enabling, or near-market work;
do not reserve 8-10 only for already-marketed products.

Return a JSON object (no markdown) with exactly these keys:
- score: integer 1-10 (10 = excellent on this dimension)
- reason: 1-2 sentence explanation for the score on this specific dimension
"""

# Independent of the 50-point composite above — screens for High-Throughput
# Screening (HTS) collaboration fitness: a specific new molecule/target,
# linked to a disease, with a testable assay. Never summed into `score`.
HTS_PROMPT = """You are a translational-science analyst screening papers for
High-Throughput Screening (HTS) collaboration potential.

Determine whether this paper:
1. Identifies a SPECIFIC new molecule or target (not a vague pathway/gene family)
2. Links that molecule/target to a specific disease or condition
3. Describes an assay or method that could test/measure the molecule/target's effect

Title: {title}
Abstract: {abstract}

Score 1-10 for HTS collaboration fitness:
- 8-10: all three elements clearly present (named target, disease link, testable assay)
- 4-7: two of three present, or all three present but vaguely
- 1-3: fewer than two elements present, or purely descriptive/review work

Return a JSON object (no markdown) with exactly these keys:
- hts_score: integer 1-10
- hts_reason: 1-2 sentence explanation citing which of the 3 elements are/aren't present
"""

# Single strength-ordered chain, used for every call (meta, per-param, and
# the researcher-level summary) — the strongest model is always tried
# first, falling through to weaker models only on failure:
#
#   gemma-4-31b-it (31B dense, #3 on the Arena leaderboard; BenchLM has it
#   beating gemini-3.1-flash-lite 62-49 across benchmark categories)
#     > gemma-4-26b-a4b-it (26B MoE, ~3.8B active/token, #6 Arena)
#       > gemini-3.1-flash-lite (cost/speed tier — its only edge is
#         latency/context window, not quality)
#         > groq openai/gpt-oss-20b (weakest — last resort only)
#
# An earlier version of this chain split into two tiers (strong-first for
# meta/summary calls, flash-lite-first for the high-volume per-param calls)
# to spread load off Gemma. That's intentionally reverted: Gemma is the
# best model available here, so every call prefers it regardless of volume;
# only fall back when it actually fails. Gemma's real reliability problem
# (frequent 500/503/504 from Google's side on the newly-launched Gemma 4
# endpoints) is mitigated instead via thinking_level=minimal, throttling,
# and cooldown-not-permanent-ban (see below) — and via reeval_to_gemma()
# which upgrades any paper that had to fall back, once capacity frees up.
#
# (gemma-3-27b-it and gemma-4-4b-it were dropped after confirming via live
# runs that they 404 on every single call — pure dead latency in the chain.)
STRONG_MODEL_CANDIDATES = [
    os.environ.get("GEMINI_MODEL", "gemma-4-31b-it"),
    "gemma-4-26b-a4b-it",
    "gemini-3.1-flash-lite",
]
GEMMA_ONLY_CANDIDATES = [
    os.environ.get("GEMINI_MODEL", "gemma-4-31b-it"),
    "gemma-4-26b-a4b-it",
]
EVAL_MODEL_CANDIDATES = STRONG_MODEL_CANDIDATES  # back-compat alias

# Minimum seconds between two calls to the SAME model, sized to each model's
# documented free-tier RPM with headroom. Each paper needs 6 calls (1 meta +
# 5 score dimensions); without this, calls fired every ~0.4s ran at ~150/min —
# ~10x over every one of these models' real limits — which is what was
# actually causing the "500/504" errors and the 429s, not genuine exhaustion
# of a generous quota. Confirmed live: once all models got banned from
# overload, every paper after that point in a run failed outright.
_MIN_CALL_INTERVAL = {
    "gemma-4-31b-it":        4.5,   # ~15 RPM free tier
    "gemma-4-26b-a4b-it":    4.5,   # ~15 RPM free tier
    "gemini-3.1-flash-lite": 4.5,   # ~15 RPM free tier
    "groq":                  2.2,   # ~30 RPM free tier
}
_last_call_time = {}   # model_id -> time.monotonic() of last call, for throttling

def _throttle(model_key):
    min_interval = _MIN_CALL_INTERVAL.get(model_key, 0.4)
    last = _last_call_time.get(model_key, 0)
    wait = min_interval - (time.monotonic() - last)
    if wait > 0:
        time.sleep(wait)
    _last_call_time[model_key] = time.monotonic()

_last_good_idx = {}        # chain name -> index of the model that worked last in that chain
_cooldown_until = {}       # model_id -> time.monotonic() before which it's skipped (shared across chains)
_fail_streak = {}          # model_id -> consecutive fail count, resets on any success (shared across chains)
_COOLDOWN_SECONDS = 90     # bench a misbehaving model for a while, not the whole run —
                            # transient overload/500s recover; a permanent ban just
                            # dumps 100% of traffic onto whatever's left, which then
                            # overloads too (this is exactly what happened live).

# Gemma 4's "thinking"/extended-reasoning mode adds real latency, which is a
# likely contributor to the live 504 DEADLINE_EXCEEDED errors (Google's own
# guidance: 504s on reasoning models are typically fixed by cutting response
# time). thinking_level="minimal" turns that off. include_thoughts=False is
# reportedly silently ignored by this model — thinking_level is what actually
# works. Built once and reused; if the installed google-genai SDK is too old
# to have ThinkingConfig, this degrades to plain calls instead of crashing.
try:
    _GEMMA_GEN_CONFIG = types.GenerateContentConfig(
        thinking_config=types.ThinkingConfig(thinking_level="minimal")
    )
except Exception as e:
    print(f"  (thinking_level config unavailable in this SDK, calling Gemma without it: {e})")
    _GEMMA_GEN_CONFIG = None

def _call_gemini(prompt, allow_groq=True, candidates=None, chain="strong"):
    """Call a model fallback chain and return (parsed_json, model_id).

    `candidates` selects which strength tier to try first (defaults to
    STRONG_MODEL_CANDIDATES); `chain` is just a label so each tier remembers
    its own last-good-model index independently. Cooldowns/fail-streaks are
    shared across chains since they key off the actual model_id — a model
    cooling down for one caller is cooling down for both. Groq is only a
    last resort and only when allow_groq is True. model_id is the identifier
    of whichever model actually produced the answer — Groq answers are
    tagged ``groq:<model>`` so callers can tell a Gemma score from a Groq
    score and later re-score the Groq ones on Gemma.
    """
    if candidates is None:
        candidates = STRONG_MODEL_CANDIDATES
    last_err = None
    n = len(candidates)
    for wait_round in range(2):
        now = time.monotonic()
        start_idx = _last_good_idx.get(chain, 0)
        attempted = False
        for offset in range(n):
            idx = (start_idx + offset) % n
            model_id = candidates[idx]
            if _cooldown_until.get(model_id, 0) > now:
                continue
            attempted = True
            _throttle(model_id)
            try:
                if "gemma" in model_id and _GEMMA_GEN_CONFIG is not None:
                    resp = client.models.generate_content(
                        model=model_id, contents=prompt, config=_GEMMA_GEN_CONFIG)
                else:
                    resp = client.models.generate_content(model=model_id, contents=prompt)
                text = re.sub(r"^```(?:json)?\s*", "", resp.text.strip())
                text = re.sub(r"\s*```$", "", text)
                data = json.loads(text)
                _last_good_idx[chain] = idx
                _fail_streak[model_id] = 0
                return data, model_id
            except Exception as e:
                last_err = e
                is_rate_limit = "429" in str(e) or "RESOURCE_EXHAUSTED" in str(e)
                print(f"    {model_id} failed ({'rate limit' if is_rate_limit else 'error'}): {e}")
                if is_rate_limit:
                    time.sleep(2)
                _fail_streak[model_id] = _fail_streak.get(model_id, 0) + 1
                if _fail_streak[model_id] >= 3:
                    _cooldown_until[model_id] = time.monotonic() + _COOLDOWN_SECONDS
                    print(f"    {model_id} failed 3x in a row — cooling down {_COOLDOWN_SECONDS}s")
        if attempted or wait_round == 1:
            break
        # Every candidate is cooling down simultaneously (easy to hit when a
        # chain has only 2 entries, e.g. GEMMA_ONLY_CANDIDATES) — wait out the
        # shortest cooldown and retry once instead of instantly failing this
        # call and every other one behind it in the same run (that cascade is
        # what left a stable tail of papers permanently un-scored by Gemma
        # across many daily reeval runs).
        wait = min((_cooldown_until.get(c, 0) for c in candidates), default=0) - time.monotonic()
        wait = min(wait, _COOLDOWN_SECONDS)  # defensive cap — cooldowns are never set longer than this
        if wait > 0:
            print(f"    all {n} candidate(s) cooling down — waiting {wait:.0f}s before retry")
            time.sleep(wait + 1)
    if allow_groq and GROQ_API_KEY:
        try:
            _throttle("groq")
            data = _call_groq(prompt)
            print(f"    {GROQ_MODEL} (groq) succeeded")
            return data, f"groq:{GROQ_MODEL}"
        except Exception as e:
            print(f"    {GROQ_MODEL} (groq) failed: {e}")
            last_err = e
    if last_err is None:
        last_err = RuntimeError("all Gemini models are marked dead this run and Groq is unavailable")
    raise last_err

def _call_groq(prompt):
    r = requests.post(
        "https://api.groq.com/openai/v1/chat/completions",
        headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
        json={
            "model": GROQ_MODEL,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.3,
            "reasoning_effort": "low",   # gpt-oss is a reasoning model; keep it fast and cheap
        },
        timeout=60,
    )
    r.raise_for_status()
    text = r.json()["choices"][0]["message"]["content"].strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    return json.loads(text)

def _summarize_eval_model(models):
    """Collapse the per-call model ids used for one paper into a single label.

    Returns the most common model. If any call fell back to Groq, the paper is
    labelled with that Groq id so ``--reeval-groq`` can find and re-score it on
    Gemma once quota is available.
    """
    if not models:
        return ""
    groq = [m for m in models if m.startswith("groq:")]
    if groq:
        return groq[0]
    return max(set(models), key=models.count)


MAX_DIM_ATTEMPTS = 3
SCORE_DIM_NAMES = [n for n, _ in SCORE_PARAMS]


def _score_dimension(param_name, param_desc, title, abstract, allow_groq, candidates):
    """Score ONE dimension, retrying on failure. Returns ({score, reason}, model)
    or (None, None) if every attempt failed."""
    for attempt in range(1, MAX_DIM_ATTEMPTS + 1):
        try:
            data, model = _call_gemini(PARAM_PROMPT.format(
                param_name=param_name, param_desc=param_desc,
                title=title, abstract=abstract,
            ), allow_groq=allow_groq, candidates=candidates, chain="strong")
            s = max(1, min(10, int(data.get("score", 5))))
            return {"score": s, "reason": data.get("reason", "")}, model
        except Exception as e:
            print(f"  Gemini error ({param_name}, attempt {attempt}/{MAX_DIM_ATTEMPTS}): {e}")
            if attempt < MAX_DIM_ATTEMPTS:
                time.sleep(5 * attempt)
    return None, None


def missing_dimensions(paper):
    bd = paper.get("score_breakdown") or {}
    return [n for n in SCORE_DIM_NAMES if n not in bd]


def complete_missing_dimensions(paper):
    """Score ONLY the dimensions a paper is missing, on Gemma, and merge them
    into its existing breakdown; the composite becomes the sum of all scored
    dimensions. Dimensions that fail again are left missing (progress kept), so
    it is safe to run repeatedly. Needs paper["abstract"] to be set by the
    caller. Returns the number of dimensions filled.
    """
    abstract = (paper.get("abstract") or "").strip() or "(no abstract available)"
    abstract = abstract[:1200]
    bd = dict(paper.get("score_breakdown") or {})
    filled = 0
    for param_name, param_desc in SCORE_PARAMS:
        if param_name in bd:
            continue
        entry, _model = _score_dimension(param_name, param_desc, paper["title"], abstract,
                                         False, GEMMA_ONLY_CANDIDATES)
        if entry is None:
            continue
        bd[param_name] = entry
        filled += 1
        time.sleep(0.4)
    if filled:
        paper["score_breakdown"] = bd
        paper["score"] = sum(v["score"] for v in bd.values())
    return filled


def complete_missing_dimensions_papers(papers, on_checkpoint=None, checkpoint_every=20):
    """Fill missing score dimensions on every paper that has some. Only
    Gemma-scored papers are touched, so the filled dimensions come from the same
    model family as the rest (non-Gemma ones are re-scored whole by reeval).
    Returns the number of papers changed."""
    targets = [p for p in papers
               if missing_dimensions(p) and _is_gemma_model(p.get("eval_model", ""))]
    print(f"  {len(targets)} Gemma-scored paper(s) with missing score dimensions "
          f"({sum(len(missing_dimensions(p)) for p in targets)} dimension(s) to fill).")
    changed = 0
    for i, p in enumerate(targets):
        print(f"  [{i+1}/{len(targets)}] complete: {p.get('title','')[:70]} "
              f"(missing {', '.join(missing_dimensions(p))})")
        before = p.get("score", 0)
        p["abstract"] = _fetch_abstract_for_paper(p)
        filled = complete_missing_dimensions(p)
        p.pop("abstract", None)
        if filled:
            changed += 1
            print(f"      filled {filled} → score {before} → {p['score']}"
                  + ("" if not missing_dimensions(p) else f" (still missing {len(missing_dimensions(p))})"))
        else:
            print("      nothing filled — leaving as-is")
        if on_checkpoint and changed and (i + 1) % checkpoint_every == 0:
            print(f"  [checkpoint: {i+1}/{len(targets)}]")
            on_checkpoint()
    print(f"  Completed {changed}/{len(targets)} papers.")
    return changed


def evaluate_paper(paper, allow_groq=True, force_model=None, candidates=None,
                   allow_partial=True):
    """Score a paper. Every call prefers the strongest model (Gemma) first,
    falling through the candidate list only on failure.

    candidates overrides the default STRONG_MODEL_CANDIDATES chain — e.g.
    GEMMA_ONLY_CANDIDATES for reeval_to_gemma(), where falling through to
    gemini-3.1-flash-lite would defeat the point of the re-eval.

    allow_partial: when a dimension still fails after retries, a NEW paper may
    be saved with the dimensions it has (complete_missing_dimensions() fills the
    rest on the next daily run). Re-scores that would REPLACE an existing score
    must pass False, so a complete score is never swapped for a partial one.

    force_model pins every call in this evaluation to exactly one model with
    no fallback at all — used only by model_comparison_pilot.py to see what
    each model independently produces for the same paper. Pass a Gemini/Gemma
    model id, or ``"groq:<model>"`` to force Groq.
    """
    abstract = paper.get("abstract", "").strip() or "(no abstract available)"
    truncated = abstract[:1200]
    models_used = []

    if force_model is not None:
        is_groq_force = force_model.startswith("groq:")
        eval_candidates = [] if is_groq_force else [force_model]
        eval_allow_groq = True if is_groq_force else False
    else:
        eval_candidates = candidates if candidates is not None else STRONG_MODEL_CANDIDATES
        eval_allow_groq = allow_groq

    # 1. Meta: summary, opportunity, fields
    try:
        meta, meta_model = _call_gemini(META_PROMPT.format(
            title=paper["title"], abstract=truncated, fields=json.dumps(FIELD_TAGS),
        ), allow_groq=eval_allow_groq, candidates=eval_candidates, chain="strong")
        models_used.append(meta_model)
    except Exception as e:
        print(f"  Gemini error (meta): {e}")
        return None
    time.sleep(0.4)

    # 2. Per-parameter scoring (separate call each). A failed dimension is
    # retried; a composite built from fewer than all five dimensions counts the
    # missing ones as 0, which silently lowered scores (see
    # complete_missing_dimensions()), so partial results are only kept for NEW
    # papers (allow_partial) and are completed later.
    breakdown = {}
    for param_name, param_desc in SCORE_PARAMS:
        entry, param_model = _score_dimension(
            param_name, param_desc, paper["title"], truncated,
            eval_allow_groq, eval_candidates)
        if entry is None:
            print(f"  Dimension {param_name} failed after {MAX_DIM_ATTEMPTS} attempts.")
            if not allow_partial:
                print("  Incomplete evaluation — not replacing the existing score.")
                return None
            continue
        breakdown[param_name] = entry
        models_used.append(param_model)
        time.sleep(0.4)

    if not breakdown:
        return None

    composite = sum(v["score"] for v in breakdown.values())  # total out of 50
    return {
        "score":           composite,
        "summary":         fix_encoding(meta.get("summary", "")),
        "opportunity":     fix_encoding(meta.get("opportunity", "")),
        "fields":          meta.get("fields", []),
        "score_breakdown": breakdown,
        "eval_model":      _summarize_eval_model(models_used),
    }


def evaluate_hts_suitability(paper, allow_groq=True, candidates=None):
    """Independent 1-10 HTS-collaboration-fitness score — never summed into
    the 50-point composite from evaluate_paper(). Same model chain/throttling,
    via its own _call_gemini chain label so it doesn't interfere with the
    'strong' chain's round-robin bookkeeping."""
    abstract = paper.get("abstract", "").strip() or "(no abstract available)"
    truncated = abstract[:1200]
    eval_candidates = candidates if candidates is not None else STRONG_MODEL_CANDIDATES
    try:
        data, model = _call_gemini(HTS_PROMPT.format(
            title=paper["title"], abstract=truncated,
        ), allow_groq=allow_groq, candidates=eval_candidates, chain="hts")
    except Exception as e:
        print(f"  Gemini error (hts): {e}")
        return None
    s = max(1, min(10, int(data.get("hts_score", 1))))
    return {
        "hts_score":      s,
        "hts_reason":     fix_encoding(data.get("hts_reason", "")),
        "hts_eval_model": model,
    }

# ── HTML Generation ────────────────────────────────────────────────────────────

HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1.0"/>
<title>HUJI Research Monitor</title>
<style>
  /* Yissum brand palette (teal / navy) — light by default */
  :root {{
    --bg:#eef1f4; --card:#ffffff; --card2:#f0faf8;
    --accent:#159a8a; --accent2:#0f7d70; --accent3:#1155a6;
    --text:#1f2d3d; --muted:#6b7c8f; --faint:#cbd5e0;
    --border:#e2e8f0; --tag-bg:#e9f6f3;
    --green:#16a34a; --yellow:#b45309; --red:#dc2626;
    --green-bg:#dcfce7; --yellow-bg:#fef9c3; --red-bg:#fee2e2;
    --shadow:0 4px 24px rgba(27,42,74,.08);
    --header-bg:linear-gradient(135deg,#0f7d70 0%,#159a8a 100%);
    --header-border:rgba(255,255,255,.18);
    --header-shadow:0 2px 16px rgba(21,154,138,.28);
    --header-h1:#ffffff; --header-subtitle:rgba(255,255,255,.85);
    --controls-bg:linear-gradient(to bottom,rgba(240,250,248,.95),transparent);
  }}
  [data-theme=dark] {{
    --bg:#0b1220; --card:#111d2e; --card2:#16273a;
    --accent:#2bb6a4; --accent2:#7fd8cc; --accent3:#38bdf8;
    --text:#dde4f0; --muted:#7a8ba0; --faint:#334155;
    --border:#22344a; --tag-bg:#123028;
    --green:#34d399; --yellow:#fbbf24; --red:#f87171;
    --green-bg:#052e1c; --yellow-bg:#2d1f02; --red-bg:#2a0a0a;
    --shadow:0 4px 24px rgba(0,0,0,.45);
    --header-bg:linear-gradient(135deg,#0b2b28 0%,#0f3d38 100%);
    --header-border:var(--border);
    --header-shadow:0 2px 16px rgba(0,0,0,.4);
    --header-h1:var(--accent2); --header-subtitle:var(--muted);
    --controls-bg:linear-gradient(to bottom,rgba(17,29,46,.9),transparent);
  }}
  *{{box-sizing:border-box;margin:0;padding:0}}
  body{{background:var(--bg);color:var(--text);font-family:'Segoe UI',system-ui,sans-serif;min-height:100vh}}

  /* ── Header ── */
  header{{
    background:var(--header-bg);
    border-bottom:1px solid var(--header-border);
    padding:14px 24px;display:flex;align-items:center;gap:14px;flex-wrap:wrap;
    box-shadow:var(--header-shadow);
  }}
  .logo{{width:34px;height:34px;border-radius:8px;
    background:linear-gradient(135deg,var(--accent) 0%,var(--accent3) 100%);
    display:flex;align-items:center;justify-content:center;
    font-size:.75rem;font-weight:900;color:#fff;letter-spacing:-.5px;flex-shrink:0}}
  /* Yissum + Hebrew University logo lockup on a white plate (readable on the teal header) */
  .brand-lockup{{display:flex;align-items:center;gap:12px;background:#fff;
    border-radius:10px;padding:7px 14px;box-shadow:0 1px 6px rgba(0,0,0,.12);flex-shrink:0}}
  .brand-lockup img{{display:block;width:auto}}
  .brand-lockup .bl-y{{height:30px}}
  .brand-lockup .bl-h{{height:28px}}
  .brand-lockup .bl-divider{{width:1px;height:26px;background:#d5dde3}}
  .header-title{{display:flex;flex-direction:column;gap:1px}}
  header h1{{font-size:1.1rem;font-weight:700;color:var(--header-h1);letter-spacing:-.01em}}
  header .subtitle{{font-size:.72rem;color:var(--header-subtitle)}}
  .header-links{{display:flex;gap:6px;margin-left:auto;flex-wrap:wrap;align-items:center}}
  .header-link{{
    padding:5px 11px;border-radius:6px;
    border:1px solid rgba(255,255,255,.25);background:rgba(255,255,255,.12);
    color:rgba(255,255,255,.85);font-size:.72rem;text-decoration:none;
    transition:all .18s;white-space:nowrap
  }}
  .header-link:hover{{background:rgba(255,255,255,.25);border-color:rgba(255,255,255,.5);color:#fff}}
  [data-theme=dark] .header-link{{border-color:var(--border);background:rgba(255,255,255,.04);color:var(--muted)}}
  [data-theme=dark] .header-link:hover{{background:var(--accent);border-color:var(--accent);color:#fff;box-shadow:0 0 12px rgba(124,111,247,.4)}}

  /* ── Controls ── */
  .controls{{
    padding:14px 24px 10px;display:flex;flex-direction:column;gap:10px;
    background:var(--controls-bg);
    border-bottom:1px solid var(--border);
  }}
  .row{{display:flex;align-items:center;gap:8px;flex-wrap:wrap}}
  .row label{{font-size:.68rem;color:var(--muted);min-width:48px;text-transform:uppercase;letter-spacing:.07em;font-weight:600}}
  .chip{{
    padding:4px 11px;border-radius:999px;border:1px solid var(--border);
    background:var(--tag-bg);color:var(--muted);font-size:.72rem;cursor:pointer;
    transition:all .15s;
  }}
  .chip:hover{{background:var(--faint);color:var(--text);border-color:var(--accent)}}
  .chip.active{{background:var(--accent);border-color:var(--accent);color:#fff;box-shadow:0 0 10px rgba(124,111,247,.35)}}
  .search-wrap{{position:relative;flex:1}}
  .search-icon{{position:absolute;left:11px;top:50%;transform:translateY(-50%);color:var(--muted);font-size:.85rem;pointer-events:none}}
  input[type=text]{{
    width:100%;background:var(--card2);border:1px solid var(--border);border-radius:8px;
    padding:8px 14px 8px 32px;color:var(--text);font-size:.85rem;outline:none;transition:border-color .18s
  }}
  input[type=text]:focus{{border-color:var(--accent);box-shadow:0 0 0 3px rgba(124,111,247,.15)}}
  .sort-select{{
    background:var(--card2);border:1px solid var(--border);border-radius:8px;
    padding:8px 12px;color:var(--text);font-size:.82rem;cursor:pointer;outline:none
  }}
  .search-row{{display:flex;gap:8px}}

  /* ── Grid ── */
  .grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(360px,1fr));gap:16px;padding:16px 24px 40px}}
  .count{{font-size:.78rem;color:var(--muted);padding:10px 24px 2px;letter-spacing:.02em}}

  /* ── Card ── */
  .card{{
    background:var(--card);border:1px solid var(--border);border-radius:14px;
    padding:18px;display:flex;flex-direction:column;gap:10px;
    transition:border-color .2s,box-shadow .2s,transform .15s;
    position:relative;overflow:hidden;
  }}
  .card::before{{
    content:'';position:absolute;inset:0;border-radius:14px;
    background:linear-gradient(135deg,rgba(124,111,247,.06) 0%,transparent 60%);
    opacity:0;transition:opacity .25s;pointer-events:none
  }}
  .card:hover{{border-color:var(--accent);box-shadow:0 6px 28px rgba(0,0,0,.5),0 0 0 1px rgba(124,111,247,.2);transform:translateY(-1px)}}
  .card:hover::before{{opacity:1}}
  /* Deep-link target (papers_reader.html?paper=<id>) — highlighted on arrival */
  .card.deep-focus{{border-color:var(--accent);box-shadow:0 0 0 3px rgba(124,111,247,.45),0 6px 28px rgba(0,0,0,.5);animation:deepPulse 2.4s ease-out 1}}
  @keyframes deepPulse{{0%{{box-shadow:0 0 0 6px rgba(124,111,247,.7)}}100%{{box-shadow:0 0 0 3px rgba(124,111,247,.45)}}}}

  .card-header{{display:flex;justify-content:space-between;align-items:flex-start;gap:10px}}
  .title{{font-size:.88rem;font-weight:600;line-height:1.45;color:var(--text);flex:1}}
  .score-badge{{
    flex-shrink:0;display:flex;flex-direction:column;align-items:center;justify-content:center;
    min-width:52px;padding:5px 6px;border-radius:10px;font-weight:800;gap:1px
  }}
  .score-num{{font-size:1rem;line-height:1}}
  .score-denom{{font-size:.6rem;opacity:.7;line-height:1}}
  .score-high{{background:var(--green-bg);color:var(--green);border:1px solid rgba(52,211,153,.25)}}
  .score-mid{{background:var(--yellow-bg);color:var(--yellow);border:1px solid rgba(251,191,36,.25)}}
  .score-low{{background:var(--red-bg);color:var(--red);border:1px solid rgba(248,113,113,.25)}}
  .score-total{{background:rgba(124,111,247,.12);color:var(--accent);border:1px solid rgba(124,111,247,.25)}}
  .r-badges{{display:flex;flex-direction:column;gap:6px;align-items:flex-end;flex-shrink:0}}

  .meta-row{{display:flex;align-items:center;gap:6px;flex-wrap:wrap}}
  .meta{{font-size:.72rem;color:var(--muted)}}
  .authors-toggle{{color:var(--accent3);cursor:pointer;text-decoration:underline;text-underline-offset:2px}}
  .source-badge{{
    font-size:.62rem;padding:1px 7px;border-radius:4px;font-weight:600;letter-spacing:.03em;
    background:rgba(56,189,248,.12);color:var(--accent3);border:1px solid rgba(56,189,248,.2)
  }}
  .model-badge{{
    font-size:.6rem;padding:1px 7px;border-radius:4px;font-weight:600;letter-spacing:.02em;
    background:var(--tag-bg);color:var(--muted);border:1px solid var(--faint)
  }}
  .model-badge.model-groq{{background:var(--yellow-bg);color:var(--yellow);border-color:rgba(251,191,36,.3)}}
  .model-badge.model-gemma{{background:var(--green-bg);color:var(--green);border-color:rgba(52,211,153,.25)}}

  .summary{{font-size:.8rem;color:var(--muted);line-height:1.6}}
  .opportunity{{
    font-size:.8rem;
    background:var(--card2);
    border-left:3px solid var(--accent);
    padding:8px 12px;border-radius:0 8px 8px 0;
    color:var(--text);line-height:1.5;
  }}

  .tags{{display:flex;flex-wrap:wrap;gap:5px}}
  .tag{{
    padding:2px 9px;border-radius:999px;
    background:var(--tag-bg);border:1px solid var(--faint);
    font-size:.68rem;color:var(--muted);transition:all .12s;cursor:default
  }}
  .tag:hover{{border-color:var(--accent);color:var(--accent2)}}

  .pi{{display:flex;align-items:center;flex-wrap:wrap;gap:6px;padding:6px 10px;
    background:rgba(255,255,255,.03);border-radius:8px;border:1px solid var(--border)}}
  .pi-label{{font-size:.62rem;text-transform:uppercase;letter-spacing:.07em;color:var(--muted);font-weight:700;flex-shrink:0}}
  .pi-name{{font-size:.83rem;font-weight:700;color:var(--accent2)}}
  .pi-email-btn{{padding:2px 8px;font-size:.65rem;margin-left:auto}}
  .pi-email{{font-size:.75rem;padding:2px 0}}
  .pi-email a{{color:var(--accent3);text-decoration:none}}
  .pi-email a:hover{{text-decoration:underline}}
  .pi-affiliation{{font-size:.72rem;color:var(--muted);padding:0 2px}}

  .actions{{display:flex;gap:7px;margin-top:2px}}
  .btn{{
    padding:5px 13px;border-radius:7px;border:1px solid var(--border);
    background:transparent;color:var(--muted);font-size:.73rem;cursor:pointer;
    transition:all .15s;text-decoration:none;display:inline-block
  }}
  .btn:hover,.btn.active{{background:var(--accent);border-color:var(--accent);color:#fff;box-shadow:0 0 10px rgba(124,111,247,.3)}}

  .empty{{text-align:center;padding:60px 24px;color:var(--muted)}}

  /* ── Score Breakdown ── */
  .breakdown{{display:none;flex-direction:column;gap:8px;border-top:1px solid var(--border);padding-top:12px;margin-top:2px}}
  .breakdown.open{{display:flex}}
  .bd-row{{display:flex;flex-direction:column;gap:4px}}
  .bd-label{{display:flex;justify-content:space-between;align-items:center}}
  .bd-name{{font-size:.7rem;font-weight:600;color:var(--text);text-transform:capitalize;letter-spacing:.02em}}
  .bd-score{{font-size:.7rem;font-weight:800}}
  .bd-bar-bg{{height:4px;background:var(--border);border-radius:2px;overflow:hidden}}
  .bd-bar{{height:100%;border-radius:2px;transition:width .4s cubic-bezier(.4,0,.2,1)}}
  .bd-reason{{font-size:.68rem;color:var(--muted);line-height:1.4;margin-top:1px}}

  /* ── HTS UI — hidden entirely unless the global "Show HTS" toggle is on ── */
  .hts-block{{display:none;flex-direction:column;gap:4px;border:1px solid rgba(124,111,247,.25);background:rgba(124,111,247,.06);border-radius:8px;padding:8px 10px}}
  [data-hts="on"] .hts-block{{display:flex}}
  .hts-filter-row{{display:none}}
  [data-hts="on"] .hts-filter-row{{display:flex}}
  .hts-agg-badge{{display:none}}
  [data-hts="on"] .hts-agg-badge{{display:flex}}

  /* ── Slider ── */
  .slider{{-webkit-appearance:none;appearance:none;height:4px;border-radius:2px;background:var(--border);outline:none;cursor:pointer;width:140px;vertical-align:middle}}
  .slider::-webkit-slider-thumb{{-webkit-appearance:none;appearance:none;width:15px;height:15px;border-radius:50%;background:var(--accent);cursor:pointer;box-shadow:0 0 6px rgba(124,111,247,.5)}}
  .slider::-moz-range-thumb{{width:15px;height:15px;border-radius:50%;background:var(--accent);cursor:pointer;border:none}}
  .slider:disabled{{opacity:.3;cursor:not-allowed}}
  .slider-val{{font-size:.73rem;color:var(--accent2);font-weight:700;min-width:44px;display:inline-block}}

  .theme-toggle{{cursor:pointer;font-size:.72rem;background:rgba(255,255,255,.12);border:1px solid rgba(255,255,255,.25);color:rgba(255,255,255,.85);padding:5px 11px;border-radius:6px;transition:all .18s;white-space:nowrap}}
  .theme-toggle:hover{{background:rgba(255,255,255,.25);border-color:rgba(255,255,255,.5);color:#fff}}
  [data-theme=dark] .theme-toggle{{background:rgba(255,255,255,.04);border-color:var(--border);color:var(--muted)}}
  [data-theme=dark] .theme-toggle:hover{{background:var(--accent);border-color:var(--accent);color:#fff}}

  /* ── Branch Tabs ── */
  .branch-tabs{{display:flex;gap:0;background:var(--card2);border-bottom:2px solid var(--border);padding:0 24px;overflow-x:auto;flex-shrink:0}}
  .branch-tab{{padding:10px 18px;border:none;background:transparent;color:var(--muted);font-size:.82rem;font-weight:600;cursor:pointer;border-bottom:3px solid transparent;margin-bottom:-2px;transition:all .18s;white-space:nowrap;letter-spacing:.01em}}
  .branch-tab:hover{{color:var(--text)}}
  .branch-tab.active{{color:var(--accent);border-bottom-color:var(--accent)}}

  /* ── Page Tabs (Papers / Researchers) ── */
  .page-tabs{{display:flex;align-items:center;gap:8px;background:var(--header-bg);padding:0 24px;overflow-x:auto;flex-shrink:0}}
  .page-tab{{padding:11px 20px;border:none;background:transparent;color:rgba(255,255,255,.65);font-size:.85rem;font-weight:700;cursor:pointer;border-bottom:3px solid transparent;margin-bottom:-1px;transition:all .18s;white-space:nowrap;letter-spacing:.01em}}
  .page-tab:hover{{color:#fff}}
  .page-tab.active{{color:#fff;border-bottom-color:#fff}}
  .huji-toggle{{
    margin-left:auto;padding:6px 13px;border-radius:999px;
    border:1px solid rgba(255,255,255,.3);background:rgba(255,255,255,.08);
    color:rgba(255,255,255,.75);font-size:.72rem;font-weight:600;cursor:pointer;
    transition:all .15s;white-space:nowrap
  }}
  .huji-toggle:hover{{background:rgba(255,255,255,.18);color:#fff}}
  .huji-toggle.active{{background:#fff;border-color:#fff;color:var(--accent2)}}

  /* ── Researcher Card ── */
  .r-card{{background:var(--card);border:1px solid var(--border);border-radius:14px;padding:18px;display:flex;flex-direction:column;gap:10px}}
  .r-card-header{{display:flex;justify-content:space-between;align-items:flex-start;gap:10px}}
  .r-name{{font-size:1rem;font-weight:700;color:var(--text)}}
  .r-meta{{font-size:.72rem;color:var(--muted)}}
  .r-meta a{{color:var(--accent3);text-decoration:none}}
  .r-meta a:hover{{text-decoration:underline}}
  .r-affiliation{{font-size:.72rem;color:var(--muted);line-height:1.4}}
  .r-desc{{font-size:.8rem;color:#9aa5bc;line-height:1.6}}
  .r-applic{{
    font-size:.8rem;
    background:linear-gradient(135deg,#1a1552 0%,#0f1535 100%);
    border-left:3px solid var(--accent);
    padding:8px 12px;border-radius:0 8px 8px 0;
    color:var(--accent2);line-height:1.5;
    box-shadow:inset 0 0 20px rgba(124,111,247,.05)
  }}
  .r-applic-label{{font-size:.6rem;text-transform:uppercase;letter-spacing:.07em;font-weight:700;opacity:.8;display:block;margin-bottom:3px}}
  .r-papers{{display:none;flex-direction:column;gap:12px;border-top:1px solid var(--border);padding-top:12px;margin-top:2px}}
  .r-papers.open{{display:flex}}
  .r-paper{{display:flex;flex-direction:column;gap:6px}}
  .r-paper-row{{display:flex;justify-content:space-between;align-items:flex-start;gap:10px;font-size:.76rem}}
  .r-paper-title{{color:var(--text);flex:1}}
  .r-paper-title a{{color:inherit;text-decoration:none}}
  .r-paper-title a:hover{{text-decoration:underline;color:var(--accent2)}}
  .r-paper-score{{font-weight:800;flex-shrink:0}}
  .r-paper .breakdown{{margin-top:0;padding-top:8px}}
  .r-paper-toggle{{align-self:flex-start;font-size:.66rem;padding:2px 8px}}
  .r-paper-actions{{display:flex;gap:6px}}
  .r-paper-details{{display:none;flex-direction:column;gap:8px}}
  .r-paper-details.open{{display:flex}}
  .r-paper .summary,.r-paper .opportunity{{font-size:.74rem}}
  .r-abstract{{font-size:.72rem;color:var(--muted);line-height:1.5}}
  .r-abstract-label{{display:block;font-size:.62rem;text-transform:uppercase;letter-spacing:.06em;color:var(--muted);font-weight:700;margin-bottom:2px}}

  @media(max-width:600px){{
    .grid{{grid-template-columns:1fr;padding:12px 12px 32px}}
    .controls{{padding:10px 12px}}
    .slider{{width:100px}}
    .header-links{{gap:4px}}
    .branch-tab{{padding:8px 12px;font-size:.75rem}}
  }}
</style>
</head>
<body>
<header>
  <div class="brand-lockup">
    <img class="bl-y" src="{yissum_logo}" alt="Yissum">
    <span class="bl-divider"></span>
    <img class="bl-h" src="{huji_logo}" alt="The Hebrew University of Jerusalem">
  </div>
  <div class="header-title">
    <h1>Research Monitor</h1>
    <span class="subtitle" id="updated"></span>
  </div>
  <div class="header-links">{header_links}<button class="header-link theme-toggle" id="themeToggle" title="Toggle dark/light mode">🌙 Dark</button></div>
</header>
<div class="page-tabs">
  <button class="page-tab active" data-view="papers">📄 Papers</button>
  <button class="page-tab" data-view="researchers">🧑‍🔬 Researchers</button>
  <button class="huji-toggle active" id="hujiToggle" title="Hide papers/researchers whose first listed affiliation isn't Hebrew University (e.g. a Hadassah-first listing)">🏛️ HUJI-primary only</button>
  <button class="huji-toggle" id="htsToggle" title="Show/hide HTS (High-Throughput Screening) suitability data across the dashboard">🎯 Show HTS</button>
</div>
<div id="papers-view">
<div class="branch-tabs">
  <button class="branch-tab active" data-branch="all">All Branches</button>
  <button class="branch-tab" data-branch="Healthcare">🏥 Healthcare</button>
  <button class="branch-tab" data-branch="Agriculture &amp; Food">🌾 Agriculture &amp; Food</button>
  <button class="branch-tab" data-branch="Exact &amp; Social Sciences">💡 Exact &amp; Social Sciences</button>
</div>
<div class="controls">
  <div class="row search-row">
    <div class="search-wrap">
      <span class="search-icon">🔍</span>
      <input type="text" id="search" placeholder="Search titles, summaries, opportunities…"/>
    </div>
    <select class="sort-select" id="sort">
      <option value="score">Score ↓</option>
      <option value="date">Date ↓</option>
    </select>
  </div>
  <div class="row">
    <label>Period</label>
    <button class="chip active" data-filter="period" data-val="all" data-label="All time">All time</button>
    <button class="chip" data-filter="period" data-val="7" data-label="Last week">Last week</button>
    <button class="chip" data-filter="period" data-val="30" data-label="Last month">Last month</button>
  </div>
  <div class="row">
    <label>Score</label>
    <input type="range" id="score-slider" min="0" max="50" value="0" step="1" class="slider"/>
    <span id="score-val" class="slider-val">Any</span>
  </div>
  <div class="row">
    <label>Param</label>
    <select id="param-select" class="sort-select">
      <option value="">Any parameter</option>
      <option value="novelty">Novelty</option>
      <option value="commercial_potential">Commercial Potential</option>
      <option value="market_size">Market Size</option>
      <option value="trl">Tech Readiness</option>
      <option value="ip_strength">IP Strength</option>
    </select>
    <input type="range" id="param-slider" min="1" max="10" value="1" step="1" class="slider" disabled/>
    <span id="param-val" class="slider-val">—</span>
  </div>
  <div class="row hts-filter-row">
    <label>HTS</label>
    <input type="range" id="hts-slider" min="0" max="10" value="0" step="1" class="slider"/>
    <span id="hts-val" class="slider-val">Any</span>
  </div>
  <div class="row">
    <label>Field</label>
    <button class="chip active" data-filter="field" data-val="all" data-label="All">All</button>
    {field_chips}
  </div>
</div>
<div class="count" id="count"></div>
<div class="grid" id="grid"></div>
</div>
<div id="researchers-view" style="display:none">
  <div class="branch-tabs">
    <button class="branch-tab r-branch-tab active" data-rbranch="all">All Branches</button>
    <button class="branch-tab r-branch-tab" data-rbranch="Healthcare">🏥 Healthcare</button>
    <button class="branch-tab r-branch-tab" data-rbranch="Agriculture &amp; Food">🌾 Agriculture &amp; Food</button>
    <button class="branch-tab r-branch-tab" data-rbranch="Exact &amp; Social Sciences">💡 Exact &amp; Social Sciences</button>
  </div>
  <div class="controls">
    <div class="row search-row">
      <div class="search-wrap">
        <span class="search-icon">🔍</span>
        <input type="text" id="r-search" placeholder="Search researchers, descriptions, fields…"/>
      </div>
      <select class="sort-select" id="r-sort">
        <option value="avg_score">Avg Applicability ↓</option>
        <option value="total_score">Total Score (3y) ↓</option>
        <option value="max_hts">Max HTS Score ↓</option>
        <option value="paper_count">Paper Count ↓</option>
        <option value="pi">Name A-Z</option>
      </select>
    </div>
    <div class="row">
      <label>Total Score (3y)</label>
      <input type="range" id="r-total-slider" min="0" max="750" value="0" step="10" class="slider"/>
      <span id="r-total-val" class="slider-val">Any</span>
    </div>
    <div class="row hts-filter-row">
      <label>HTS</label>
      <input type="range" id="r-hts-slider" min="0" max="10" value="0" step="1" class="slider"/>
      <span id="r-hts-val" class="slider-val">Any</span>
    </div>
  </div>
  <div class="count" id="r-count"></div>
  <div class="grid" id="r-grid"></div>
</div>
<script>
const papers = {papers_json};
const researchers = {researchers_json};
const BRANCHES = {branches_json};
const DIGEST_URLS = {digest_urls_json};
const OMITTED = {omitted_json};   // archived papers removed by the score cutoff (light fields only)
const CUTOFFS = {cutoffs_json};   // per-branch score cutoff
document.getElementById('updated').textContent = 'Updated {updated}';
const TODAY=new Date(); TODAY.setHours(0,0,0,0);
function parseDate(d){{
  if(!d)return null;
  // Try ISO: 2026-03-19
  let m=d.match(/^(\d{{4}})-(\d{{2}})-(\d{{2}})/);
  if(m)return new Date(+m[1],+m[2]-1,+m[3]);
  // Try: 2026 Mar 19 or 2026 Mar
  const MONTHS={{Jan:0,Feb:1,Mar:2,Apr:3,May:4,Jun:5,Jul:6,Aug:7,Sep:8,Oct:9,Nov:10,Dec:11}};
  m=d.match(/^(\d{{4}})\s+([A-Za-z]{{3}})(?:\s+(\d{{1,2}}))?/);
  if(m)return new Date(+m[1],MONTHS[m[2]]||0,m[3]?+m[3]:1);
  // Try year only
  m=d.match(/^(\d{{4}})$/);
  if(m)return new Date(+m[1],0,1);
  return null;
}}
function daysAgo(d){{const t=parseDate(d);if(!t)return 9999;t.setHours(0,0,0,0);return Math.round((TODAY-t)/86400000);}}
let activeScore=0, activeField='all', activePeriod='all', activeBranch='all', sortBy='score', searchQ='', activeParam='', activeParamMin=1, activeHts=0, hujiOnly=true;
const PARAM_LABELS = {{
  novelty:'Novelty', commercial_potential:'Commercial Potential',
  market_size:'Market Size', trl:'Tech Readiness', ip_strength:'IP Strength'
}};
function scoreClass(s){{return s>=35?'score-high':s>=25?'score-mid':'score-low';}}
function htsClass(s){{return s>=8?'score-high':s>=5?'score-mid':'score-low';}}
function barColor(s){{return s>=8?'#22c55e':s>=5?'#eab308':'#ef4444';}}
function modelBadge(m,prevScore,prevModel){{
  if(!m)return '';
  const isGroq=m.indexOf('groq')===0;
  const cls=isGroq?'model-groq':(m.indexOf('gemma')>=0?'model-gemma':'');
  const label=isGroq?('groq: '+m.replace('groq:','')):m;
  const tip=isGroq?'Scored by Groq fallback — pending re-score on Gemma':'Scored by '+m;
  const upgraded=(prevScore!==undefined&&prevScore!==null&&prevScore!==''&&prevModel)
    ?` <span class="model-badge" title="Re-scored on Gemma — was ${{prevScore}}/50 via ${{prevModel}}">↑ was ${{prevScore}}</span>`:'';
  return `<span class="model-badge ${{cls}}" title="${{tip}}">🤖 ${{label}}</span>${{upgraded}}`;
}}
function renderBreakdown(bd){{
  if(!bd||!Object.keys(bd).length) return '';
  const rows=Object.entries(bd).map(([k,v])=>{{
    const label=PARAM_LABELS[k]||k;
    const pct=(v.score||0)*10;
    return `<div class="bd-row">
      <div class="bd-label"><span class="bd-name">${{label}}</span><span class="bd-score" style="color:${{barColor(v.score)}}">${{v.score}}/10</span></div>
      <div class="bd-bar-bg"><div class="bd-bar" style="width:${{pct}}%;background:${{barColor(v.score)}}"></div></div>
      ${{v.reason?`<div class="bd-reason">${{v.reason}}</div>`:''}}
    </div>`;
  }}).join('');
  return `<div class="breakdown">${{rows}}</div>`;
}}
function renderHts(score,reason,model){{
  if(!score)return '';
  return `<div class="hts-block">
    <div class="bd-label"><span class="bd-name">🎯 HTS Fit</span><span class="bd-score" style="color:${{barColor(score)}}">${{score}}/10</span> ${{modelBadge(model)}}</div>
    ${{reason?`<div class="bd-reason">${{reason}}</div>`:''}}
  </div>`;
}}
function renderAuthors(authors){{
  if(!authors.length)return '';
  if(authors.length<=4)return authors.join(', ');
  // Always show the last author, even collapsed — only the middle names hide.
  const shown=authors.slice(0,3).join(', ');
  const last=authors[authors.length-1];
  const hidden=authors.length-4;
  const full=authors.join(', ').replace(/"/g,'&quot;');
  return `<span class="authors-collapsed">${{shown}}, <span class="authors-toggle" onclick="toggleAuthors(this)">+${{hidden}} more</span>, ${{last}}</span><span class="authors-full" style="display:none">${{full}}</span>`;
}}
function toggleAuthors(el){{
  const wrap=el.closest('.meta');
  if(!wrap)return;
  const collapsed=wrap.querySelector('.authors-collapsed');
  const full=wrap.querySelector('.authors-full');
  if(!collapsed||!full)return;
  collapsed.style.display='none';
  full.style.display='inline';
}}
function hujiFirst(aff){{
  if(!aff)return true; // unknown affiliation — don't hide for missing data
  // Affiliation strings aren't reliably semicolon-separated — a single
  // "Dept X, Hadassah Medical Center, ..., Hebrew University of Jerusalem"
  // string has no semicolon at all, so splitting on ';' alone would treat
  // the whole string as one segment and always match "hebrew university"
  // as a substring regardless of where the other hospital appears. Instead
  // compare the earliest position either institution is mentioned.
  // Covers all of HUJI's clinically-affiliated hospitals (Hadassah, Shaare
  // Zedek), not just Hadassah — a Shaare-Zedek-first listing should be
  // hidden by "HUJI-primary only" too.
  const s=aff.toLowerCase();
  const otherIdx=Math.min(...['hadassah','shaare zedek',"sha'are zedek",'share zedek']
    .map(k=>{{const i=s.indexOf(k);return i<0?Infinity:i;}}));
  if(otherIdx===Infinity)return true; // no competing-hospital mention — nothing to prefer HUJI over
  const hujiIdx=Math.min(...['hebrew university of jerusalem','hebrew university','hebrew u.']
    .map(k=>{{const i=s.indexOf(k);return i<0?Infinity:i;}}));
  if(hujiIdx===Infinity)return false; // other hospital mentioned, HUJI not mentioned at all
  return hujiIdx<otherIdx;
}}
function branchMatches(p){{
  // Returns an object {{branch: bool}} — true if the paper has AT LEAST ONE field tag of that
  // branch, so a paper shows under every branch it is relevant to. (The digests and the cleanup
  // cutoff still assign it to its primary branch(es) — the one(s) with the most matching tags.)
  const fields=p.fields||[];
  const counts={{}};
  for(const [b,bf] of Object.entries(BRANCHES)) counts[b]=fields.filter(f=>bf.includes(f)).length;
  const best=Math.max(...Object.values(counts));
  if(best===0)return null; // unclassified — only shows under "All"
  const result={{}};
  for(const b of Object.keys(BRANCHES)) result[b]=counts[b]>0;
  return result;
}}
function applyFilters(list,{{skipPeriod,skipField}}){{
  if(hujiOnly)list=list.filter(p=>hujiFirst(p.pi_affiliation));
  if(activeBranch!=='all')list=list.filter(p=>{{const m=branchMatches(p);return m&&m[activeBranch];}});
  if(searchQ){{const q=searchQ.toLowerCase();list=list.filter(p=>(p.title||'').toLowerCase().includes(q)||(p.summary||'').toLowerCase().includes(q)||(p.opportunity||'').toLowerCase().includes(q));}}
  if(!skipPeriod&&activePeriod!=='all')list=list.filter(p=>daysAgo(p.date)<=parseInt(activePeriod));
  if(activeScore>0)list=list.filter(p=>p.score>=activeScore);
  if(activeParam)list=list.filter(p=>((p.score_breakdown||{{}})[activeParam]||{{}}).score>=activeParamMin);
  if(activeHts>0)list=list.filter(p=>(p.hts_score||0)>=activeHts);
  if(!skipField&&activeField!=='all')list=list.filter(p=>(p.fields||[]).includes(activeField));
  return list;
}}
function omittedNote(){{
  // Archived papers dropped by the per-branch score cutoff, narrowed by the
  // same HUJI / branch / period / field filters as the visible list.
  let om=OMITTED;
  if(hujiOnly)om=om.filter(p=>hujiFirst(p.pi_affiliation));
  if(activeBranch!=='all')om=om.filter(p=>{{const m=branchMatches(p);return m&&m[activeBranch]&&p.score<CUTOFFS[activeBranch];}});
  if(activePeriod!=='all')om=om.filter(p=>daysAgo(p.date)<=parseInt(activePeriod));
  if(activeField!=='all')om=om.filter(p=>(p.fields||[]).includes(activeField));
  if(!om.length)return '';
  const cut=activeBranch!=='all'?('score '+CUTOFFS[activeBranch])
    :'their branch cutoff ('+Object.entries(CUTOFFS).map(([b,c])=>b+' <'+c).join(', ')+')';
  return ' and '+om.length+' paper'+(om.length!==1?'s':'')+' under '+cut+' omitted';
}}
function render(){{
  let list=applyFilters(papers.slice(),{{}});
  list.sort(sortBy==='score'?(a,b)=>b.score-a.score:(a,b)=>(b.date||'').localeCompare(a.date||''));
  const n=list.length;
  document.getElementById('count').textContent=n+' paper'+(n!==1?'s':'')+' shown'+omittedNote();
  // Update chip counts
  document.querySelectorAll('.chip').forEach(b=>{{
    const f=b.dataset.filter,v=b.dataset.val,lbl=b.dataset.label||v;
    let sub=applyFilters(papers.slice(),{{skipPeriod:f==='period',skipField:f==='field'}});
    if(f==='period'&&v!=='all')sub=sub.filter(p=>daysAgo(p.date)<=parseInt(v));
    if(f==='field'&&v!=='all')sub=sub.filter(p=>(p.fields||[]).includes(v));
    b.textContent=lbl+' ('+sub.length+')';
  }});
  // Update slider labels with current result count
  document.getElementById('score-val').textContent=activeScore>0?activeScore+'+ /50 · '+n:'Any · '+n;
  if(activeParam)document.getElementById('param-val').textContent=activeParamMin+'/10 · '+n;
  document.getElementById('hts-val').textContent=activeHts>0?activeHts+'+ /10 · '+n:'Any · '+n;
  const grid=document.getElementById('grid');
  if(!list.length){{grid.innerHTML='<div class="empty">No papers match.</div>';return;}}
  grid.innerHTML=list.map((p,i)=>{{
    const tags=(p.fields||[]).map(f=>`<span class="tag">${{f}}</span>`).join('');
    const authors=renderAuthors(p.authors||[]);
    const hasBd=p.score_breakdown&&Object.keys(p.score_breakdown).length>0;
    return `<div class="card" id="paper-${{p.id}}" data-pid="${{p.id}}">
      <div class="card-header"><div class="title">${{p.title}}</div><div class="score-badge ${{scoreClass(p.score)}}"><span class="score-num">${{p.score}}</span><span class="score-denom">/50</span></div></div>
      ${{(p.pi||p.pi_full_name)?`<div class="pi"><span class="pi-label">Main Researcher</span><span class="pi-name">👤 ${{p.pi_full_name||p.pi}}</span>${{p.pi_email?`<button class="btn pi-email-btn" onclick="toggleEmail(this)">Email ▾</button>`:''}} </div>${{p.pi_affiliation?`<div class="pi-affiliation">${{p.pi_affiliation}}</div>`:''}}${{p.pi_email?`<div class="pi-email" style="display:none"><a href="mailto:${{p.pi_email}}">${{p.pi_email}}</a></div>`:''}}`:''}}
      <div class="meta-row"><div class="meta">${{authors?authors+' · ':''}}${{p.journal||''}}${{p.date?' · '+p.date:''}}</div>${{p.source?`<span class="source-badge">${{p.source}}</span>`:''}}${{modelBadge(p.eval_model,p.prev_score,p.prev_eval_model)}}</div>
      ${{p.summary?`<div class="summary">${{p.summary}}</div>`:''}}
      ${{p.opportunity?`<div class="opportunity">${{p.opportunity}}</div>`:''}}
      ${{renderHts(p.hts_score,p.hts_reason,p.hts_eval_model)}}
      ${{hasBd?renderBreakdown(p.score_breakdown):''}}
      ${{tags?`<div class="tags">${{tags}}</div>`:''}}
      <div class="actions">
        <a class="btn" href="${{p.url}}" target="_blank">Open Paper</a>
        ${{hasBd?`<button class="btn" onclick="toggleBd(this)">Score Breakdown ▾</button>`:''}}
      </div>
    </div>`;
  }}).join('');
}}
function toggleBd(btn){{
  const container=btn.closest('.r-paper')||btn.closest('.card');
  if(!container)return;
  const bd=container.querySelector('.breakdown');
  if(!bd)return;
  bd.classList.toggle('open');
  btn.classList.toggle('active');
  btn.textContent=bd.classList.contains('open')?'Score Breakdown ▴':'Score Breakdown ▾';
}}
function toggleEmail(btn){{
  const div=btn.closest('.card').querySelector('.pi-email');
  if(!div)return;
  const open=div.style.display!=='none';
  div.style.display=open?'none':'block';
  btn.textContent=open?'Email ▾':'Email ▴';
  btn.classList.toggle('active',!open);
}}
document.querySelectorAll('.chip').forEach(b=>b.addEventListener('click',()=>{{
  const f=b.dataset.filter,v=b.dataset.val;
  document.querySelectorAll(`.chip[data-filter="${{f}}"]`).forEach(x=>x.classList.remove('active'));
  b.classList.add('active');
  if(f==='field')activeField=v; else activePeriod=v;
  render();
}}));
document.querySelectorAll('.branch-tab').forEach(tab=>tab.addEventListener('click',()=>{{
  document.querySelectorAll('.branch-tab').forEach(t=>t.classList.remove('active'));
  tab.classList.add('active');
  activeBranch=tab.dataset.branch;
  // Reset field filter to 'all' when switching branches
  activeField='all';
  document.querySelectorAll('.chip[data-filter="field"]').forEach(x=>x.classList.remove('active'));
  document.querySelector('.chip[data-filter="field"][data-val="all"]').classList.add('active');
  // Update Weekly/Monthly digest links for this branch
  const urls=(DIGEST_URLS[activeBranch]||DIGEST_URLS['all']||{{}});
  const wl=document.getElementById('link-weekly'),ml=document.getElementById('link-monthly');
  if(wl&&urls.weekly)wl.href=urls.weekly;
  if(ml&&urls.monthly)ml.href=urls.monthly;
  render();
}}));
document.getElementById('score-slider').addEventListener('input',function(){{
  activeScore=parseInt(this.value);
  render();
}});
document.getElementById('hts-slider').addEventListener('input',function(){{
  activeHts=parseInt(this.value);
  render();
}});
(function(){{
  const sel=document.getElementById('param-select');
  const sl=document.getElementById('param-slider');
  const lbl=document.getElementById('param-val');
  sel.addEventListener('change',function(){{
    activeParam=this.value;
    sl.disabled=!activeParam;
    if(!activeParam)lbl.textContent='—';
    render();
  }});
  sl.addEventListener('input',function(){{
    activeParamMin=parseInt(this.value);
    render();
  }});
}})();
document.getElementById('sort').addEventListener('change',e=>{{sortBy=e.target.value;render();}});
document.getElementById('search').addEventListener('input',e=>{{searchQ=e.target.value.trim();render();}});

// ── Researchers tab ──
let rSortBy='avg_score', rSearchQ='', rBranch='all', activeRTotal=0, activeRHts=0;
function researcherTotalScore(r){{
  return (r.papers||[]).reduce((s,p)=>s+(p.score||0),0);
}}
function researcherMaxHts(r){{
  return (r.papers||[]).reduce((m,p)=>Math.max(m,p.hts_score||0),0);
}}
function researcherBranches(r){{
  // Prefer stored branches; otherwise derive from aggregated field tags.
  if(r.branches&&r.branches.length)return r.branches;
  const fields=r.fields||[];
  return Object.keys(BRANCHES).filter(b=>BRANCHES[b].some(f=>fields.includes(f)));
}}
function renderResearchers(){{
  let list=researchers.slice();
  if(hujiOnly)list=list.filter(r=>hujiFirst(r.pi_affiliation));
  if(rBranch!=='all')list=list.filter(r=>researcherBranches(r).includes(rBranch));
  if(rSearchQ){{const q=rSearchQ.toLowerCase();list=list.filter(r=>(r.pi_full_name||r.pi||'').toLowerCase().includes(q)||(r.description||'').toLowerCase().includes(q)||(r.applicability||'').toLowerCase().includes(q)||(r.fields||[]).join(' ').toLowerCase().includes(q));}}
  if(activeRTotal>0)list=list.filter(r=>researcherTotalScore(r)>=activeRTotal);
  if(activeRHts>0)list=list.filter(r=>researcherMaxHts(r)>=activeRHts);
  if(rSortBy==='pi')list.sort((a,b)=>(a.pi_full_name||a.pi||'').localeCompare(b.pi_full_name||b.pi||''));
  else if(rSortBy==='total_score')list.sort((a,b)=>researcherTotalScore(b)-researcherTotalScore(a));
  else if(rSortBy==='max_hts')list.sort((a,b)=>researcherMaxHts(b)-researcherMaxHts(a));
  else list.sort((a,b)=>(b[rSortBy]||0)-(a[rSortBy]||0));
  const n=list.length;
  document.getElementById('r-count').textContent=n+' researcher'+(n!==1?'s':'')+' shown';
  const grid=document.getElementById('r-grid');
  if(!list.length){{grid.innerHTML='<div class="empty">No researcher profiles match.</div>';return;}}
  grid.innerHTML=list.map(r=>{{
    const name=r.pi_full_name||r.pi||'Unknown';
    const tags=(r.fields||[]).map(f=>`<span class="tag">${{f}}</span>`).join('');
    const papers=(r.papers||[]).slice().sort((a,b)=>(b.score||0)-(a.score||0));
    const rows=papers.map(p=>{{
      const hasBd=p.score_breakdown&&Object.keys(p.score_breakdown).length>0;
      const hasDetails=!!(p.summary||p.opportunity||p.abstract);
      const ptags=(p.fields||[]).map(f=>`<span class="tag">${{f}}</span>`).join('');
      return `<div class="r-paper">
        <div class="r-paper-row">
          <span class="r-paper-title"><a href="${{p.url}}" target="_blank">${{p.title}}</a>${{p.date?' ('+p.date+')':''}} ${{modelBadge(p.eval_model,p.prev_score,p.prev_eval_model)}}</span>
          <span class="r-paper-score ${{scoreClass(p.score)}}">${{p.score}}/50</span>
        </div>
        ${{ptags?`<div class="tags">${{ptags}}</div>`:''}}
        ${{hasDetails?`<div class="r-paper-details">
          ${{p.summary?`<div class="summary">${{p.summary}}</div>`:''}}
          ${{p.opportunity?`<div class="opportunity">${{p.opportunity}}</div>`:''}}
          ${{p.abstract?`<div class="r-abstract"><span class="r-abstract-label">Abstract</span>${{p.abstract}}</div>`:''}}
        </div>`:''}}
        ${{renderHts(p.hts_score,p.hts_reason,p.hts_eval_model)}}
        ${{hasBd?renderBreakdown(p.score_breakdown):''}}
        <div class="r-paper-actions">
          ${{hasDetails?`<button class="btn r-paper-toggle" onclick="toggleDetails(this)">Abstract &amp; Summary ▾</button>`:''}}
          ${{hasBd?`<button class="btn r-paper-toggle" onclick="toggleBd(this)">Score Breakdown ▾</button>`:''}}
        </div>
      </div>`;
    }}).join('');
    return `<div class="r-card">
      <div class="r-card-header">
        <div>
          <div class="r-name">👤 ${{name}}</div>
          <div class="r-meta">${{r.paper_count||0}} graded paper${{(r.paper_count||0)!==1?'s':''}}${{r.pi_email?` · <a href="mailto:${{r.pi_email}}">${{r.pi_email}}</a>`:''}}</div>
        </div>
        <div class="r-badges">
          <div class="score-badge ${{scoreClass(Math.round(r.avg_score||0))}}"><span class="score-num">${{(r.avg_score||0).toFixed(1)}}</span><span class="score-denom">avg /50</span></div>
          <div class="score-badge score-total"><span class="score-num">${{researcherTotalScore(r)}}</span><span class="score-denom">total (3y)</span></div>
          ${{researcherMaxHts(r)?`<div class="score-badge hts-agg-badge ${{htsClass(researcherMaxHts(r))}}"><span class="score-num">${{researcherMaxHts(r)}}</span><span class="score-denom">🎯 HTS /10</span></div>`:''}}
        </div>
      </div>
      ${{r.pi_affiliation?`<div class="r-affiliation">🏛️ ${{r.pi_affiliation}}</div>`:''}}
      ${{r.description?`<div class="r-desc">${{r.description}}</div>`:''}}
      ${{r.applicability?`<div class="r-applic"><span class="r-applic-label">Applicability</span>${{r.applicability}}</div>`:''}}
      ${{tags?`<div class="tags">${{tags}}</div>`:''}}
      <div class="actions">
        <button class="btn" onclick="toggleRPapers(this)">Graded Publications ▾</button>
      </div>
      <div class="r-papers">${{rows||'<div class="r-paper-row">No papers found.</div>'}}</div>
    </div>`;
  }}).join('');
}}
function toggleRPapers(btn){{
  const card=btn.closest('.r-card');
  const list=card.querySelector('.r-papers');
  if(!list)return;
  list.classList.toggle('open');
  btn.classList.toggle('active');
  btn.textContent=list.classList.contains('open')?'Graded Publications ▴':'Graded Publications ▾';
}}
function toggleDetails(btn){{
  const container=btn.closest('.r-paper');
  if(!container)return;
  const details=container.querySelector('.r-paper-details');
  if(!details)return;
  details.classList.toggle('open');
  btn.classList.toggle('active');
  btn.textContent=details.classList.contains('open')?'Abstract & Summary ▴':'Abstract & Summary ▾';
}}
document.getElementById('r-search').addEventListener('input',e=>{{rSearchQ=e.target.value.trim();renderResearchers();}});
document.getElementById('r-sort').addEventListener('change',e=>{{rSortBy=e.target.value;renderResearchers();}});
document.getElementById('r-total-slider').addEventListener('input',function(){{
  activeRTotal=parseInt(this.value);
  document.getElementById('r-total-val').textContent=activeRTotal>0?activeRTotal+'+':'Any';
  renderResearchers();
}});
document.getElementById('r-hts-slider').addEventListener('input',function(){{
  activeRHts=parseInt(this.value);
  document.getElementById('r-hts-val').textContent=activeRHts>0?activeRHts+'+':'Any';
  renderResearchers();
}});
document.querySelectorAll('.r-branch-tab').forEach(tab=>tab.addEventListener('click',()=>{{
  document.querySelectorAll('.r-branch-tab').forEach(t=>t.classList.remove('active'));
  tab.classList.add('active');
  rBranch=tab.dataset.rbranch;
  renderResearchers();
}}));
document.querySelectorAll('.page-tab').forEach(tab=>tab.addEventListener('click',()=>{{
  document.querySelectorAll('.page-tab').forEach(t=>t.classList.remove('active'));
  tab.classList.add('active');
  const view=tab.dataset.view;
  document.getElementById('papers-view').style.display=view==='papers'?'':'none';
  document.getElementById('researchers-view').style.display=view==='researchers'?'':'none';
}}));
document.getElementById('hujiToggle').addEventListener('click',function(){{
  hujiOnly=!hujiOnly;
  this.classList.toggle('active',hujiOnly);
  render();
  renderResearchers();
}});
(function(){{
  const btn=document.getElementById('htsToggle');
  const saved=localStorage.getItem('huji-hts');
  if(saved==='on'){{document.documentElement.setAttribute('data-hts','on');btn.classList.add('active');}}
  btn.addEventListener('click',function(){{
    const isOn=document.documentElement.getAttribute('data-hts')==='on';
    if(isOn){{document.documentElement.removeAttribute('data-hts');localStorage.setItem('huji-hts','off');btn.classList.remove('active');}}
    else{{document.documentElement.setAttribute('data-hts','on');localStorage.setItem('huji-hts','on');btn.classList.add('active');}}
  }});
}})();
renderResearchers();
(function(){{
  const btn=document.getElementById('themeToggle');
  const saved=localStorage.getItem('huji-theme');
  if(saved==='dark'){{document.documentElement.setAttribute('data-theme','dark');btn.textContent='☀️ Light';}}
  btn.addEventListener('click',function(){{
    const isDark=document.documentElement.getAttribute('data-theme')==='dark';
    if(isDark){{document.documentElement.removeAttribute('data-theme');localStorage.setItem('huji-theme','light');btn.textContent='🌙 Dark';}}
    else{{document.documentElement.setAttribute('data-theme','dark');localStorage.setItem('huji-theme','dark');btn.textContent='☀️ Light';}}
  }});
}})();
render();
// Deep link: papers_reader.html?paper=<id> — reveal, scroll to and highlight
// one paper (used by the Yissum digest's per-paper "View in Dashboard" links).
function focusDeepLinkPaper(){{
  const pid=new URLSearchParams(location.search).get('paper');
  if(!pid)return;
  let el=document.querySelector('[data-pid="'+(window.CSS&&CSS.escape?CSS.escape(pid):pid)+'"]');
  if(!el){{
    // Relax filters so a paper hidden by the current view still shows.
    hujiOnly=false;activeScore=0;activePeriod='all';activeBranch='all';activeField='all';activeParam='';activeHts=0;searchQ='';
    const hb=document.getElementById('hujiToggle');if(hb)hb.classList.remove('active');
    const si=document.getElementById('search');if(si)si.value='';
    render();
    el=document.querySelector('[data-pid="'+(window.CSS&&CSS.escape?CSS.escape(pid):pid)+'"]');
  }}
  if(el){{el.classList.add('deep-focus');el.scrollIntoView({{behavior:'smooth',block:'center'}});}}
}}
focusDeepLinkPaper();
</script>
</body>
</html>
"""

def build_field_chips():
    return "\n    ".join(
        f'<button class="chip" data-filter="field" data-val="{f}" data-label="{f}">{f}</button>'
        for f in FIELD_TAGS
    )

DEFAULT_CUTOFF = int(os.environ.get("LOW_SCORE_THRESHOLD", "25"))   # max score a paper may be below and still be deleted
CUTOFF_KEEP_FRACTION = 0.25  # a branch must keep at least its top 25% of papers


def paper_branches(p):
    """PRIMARY branch(es) of a paper: the one(s) with the most matching field
    tags (ties → all tied branches); no matching tag → [] (unclassified). Used by
    the cleanup cutoff and the omitted-papers count. The monitor itself shows a
    paper under every branch it has at least one tag of (see branchMatches()).
    """
    fields = p.get("fields") or []
    counts = {b: sum(1 for f in fields if f in bf) for b, bf in BRANCHES.items()}
    best = max(counts.values())
    return [b for b, c in counts.items() if best and c == best]


def compute_cutoffs(papers):
    """Per-branch deletion cutoff: min(DEFAULT_CUTOFF, 75th-percentile score).

    A paper is removed only if its score is below its branch's cutoff. For a
    branch where fewer than 25% of papers reach DEFAULT_CUTOFF, the bar drops
    to the 75th percentile so the top 25% are always kept. Unscored papers
    (score 0) are ignored when measuring the distribution. `papers` should be
    the widest set available (the archive) so the cutoff is stable.
    """
    cutoffs = {}
    for b in BRANCHES:
        scores = sorted(p.get("score", 0) for p in papers
                        if p.get("score", 0) > 0 and b in paper_branches(p))
        if not scores:
            cutoffs[b] = DEFAULT_CUTOFF
            continue
        p75 = scores[int((1 - CUTOFF_KEEP_FRACTION) * (len(scores) - 1))]
        cutoffs[b] = min(DEFAULT_CUTOFF, p75)
    return cutoffs


def paper_cutoff(p, cutoffs):
    """Cutoff for one paper: the most lenient of its branches' cutoffs."""
    bs = paper_branches(p)
    return min((cutoffs[b] for b in bs), default=DEFAULT_CUTOFF)


def load_archive():
    if ARCHIVE_JSON.exists():
        try:
            return [p for p in json.loads(ARCHIVE_JSON.read_text(encoding="utf-8")) if p.get("id")]
        except Exception:
            pass
    return []


def update_archive(papers):
    """Merge `papers` into papers_archive.json (keyed by id; newest copy wins).

    The archive only ever grows — cleanup, dedup and the sheet's replace_all
    can drop papers from the live dataset, but never from here. The monitor
    does not read this file.
    """
    archive = {}
    if ARCHIVE_JSON.exists():
        try:
            archive = {p["id"]: p for p in json.loads(ARCHIVE_JSON.read_text(encoding="utf-8")) if p.get("id")}
        except Exception as e:
            print(f"  WARNING: could not read {ARCHIVE_JSON} ({e}) — leaving it untouched.")
            return
    for p in papers:
        if p.get("id"):
            archive[p["id"]] = p
    ordered = sorted(archive.values(), key=lambda p: p.get("added_date", ""), reverse=True)
    ARCHIVE_JSON.write_text(json.dumps(ordered, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"  Archive: {len(ordered)} papers total.")


def omitted_papers(live_papers):
    """Archived papers no longer in the live set because of the score cutoff.

    Returns (light records for the monitor, per-branch cutoffs). Papers still
    live, title-duplicates of live papers, and papers at/above their cutoff
    (dropped for another reason, e.g. dedup) are not counted.
    """
    pool = {p["id"]: p for p in load_archive()}
    pool.update({p["id"]: p for p in live_papers if p.get("id")})
    cutoffs = compute_cutoffs(list(pool.values()))
    live_ids = {p.get("id") for p in live_papers}
    live_titles = {norm_title(p.get("title", "")) for p in live_papers}
    gone = [p for p in pool.values()
            if p["id"] not in live_ids
            and norm_title(p.get("title", "")) not in live_titles
            and p.get("score", 0) < paper_cutoff(p, cutoffs)]
    gone = dedup_by_title(gone)
    light = [{"score": p.get("score", 0), "fields": p.get("fields", []),
              "date": p.get("date", ""), "pi_affiliation": p.get("pi_affiliation", "")}
             for p in gone]
    return light, cutoffs


def generate_html(papers, researchers=None):
    update_archive(papers)
    omitted, cutoffs = omitted_papers(papers)
    if researchers is None:
        # Weekly pipeline calls generate_html() without knowing about researcher
        # profiles — carry forward whatever researcher_pipeline.py last produced
        # instead of wiping the Researchers tab.
        if RESEARCHERS_JSON.exists():
            try:
                researchers = json.loads(RESEARCHERS_JSON.read_text(encoding="utf-8"))
            except Exception:
                researchers = []
        else:
            researchers = []

    # A given PI's email/affiliation often lands on some of their papers but
    # not others (PubMed only embeds it in the affiliation free-text some of
    # the time — see enrich_pi_contact()). The Researchers pipeline already
    # aggregates the most-common non-empty value per PI across all their
    # papers; reuse that here so any paper missing pi_email/pi_affiliation
    # falls back to what's already known about the same PI, instead of only
    # ever getting it from that one paper's own source record.
    pi_lookup = {}
    for r in (researchers or []):
        key = (r.get("pi_full_name") or r.get("pi") or "").strip().lower()
        if key:
            pi_lookup[key] = r

    def _pi_key(p):
        return (p.get("pi_full_name") or p.get("pi") or "").strip().lower()

    enriched = sorted([{
        "id":              p["id"],
        "title":           p.get("title", ""),
        "authors":         p.get("authors", []),
        "journal":         p.get("journal", ""),
        "date":            p.get("date", ""),
        "url":             p.get("url", ""),
        "source":          p.get("source", ""),
        "score":           p.get("score", 0),
        "summary":         p.get("summary", ""),
        "opportunity":     p.get("opportunity", ""),
        "fields":          p.get("fields", []),
        "score_breakdown": p.get("score_breakdown", {}),
        "pi":              p.get("pi", ""),
        "pi_full_name":    p.get("pi_full_name", ""),
        "pi_email":        p.get("pi_email", "") or pi_lookup.get(_pi_key(p), {}).get("pi_email", ""),
        "pi_affiliation":  p.get("pi_affiliation", "") or pi_lookup.get(_pi_key(p), {}).get("pi_affiliation", ""),
        "eval_model":      p.get("eval_model", ""),
        "prev_score":      p.get("prev_score", ""),
        "prev_eval_model": p.get("prev_eval_model", ""),
        "added_date":      p.get("added_date", ""),
        "hts_score":       p.get("hts_score", 0),
        "hts_reason":      p.get("hts_reason", ""),
        "hts_eval_model":  p.get("hts_eval_model", ""),
    } for p in papers], key=lambda x: x["score"], reverse=True)

    # Build header links: latest weekly + monthly digests + spreadsheet + user guide
    header_links = ""
    sheet_id = os.environ.get("GOOGLE_SHEET_ID", "")

    # Build per-branch digest URL map and header links
    digest_urls = {"all": {"weekly": "", "monthly": ""}}
    for _b in BRANCHES:
        digest_urls[_b] = {"weekly": "", "monthly": ""}

    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if repo:
        owner, rname = (repo.split("/") + [""])[:2]
        base = f"https://{owner}.github.io/{rname}"
        digests_dir = Path("digests")
        if digests_dir.is_dir():
            # Scan PDFs newest-first; assign to branch key by stem suffix
            for pdf in reversed(sorted(digests_dir.glob("HUJI_digest_*.pdf"))):
                parts = pdf.stem.split("_")   # ["HUJI","digest","YYYY","W##", ...]
                if len(parts) < 4:
                    continue
                is_weekly = parts[3].startswith("W")
                suffix = "_".join(parts[4:])  # "" for all-branches, "Healthcare" etc.
                if not suffix:
                    key = "all"
                else:
                    key = next((b for b in BRANCHES
                                if b.replace(" & ", "_").replace(" ", "_") == suffix), None)
                if key is None:
                    continue
                field = "weekly" if is_weekly else "monthly"
                if not digest_urls[key][field]:
                    digest_urls[key][field] = f"{base}/digests/{pdf.name}"

            # Header links use "all" digest (JS overrides per active branch)
            if digest_urls["all"]["weekly"]:
                header_links += (f'<a class="header-link" id="link-weekly" '
                                 f'href="{digest_urls["all"]["weekly"]}" target="_blank">📄 Weekly Report</a>')
            if digest_urls["all"]["monthly"]:
                header_links += (f'<a class="header-link" id="link-monthly" '
                                 f'href="{digest_urls["all"]["monthly"]}" target="_blank">📅 Monthly Report</a>')

        if sheet_id:
            sheet_url = f"https://docs.google.com/spreadsheets/d/{sheet_id}"
            header_links += f'<a class="header-link" href="{sheet_url}" target="_blank">📊 All Papers Spreadsheet</a>'

        manual = Path("docs/HUJI_Research_Monitor_Guide.pdf")
        if manual.exists():
            manual_url = f"{base}/docs/{manual.name}"
            header_links += f'<a class="header-link" href="{manual_url}" target="_blank">📖 User Guide</a>'

    OUTPUT_HTML.write_text(HTML_TEMPLATE.format(
        field_chips=build_field_chips(),
        papers_json=json.dumps(enriched, ensure_ascii=False),
        researchers_json=json.dumps(researchers, ensure_ascii=False),
        branches_json=json.dumps(BRANCHES, ensure_ascii=False),
        digest_urls_json=json.dumps(digest_urls, ensure_ascii=False),
        omitted_json=json.dumps(omitted, ensure_ascii=False),
        cutoffs_json=json.dumps(cutoffs, ensure_ascii=False),
        updated=today_str(),
        header_links=header_links,
        yissum_logo=YISSUM_LOGO_URI,
        huji_logo=HUJI_LOGO_URI,
    ), encoding="utf-8")
    OUTPUT_JSON.write_text(json.dumps(enriched, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Generated {OUTPUT_HTML} and {OUTPUT_JSON} with {len(enriched)} papers "
          f"and {len(researchers)} researcher profiles.")

# ── Re-evaluation of Groq-scored papers ─────────────────────────────────────────

def _fetch_abstract_for_paper(paper):
    """Best-effort re-fetch of a paper's abstract from its source, by id.

    Sheet rows don't persist abstracts, so re-scoring needs to fetch them
    again. Returns the abstract string (may be empty if unavailable).
    """
    pid = paper.get("id", "")
    try:
        if pid.startswith("pubmed_"):
            pmid = pid.split("_", 1)[1]
            # NCBI rate-limits unauthenticated clients to ~3 req/sec; a reeval
            # pass hitting this per-paper in a tight loop trips 429s often
            # enough to silently drop papers from re-scoring without a retry.
            for attempt, delay in enumerate([0, 1, 3, 8]):
                if delay:
                    time.sleep(delay)
                r = requests.get(
                    "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi",
                    params={"db": "pubmed", "id": pmid, "rettype": "xml", "retmode": "xml"},
                    timeout=30,
                )
                if r.status_code != 429 or attempt == 3:
                    break
            r.raise_for_status()
            root = ET.fromstring(r.text)
            return " ".join((el.text or "") for el in root.findall(".//Abstract/AbstractText")).strip()
        if pid.startswith("epmc_"):
            eid = pid.split("_", 1)[1]
            r = requests.get(
                "https://www.ebi.ac.uk/europepmc/webservices/rest/search",
                params={"query": f"EXT_ID:{eid}", "resultType": "core", "format": "json"},
                timeout=30,
            )
            r.raise_for_status()
            items = r.json().get("resultList", {}).get("result", [])
            return (items[0].get("abstractText", "") if items else "").strip()
        if pid.startswith("ss_"):
            sid = pid.split("_", 1)[1]
            r = requests.get(
                f"https://api.semanticscholar.org/graph/v1/paper/{sid}",
                params={"fields": "abstract"}, timeout=30,
            )
            r.raise_for_status()
            return (r.json().get("abstract") or "").strip()
    except Exception as e:
        print(f"    abstract refetch failed for {pid}: {e}")
    return ""


def _is_gemma_model(model_id):
    return any(g in str(model_id) for g in GEMMA_ONLY_CANDIDATES)


def reeval_to_gemma_papers(papers):
    """Re-score any paper NOT currently scored by Gemma (empty/gemini/groq
    eval_model), using Gemma only — no fallback to gemini-3.1-flash-lite or
    Groq within this pass, since that would defeat the point.

    The paper's previous score/model are preserved in prev_score/
    prev_eval_model (only ever set once, on the first successful re-eval, so
    repeated runs don't overwrite the original baseline with an intermediate
    one) — this is what model_comparison_pilot.py and the dashboard can use
    to see the real effect of switching a paper from one model to another.

    Papers where the Gemma re-score fails (e.g. still down) are left exactly
    as they were, so this is safe to run daily until every paper converges
    on a Gemma score. Returns the number of papers actually re-scored.
    """
    targets = [p for p in papers if not _is_gemma_model(p.get("eval_model", ""))]
    print(f"  {len(targets)} non-Gemma-scored papers to re-evaluate on Gemma.")
    rescored = 0
    for i, p in enumerate(targets):
        print(f"  [{i+1}/{len(targets)}] re-eval: {p.get('title','')[:70]}")
        p["abstract"] = _fetch_abstract_for_paper(p)
        result = evaluate_paper(p, candidates=GEMMA_ONLY_CANDIDATES, allow_groq=False,
                                allow_partial=False)
        p.pop("abstract", None)
        if not result or not _is_gemma_model(result.get("eval_model", "")):
            print("      still no Gemma result — leaving as-is")
            continue
        if "prev_score" not in p or not p.get("prev_eval_model"):
            p["prev_score"] = p.get("score", 0)
            p["prev_eval_model"] = p.get("eval_model", "")
        p.update(result)
        rescored += 1
        print(f"      re-scored {p['score']} via {result['eval_model']} "
              f"(was {p['prev_score']} via {p['prev_eval_model'] or '(none)'})")
    print(f"  Re-evaluated {rescored}/{len(targets)} papers onto Gemma.")
    return rescored


def backfill_hts_papers(papers):
    """One-off: score every paper missing an HTS (High-Throughput Screening)
    collaboration-fitness score. The main papers Sheet/JSON doesn't persist
    `abstract` (only researcher profiles do), so this re-fetches it per
    paper for scoring, same as reeval_to_gemma_papers() does. Safe to run
    repeatedly — only targets papers without an hts_score yet, and papers
    where the call fails are simply left for the next run.
    """
    targets = [p for p in papers if not p.get("hts_score")]
    print(f"  {len(targets)} papers missing an HTS score.")
    scored = 0
    for i, p in enumerate(targets):
        print(f"  [{i+1}/{len(targets)}] hts: {p.get('title','')[:70]}")
        p["abstract"] = _fetch_abstract_for_paper(p)
        result = evaluate_hts_suitability(p)
        p.pop("abstract", None)
        if not result:
            print("      hts scoring failed — leaving as-is")
            continue
        p.update(result)
        scored += 1
        print(f"      hts_score={result['hts_score']}")
    print(f"  Scored {scored}/{len(targets)} papers for HTS suitability.")
    return scored


# ── Main ───────────────────────────────────────────────────────────────────────

def main():
    print("Loading existing papers from Google Sheet...")
    try:
        existing = load_from_sheet()
        print(f"  {len(existing)} existing papers loaded.")
    except Exception as e:
        print(f"  Could not read sheet (first run?): {e}")
        existing = []

    # Migrate papers scored on the old 1–10 scale to the new 1–50 scale
    # Only migrate papers without a score_breakdown (breakdown means already on 1–50 scale)
    for p in existing:
        s = p.get("score", 0)
        if 0 < s <= 10 and not p.get("score_breakdown"):
            p["score"] = s * 5
            print(f"  Migrated score {s}→{p['score']} for: {p.get('title','')[:60]}")

    # Recalculate composite score from breakdown where they don't match
    # (fixes papers incorrectly migrated in a previous run)
    for p in existing:
        bd = p.get("score_breakdown")
        if bd:
            cat_sum = sum(v.get("score", 0) for v in bd.values())
            if cat_sum > 0 and cat_sum != p.get("score", 0):
                print(f"  Recalc score {p['score']}→{cat_sum} for: {p.get('title','')[:60]}")
                p["score"] = cat_sum

    # Deduplicate existing papers by title (catches cross-source dupes already in the sheet)
    before = len(existing)
    existing = dedup_by_title(existing)
    if len(existing) < before:
        print(f"  Removed {before - len(existing)} duplicate(s) from existing papers.")

    # Verify existing PubMed papers: drop any where HUJI is not last/majority author
    existing = _verify_huji_pubmed(existing)

    if ARGS.backfill_metadata:
        backfill_metadata(existing)
        save_to_sheet(existing)
        generate_html(existing)
        print("Backfill complete.")
        return True

    if ARGS.backfill_authors:
        backfill_authors(existing)
        save_to_sheet(existing)
        generate_html(existing)
        print("Author backfill complete.")
        return True

    if ARGS.reeval_to_gemma:
        rescored = reeval_to_gemma_papers(existing)
        if rescored:
            save_to_sheet(existing)
            generate_html(existing)
        else:
            print("  Nothing re-scored (no non-Gemma papers, or Gemma still unavailable).")
        print("Re-evaluation complete.")
        return True

    if ARGS.complete_dimensions:
        def _save():
            save_to_sheet(existing)
            generate_html(existing)
        changed = complete_missing_dimensions_papers(existing, on_checkpoint=_save)
        if changed:
            _save()
        print("Dimension completion done.")
        return True

    if ARGS.backfill_hts:
        scored = backfill_hts_papers(existing)
        if scored:
            save_to_sheet(existing)
            generate_html(existing)
        else:
            print("  Nothing scored (no papers missing an HTS score).")
        print("HTS backfill complete.")
        return True

    # Papers removed by cleanup live on in the archive — don't re-fetch and
    # re-score them every week.
    archived = load_archive()
    known_ids = existing_ids(existing) | {p["id"] for p in archived}
    known_titles = ({norm_title(p.get("title", "")) for p in existing}
                    | {norm_title(p.get("title", "")) for p in archived})
    new_papers = []

    fetch_errors = 0
    for fetcher in [fetch_pubmed, fetch_europepmc, fetch_semantic_scholar]:
        try:
            batch = fetcher()
            fresh = [p for p in batch
                     if p["id"] not in known_ids
                     and norm_title(p.get("title", "")) not in known_titles]
            print(f"{fetcher.__name__}: {len(batch)} fetched, {len(fresh)} new")
            new_papers.extend(fresh)
            known_ids.update(p["id"] for p in fresh)
            known_titles.update(norm_title(p.get("title", "")) for p in fresh)
        except Exception as e:
            print(f"{fetcher.__name__} error: {e}")
            fetch_errors += 1
        time.sleep(0.5)

    if fetch_errors == 3:
        print("All fetchers failed — aborting to avoid overwriting sheet.")
        return

    # Deduplicate new papers by title (cross-source within this fetch)
    deduped = dedup_by_title(new_papers)
    print(f"\n{len(deduped)} unique new papers to evaluate.")

    # Enrich PI contact info for new papers
    if deduped:
        print(f"Enriching PI contact info for {len(deduped)} new papers...")
        for paper in deduped:
            enrich_pi_contact(paper)
            time.sleep(0.3)

    # Enrich existing papers that are missing PI contact data (cap at 25/run)
    to_enrich = [p for p in existing if not p.get("pi_email")][:25]
    if to_enrich:
        print(f"Enriching PI contact for {len(to_enrich)} existing papers (backfill)...")
        for p in to_enrich:
            enrich_pi_contact(p)
            time.sleep(0.3)

    # No age-based retention: all previously evaluated papers are kept
    # indefinitely. `retained` is just a stable snapshot so a checkpoint
    # mid-loop can save real progress even if the job is killed (e.g. a CI
    # timeout) before the loop finishes.
    retained = existing

    CHECKPOINT_EVERY = 15  # papers between incremental saves

    def checkpoint(evaluated_so_far, label):
        all_papers = retained + evaluated_so_far
        all_papers.sort(key=lambda p: p.get("date", ""), reverse=True)
        print(f"  [checkpoint: {label}] writing {len(all_papers)} papers "
              f"({len(retained)} retained + {len(evaluated_so_far)} new)...")
        save_to_sheet(all_papers)
        generate_html(all_papers)

    evaluated = []
    for i, paper in enumerate(deduped):
        print(f"  [{i+1}/{len(deduped)}] {paper['title'][:70]}")
        result = evaluate_paper(paper)
        if result:
            paper.update(result)
            paper["added_date"] = today_str()
            evaluated.append(paper)
            print(f"    score={result['score']} fields={result['fields']}")
            hts_result = evaluate_hts_suitability(paper)
            if hts_result:
                paper.update(hts_result)
                print(f"    hts_score={hts_result['hts_score']}")
        else:
            print(f"    evaluation failed — skipped")
        if evaluated and len(evaluated) % CHECKPOINT_EVERY == 0:
            try:
                checkpoint(evaluated, f"{i+1}/{len(deduped)}")
            except Exception as e:
                print(f"  [checkpoint failed, continuing]: {e}")
        time.sleep(0.5)

    # If there were papers to evaluate but ALL failed (e.g. quota exhausted),
    # abort rather than wiping the sheet. Exit non-zero so CI surfaces this
    # as a failed run instead of a silent green checkmark.
    if deduped and not evaluated:
        print("All evaluations failed — aborting to avoid overwriting sheet with empty data.")
        return False

    print(f"\nKept all {len(retained)} existing papers, added {len(evaluated)} new.")
    checkpoint(evaluated, "final")
    print("Done.")
    return True


if __name__ == "__main__":
    import sys
    sys.exit(0 if main() else 1)
