"""Fetches new S-1 filings from SEC EDGAR and writes them to s1.json.

Runs on GitHub Actions each morning. The SEC blocks Google Apps Script,
so this job does the fetching and the Apps Script digest reads s1.json.
"""
import json
import re
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

# The SEC requires a descriptive User-Agent with a contact email.
# NOTE: this file is public if your repo is public, so use an email you're comfortable showing.
USER_AGENT = "Alex Adler alex.adler03@gmail.com"

FEED = ("https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type=S-1"
        "&company=&dateb=&owner=include&count=100&output=atom")
LOOKBACK_HOURS = 120      # a few days, so weekends are covered; the Apps Script skips ones already reported
MAX_CANDIDATES = 40       # safety cap on filings we open per run

US_STATES = set(
    "AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY "
    "NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC PR GU VI AS MP".split()
)
SPAC_NAME = re.compile(
    r"acquisition\s+(corp|corporation|co|company|holdings|inc|ltd|limited)\b"
    r"|merger\s+(corp|corporation|sub)\b|blank check|special purpose",
    re.I,
)
NS = {"a": "http://www.w3.org/2005/Atom"}


def get(url):
    """Fetch a URL politely; returns "" on failure."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept-Encoding": "identity"})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = resp.read()
        time.sleep(0.2)  # stay well under the SEC's 10 requests/second limit
        return data.decode("utf-8", errors="replace")
    except Exception as exc:  # noqa: BLE001
        print("FETCH FAILED:", url, "->", exc)
        return ""


def list_filings():
    """Original S-1s (not S-1/A amendments) from the recent-filings feed, keyed by accession number."""
    xml = get(FEED)
    if not xml:
        sys.exit("Could not load the SEC filings feed (see FETCH FAILED line above).")
    root = ET.fromstring(xml)
    cutoff = datetime.now(timezone.utc) - timedelta(hours=LOOKBACK_HOURS)
    found = {}
    for entry in root.findall("a:entry", NS):
        title = entry.findtext("a:title", default="", namespaces=NS) or ""
        m = re.match(r"^(.+?)\s+-\s+(.+?)\s+\((\d{10})\)", title)  # "S-1 - Company Name (0001234567) (Filer)"
        if not m or m.group(1).strip() != "S-1":
            continue
        link_el = entry.find("a:link", NS)
        link = link_el.get("href") if link_el is not None else ""
        acc = re.search(r"(\d{10}-\d{2}-\d{6})-index\.htm", link)
        if not acc or acc.group(1) in found:
            continue
        updated = entry.findtext("a:updated", default="", namespaces=NS) or ""
        try:
            filed = datetime.fromisoformat(updated.replace("Z", "+00:00"))
        except ValueError:
            continue
        if filed.tzinfo is None:
            filed = filed.replace(tzinfo=timezone.utc)
        if filed < cutoff:
            continue
        found[acc.group(1)] = {
            "name": m.group(2).strip(),
            "cik": m.group(3),
            "accession": acc.group(1),
            "index_url": link,
            "filed": filed,
        }
    return found


def company_info(cik):
    """Business-address state and SIC code from the SEC's company data."""
    body = get("https://data.sec.gov/submissions/CIK%s.json" % cik)
    if not body:
        return {}
    try:
        data = json.loads(body)
    except ValueError:
        return {}
    biz = (data.get("addresses") or {}).get("business") or {}
    return {"state": biz.get("stateOrCountry") or "", "sic": str(data.get("sic") or "")}


def find_main_doc(index_url):
    """The main prospectus document linked from a filing's index page."""
    html = get(index_url)
    for row in re.split(r"<tr[^>]*>", html, flags=re.I):
        if re.search(r">\s*S-1\s*<", row, flags=re.I):
            m = re.search(r'href="([^"]+\.htm)"', row, flags=re.I)
            if m:
                href = m.group(1)
                ix = re.search(r'doc=(/Archives[^&"]+)', href, flags=re.I)  # inline XBRL viewer links
                if ix:
                    href = ix.group(1)
                return href if href.startswith("http") else "https://www.sec.gov" + href
    return ""


def to_text(html):
    text = re.sub(r"<script[\s\S]*?</script>", " ", html, flags=re.I)
    text = re.sub(r"<style[\s\S]*?</style>", " ", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = text.replace("&nbsp;", " ").replace("&#160;", " ").replace("&amp;", "&")
    return re.sub(r"\s+", " ", text)


def excerpt(text):
    """Roughly the 'Prospectus Summary' section (the first mention is usually the table of contents)."""
    positions = [m.start() for m in re.finditer(r"prospectus summary", text, flags=re.I)][:5]
    start = positions[1] if len(positions) > 1 else (positions[0] if positions else 3000)
    return text[start:start + 6000]


def offering_type(text):
    """Rough hint: resale by existing holders, IPO, or other (e.g. a follow-on offering)."""
    head = text[:60000]
    if re.search(r"selling (stock|share)holders?", head, re.I) and re.search(r"resale", head, re.I):
        return "resale"
    if re.search(r"initial public offering", head, re.I):
        return "ipo"
    return "other"


def main():
    filings = list_filings()
    print("Original S-1s in the lookback window:", len(filings))
    kept = []
    for f in sorted(filings.values(), key=lambda x: x["filed"], reverse=True):
        if len(kept) >= MAX_CANDIDATES:
            break
        info = company_info(f["cik"])
        state = info.get("state", "")
        if state and state not in US_STATES:
            continue  # headquartered outside the US
        if info.get("sic") == "6770" or SPAC_NAME.search(f["name"]):
            continue  # blank check / SPAC
        doc_url = find_main_doc(f["index_url"])
        text = to_text(get(doc_url)) if doc_url else ""
        kept.append({
            "name": f["name"],
            "cik": f["cik"],
            "accession": f["accession"],
            "filed": f["filed"].isoformat(),
            "index_url": f["index_url"],
            "doc_url": doc_url,
            "state": state,
            "offering_type": offering_type(text),
            "excerpt": excerpt(text) if text else "",
        })
    print("Kept after US / SPAC filters:", len(kept))
    out = {"generated_at": datetime.now(timezone.utc).isoformat(), "filings": kept}
    with open("s1.json", "w", encoding="utf-8") as fh:
        json.dump(out, fh, indent=1)


if __name__ == "__main__":
    main()
