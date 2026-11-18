#!/usr/bin/env python3
"""DSE extras scraper: announcements, disclosures, reports and daily index values.

Companion to scrape_volume.py (same style, same data/ folder, read-only, no login).

Datasets (appended / de-duplicated):
  data/dse_announcements.csv   Resources > Announcements
  data/dse_disclosures.csv     Issuers > Listed Companies Disclosures
  data/dse_reports.csv         Resources > Report Center (market reports, financial
                               statements, corporate actions, company news)
  data/dse_indices.csv         TSI, DSEI, FSI + sector indices, one row per index per
                               trading day. source=page (Index Watch, full detail) or
                               source=pdf (daily market report: close/prev/year-ago only;
                               the PDF has no FSI or 52-week range)
  data/dse_state.json          remembers which datasets finished their backfill
  data/dse_new_items.md        what was NEW in this run, important items first,
                               each with a link to the file (daily runs only)

Modes (per dataset):
  BACKFILL  first run (no entry in dse_state.json): walks every page back to
            2026-01-01 (env DSE_START).
  DAILY     every later run: re-reads only the first DAILY_PAGES pages (default 3)
            and adds whatever is not saved yet. Because it is "everything on the top
            pages that we don't have", late uploads from yesterday are caught too.

Index backfill: after the reports list is saved, every "Daily Market Report" PDF from
DSE_START that has no index row yet is downloaded and its Key Market Indicators table
read (pypdf). Same step on daily runs fills in yesterday's report once it is uploaded.
A PDF that fails 3 times is given up on (listed in dse_state.json "pdf_failed").

De-duplication: every list row gets a key = hash(source, date, title, company,
symbol, n-th identical row). Re-running never adds a row twice; a row saved without
a file link gets its link filled in later if it appears.
The indices file keeps one row per (trade_date, index_code); a later run on the same
day overwrites it with the newer values. A run whose close/prev_close equal the last
saved row of that index (weekend, holiday, pre-open stale page) is skipped.

"important" = keyword match on title/category (dividend, AGM, results, financial
statements, appointments, notices, suspensions, rights issues ...). Routine ETF weekly
disclosures and daily market reports are not flagged. `reason` says why. Every row
carries file_url when the page exposes one.

Env options: DSE_BASE, OUT_DIR, DEBUG_DIR, DSE_START, DAILY_PAGES, MAX_PAGES,
  BACKFILL=1 (redo all backfills), DSE_ANN_URL / DSE_DISC_URL / DSE_REPORTS_URL /
  DSE_INDICES_URL (override the built-in page URLs), EXTRA_INDEX_CODES=A,B (more
  index codes to read from the PDFs)
On failure of a dataset it saves debug/<name>_fail.png/.html/.txt, carries on with
the others, and exits 1 at the end.
"""
import csv
import hashlib
import json
import os
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin

BASE = os.getenv("DSE_BASE", "https://dse.co.tz").rstrip("/")
HOME = BASE + "/en"
OUT = Path(os.getenv("OUT_DIR", "data"))
DEBUG = Path(os.getenv("DEBUG_DIR", "debug"))
START = date.fromisoformat(os.getenv("DSE_START", "2026-01-01"))
DAILY_PAGES = int(os.getenv("DAILY_PAGES", "3"))
MAX_PAGES = int(os.getenv("MAX_PAGES", "80"))
MAX_CLICK_CAPTURES = 60  # per dataset per run, only used if rows expose no href
EAT = timezone(timedelta(hours=3))
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

LIST_SOURCES = ("announcements", "disclosures", "reports")
DEFAULT_URLS = {  # name -> (env override, page URL)
    "announcements": ("DSE_ANN_URL", BASE + "/en/resources/announcements/overview"),
    "disclosures": ("DSE_DISC_URL", BASE + "/en/issuers/issuers-information/listed-companies-disclosures"),
    "reports": ("DSE_REPORTS_URL", BASE + "/en/resources/report-center/overview#reports-reports"),
    "indices": ("DSE_INDICES_URL", BASE + "/en/investors/products/indices"),
}
KNOWN_INDEX_NAMES = {
    "TSI": "Tanzania Share Index", "DSEI": "DSE All Share Index",
    "FSI": "Foreign Shares Index", "BI": "Banks, Finance & Investments Index",
    "IA": "Industrial & Allied Index", "CS": "Commercial Services Index",
}
PDF_INDEX_CODES = set(KNOWN_INDEX_NAMES) | set(
    c for c in os.getenv("EXTRA_INDEX_CODES", "").replace(" ", "").split(",") if c)
MAX_PDF_ATTEMPTS = 3


def get_urls():
    return {n: os.getenv(env, default) for n, (env, default) in DEFAULT_URLS.items()}


LIST_COLS = ["key", "pub_date", "title", "company", "symbol", "category",
             "file_url", "important", "reason", "first_seen_eat"]
INDEX_COLS = ["trade_date", "index_code", "index_name", "group", "close", "prev_close",
              "change", "change_pct", "high_52w", "low_52w", "one_year_ago",
              "scraped_eat", "source"]

MONTHS = "Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec"
DATE_RE = re.compile(rf"\b(\d{{1,2}})[ \u00a0]({MONTHS})[ \u00a0](\d{{4}})\b")
PRICE_RE = re.compile(r"^[+\-−]?\d[\d,\.]*\s*\(.*%\)$")
NOISE_RE = re.compile(r"^(pdf|view|download|latest|new)$", re.I)
SYMBOL_RE = re.compile(r"^[A-Z]{2,6}$")

IMPORTANT = [
    (r"dividend|\bagm\b|annual general|taarifa", "Dividend / AGM"),
    (r"rights?[ -]issue|bonus|share split|\bipo\b|prospectus|offer for sale|listing",
     "Capital raising / listing"),
    (r"suspen|delist|trading halt|profit warning|takeover|merger|acquisition",
     "Market-moving event"),
    (r"quarterly|interim|annual report|financial statement|results|abridged|audited",
     "Financial results"),
    (r"appointment|resign|leadership|director", "Leadership change"),
    (r"notice to market|public notice|circular|corporate action", "Official notice"),
]
ROUTINE_RE = re.compile(r"etf weekly asset disclosure|daily market report", re.I)


# ---------------------------------------------------------------- helpers
def now_eat():
    return datetime.now(timezone.utc).astimezone(EAT)


def num(s):
    """'1,234.5' -> 1234.5, '-0.340 ▼' -> -0.34, '' -> 0."""
    s = (s or "").replace("−", "-")
    m = re.search(r"-?\d[\d,]*\.?\d*", s)
    if not m:
        return 0
    v = float(m.group(0).replace(",", ""))
    return int(v) if v == int(v) and "." not in m.group(0) else v


def norm(s):
    return re.sub(r"\s+", " ", (s or "")).strip().lower()


def classify(title, category):
    text = f"{title} {category}"
    reasons = [label for pat, label in IMPORTANT if re.search(pat, text, re.I)]
    if reasons:
        return 1, "; ".join(reasons)
    if ROUTINE_RE.search(text):
        return 0, ""
    return 0, ""


def parse_row(raw):
    """Turn the text of one list row into a record (no key / url yet)."""
    tokens = [t.strip() for t in re.split(r"[\n\t•·]+", raw["text"]) if t.strip()]
    pub = None
    symbol = ""
    rest = []
    for t in tokens:
        m = DATE_RE.search(t)
        if m:
            if pub is None:
                pub = datetime.strptime(f"{m.group(1)} {m.group(2)} {m.group(3)}",
                                        "%d %b %Y").date()
            t = (t[:m.start()] + " " + t[m.end():]).strip()
        t = re.sub(r"\s*\bPDF\b\s*$", "", t).strip()
        t = re.sub(r"[+\-−]?\d[\d,\.]*\s*\([+\-−]?[\d\.]+%\)", " ", t).strip()  # inline price badge
        m2 = re.match(r"^(.+\s)([A-Z]{2,6})$", t)  # "Vodacom Tanzania PLC VODA" -> symbol badge glued on
        if m2 and m2.group(2) not in ("PLC", "LTD", "INC", "PDF"):
            symbol = symbol or m2.group(2)
            t = m2.group(1).strip()
        if not t or NOISE_RE.match(t) or PRICE_RE.match(t):
            continue
        if SYMBOL_RE.match(t):
            symbol = symbol or t
            continue
        rest.append(t)
    if not rest or pub is None:
        return None
    title = rest[0]
    category = rest[-1] if len(rest) > 1 else ""
    company = rest[1] if len(rest) > 2 else ""
    return {"pub": pub, "title": title, "company": company, "symbol": symbol,
            "category": category}


def pick_url(anchors):
    cands = [a for a in anchors if a["href"]
             and not a["href"].startswith(("javascript", "#", "mailto"))
             and not a["href"].rstrip("/").endswith(("/en", BASE))]
    for a in cands:
        if re.search(r"/storage/|/get/|\.pdf|download", a["href"], re.I):
            return a["href"]
    for a in cands:
        if a["text"].strip().lower() in ("view", "download") or a["dl"]:
            return a["href"]
    return ""


# ---------------------------------------------------------------- csv io
def load_keyed(path, keyfield):
    if not path.exists():
        return {}
    with path.open(newline="", encoding="utf-8") as f:
        return {r[keyfield]: r for r in csv.DictReader(f)}


def write_rows(path, cols, rows):
    OUT.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    tmp.replace(path)


def upsert_list(path, recs):
    """Add unseen rows; fill a missing file_url on known rows. Returns new rows."""
    existing = load_keyed(path, "key")
    new, changed = [], False
    for r in recs:
        old = existing.get(r["key"])
        if old is None:
            existing[r["key"]] = r
            new.append(r)
        elif not old.get("file_url") and r["file_url"]:
            old["file_url"] = r["file_url"]
            changed = True
    if new or changed:
        rows = sorted(existing.values(), key=lambda x: x["pub_date"], reverse=True)
        write_rows(path, LIST_COLS, rows)
    return new


def load_state():
    p = OUT / "dse_state.json"
    if p.exists() and os.getenv("BACKFILL") != "1":
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except ValueError:
            pass
    return {"backfilled": {}}


def save_state(state):
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "dse_state.json").write_text(json.dumps(state, indent=2), encoding="utf-8")


# ---------------------------------------------------------------- browser bits
EXTRACT_ROWS_JS = r"""() => {
  const DATE = /\b\d{1,2}[ \u00a0](Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[ \u00a0]\d{4}\b/;
  const DATE_G = new RegExp(DATE.source, 'g');
  const count = el => ((el.innerText || '').match(DATE_G) || []).length;
  document.querySelectorAll('[data-dse-row]').forEach(e => e.removeAttribute('data-dse-row'));
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  const seen = new Set(), rows = [];
  let n;
  while ((n = walker.nextNode())) {
    if (!DATE.test(n.nodeValue)) continue;
    let el = n.parentElement;
    if (!el || el.closest('header, nav, footer')) continue;
    while (el.parentElement && el.parentElement !== document.body) {
      const p = el.parentElement, txt = p.innerText || '';
      if (count(p) !== 1 || txt.length > 700 || /\bPrev\b[\s\S]*\bNext\b/.test(txt)) break;
      el = p;
    }
    if (seen.has(el)) continue;
    seen.add(el);
    const text = el.innerText || '';
    if (/LATEST MARKET REPORT/i.test(text)) continue;
    const idx = rows.length;
    el.setAttribute('data-dse-row', String(idx));
    rows.push({
      idx, text,
      anchors: [...el.querySelectorAll('a[href]')].map(a => ({
        href: a.href, text: (a.innerText || a.getAttribute('aria-label') || '').trim(),
        dl: a.hasAttribute('download')}))
    });
  }
  return rows;
}"""

INDEX_TABLES_JS = r"""() => [...document.querySelectorAll('table')].map(t => ({
  h: [...t.querySelectorAll('th')].map(x => x.innerText.trim().replace(/\s+/g, ' ')),
  rows: [...t.querySelectorAll('tbody tr')].map(r =>
        [...r.querySelectorAll('td')].map(c => c.innerText.trim().replace(/\s+/g, ' ')))
}))"""


def settle(page, extra=2):
    try:
        page.wait_for_load_state("networkidle", timeout=20000)
    except Exception:  # noqa: BLE001
        pass
    time.sleep(extra)


def extract_rows(page):
    return page.evaluate(EXTRACT_ROWS_JS)


def signature(rows):
    return tuple(r["text"][:80] for r in rows[:3])


def click_next(page):
    loc = page.get_by_role("button", name=re.compile(r"^\s*next\s*$", re.I))
    if loc.count() == 0:
        loc = page.get_by_text(re.compile(r"^\s*Next\s*$"))
    for i in range(loc.count()):
        el = loc.nth(i)
        try:
            if not el.is_visible():
                continue
            cls = (el.get_attribute("class") or "").lower()
            if el.is_disabled() or "disabled" in cls or el.get_attribute("aria-disabled") == "true":
                return False
            el.scroll_into_view_if_needed()
            el.click(timeout=3000)
            return True
        except Exception:  # noqa: BLE001
            continue
    return False


def url_by_click(page, idx):
    """Rows whose download is a bare button: click it and read the download/popup URL."""
    btns = page.locator(f'[data-dse-row="{idx}"] button, [data-dse-row="{idx}"] [role=button]')
    if btns.count() == 0:
        return ""
    btn = btns.nth(btns.count() - 1)
    try:
        with page.expect_download(timeout=8000) as d:
            btn.click(timeout=3000)
        return d.value.url
    except Exception:  # noqa: BLE001
        return ""


# ---------------------------------------------------------------- list datasets
def is_404(page):
    try:
        body = re.sub(r"\s+", " ", page.inner_text("body"))[:200].lower()
    except Exception:  # noqa: BLE001
        return False
    return body.startswith("404") or "could not be found" in body or "page not found" in body


DISCOVER_WORDS = {"announcements": r"announce", "disclosures": r"disclosure",
                  "reports": r"report"}
GUESS_PATHS = {"announcements": ["/en/resources/announcements",
                                 "/en/resources/announcements/overview",
                                 "/en/resources/announcements/overview-announcements",
                                 "/en/resources/announcement",
                                 "/en/announcements"]}


def discover_urls(page, ctx, name):
    """The configured URL gave a 404: collect candidate URLs from the site's own menu
    links, its sitemap and a few path guesses. Everything found is printed."""
    word = re.compile(DISCOVER_WORDS.get(name, name), re.I)
    cands = []
    try:
        page.goto(HOME, wait_until="domcontentloaded", timeout=60000)
        settle(page)
        links = page.evaluate("""() => [...document.querySelectorAll('a[href]')].map(
            a => [a.href, (a.innerText || a.textContent || '').trim()])""")
        for href, text in links:
            if word.search(href) or word.search(text):
                cands.append(href)
    except Exception as e:  # noqa: BLE001
        print(f"  discover {name}: home page failed: {e}")
    for sm in ("/sitemap.xml", "/en/sitemap.xml"):
        try:
            r = ctx.request.get(BASE + sm, timeout=30000)
            if r.ok:
                cands += [u for u in re.findall(r"<loc>([^<]+)</loc>", r.text()) if word.search(u)]
        except Exception:  # noqa: BLE001
            pass
    cands += [BASE + p for p in GUESS_PATHS.get(name, [])]
    seen, out = set(), []
    for u in cands:
        u = u.split("#")[0]
        if u and u not in seen and u.startswith("http") and not re.search(r"\.(pdf|png|jpg)$", u, re.I):
            seen.add(u)
            out.append(u)
    out.sort(key=lambda u: ("overview" not in u, len(u)))  # overview pages first
    print(f"  discover {name}: {len(out)} candidate urls: {out[:12]}")
    return out[:10]


def run_list(page, name, url, state, ctx=None):
    backfill = name not in state["backfilled"]
    path = OUT / f"dse_{name}.csv"
    known = load_keyed(path, "key")
    page.goto(url, wait_until="domcontentloaded", timeout=60000)
    settle(page)
    if ctx is not None and (is_404(page) or not extract_rows(page)):
        print(f"{name}: {url} gave no rows (404={is_404(page)}), looking for the right page")
        for cand in discover_urls(page, ctx, name):
            if cand == url:
                continue
            try:
                page.goto(cand, wait_until="domcontentloaded", timeout=60000)
                settle(page)
                if not is_404(page) and extract_rows(page):
                    print(f"{name}: USE THIS URL -> {cand}  (set DSE_ANN_URL / the matching variable "
                          f"or edit DEFAULT_URLS)")
                    url = cand
                    break
            except Exception:  # noqa: BLE001
                continue
    counts, recs, clicks, last_sig = {}, [], 0, None
    raw_total = 0
    for pageno in range(1, MAX_PAGES + 1):
        rows = extract_rows(page)
        if not rows or signature(rows) == last_sig:
            break
        last_sig = signature(rows)
        raw_total += len(rows)
        dates = []
        for raw in rows:
            rec = parse_row(raw)
            if not rec:
                continue
            dates.append(rec["pub"])
            if backfill and rec["pub"] < START:
                continue
            base = "|".join([name, rec["pub"].isoformat(), norm(rec["title"]),
                             norm(rec["company"]), rec["symbol"]])
            counts[base] = counts.get(base, 0) + 1
            key = hashlib.sha1(f"{base}#{counts[base]}".encode()).hexdigest()[:16]
            url_ = pick_url(raw["anchors"])
            if not url_ and key not in known and clicks < MAX_CLICK_CAPTURES:
                clicks += 1
                url_ = url_by_click(page, raw["idx"])
            important, reason = classify(rec["title"], rec["category"])
            recs.append({"key": key, "pub_date": rec["pub"].isoformat(),
                         "title": rec["title"], "company": rec["company"],
                         "symbol": rec["symbol"], "category": rec["category"],
                         "file_url": url_, "important": important, "reason": reason,
                         "first_seen_eat": now_eat().strftime("%Y-%m-%d %H:%M:%S")})
        if backfill and dates and max(dates) < START:
            break
        if not backfill and pageno >= DAILY_PAGES:
            break
        before = signature(rows)
        if not click_next(page):
            break
        for _ in range(20):  # wait for the list to change
            time.sleep(0.5)
            if signature(extract_rows(page)) != before:
                break
    if not recs:
        try:
            body = re.sub(r"\s+", " ", page.inner_text("body"))[:500]
        except Exception:  # noqa: BLE001
            body = "?"
        raise RuntimeError(f"{name}: no rows read from {url} (date-rows seen on page: "
                           f"{raw_total}; page text starts: {body!r})")
    new = upsert_list(path, recs)
    state["backfilled"].setdefault(name, now_eat().isoformat(timespec="seconds"))
    print(f"{name}: mode={'BACKFILL' if backfill else 'daily'}, read {len(recs)}, "
          f"new {len(new)}, click-captured urls {clicks}")
    return [] if backfill else new


# ---------------------------------------------------------------- indices
def run_indices(page, url):
    page.goto(url, wait_until="domcontentloaded", timeout=60000)
    settle(page)
    tables = page.evaluate(INDEX_TABLES_JS)
    if not any("CLOSE" in t["h"] for t in tables):  # open the Index Watch tab
        try:
            page.get_by_text(re.compile(r"^\s*Index Watch\s*$", re.I)).first.click(timeout=3000)
            settle(page, 1)
            tables = page.evaluate(INDEX_TABLES_JS)
        except Exception:  # noqa: BLE001
            pass
    want = {"52-WK HIGH": "high_52w", "52-WK LOW": "low_52w", "1 YEAR AGO": "one_year_ago",
            "CLOSE": "close", "PREV CLOSE": "prev_close", "CHANGE": "change",
            "CHANGE %": "change_pct"}
    eat = now_eat()
    today = eat.strftime("%Y-%m-%d")
    recs = []
    for ti, t in enumerate([t for t in tables if "CLOSE" in t["h"] and "INDEX CODE" in t["h"]]):
        h = t["h"]
        for r in t["rows"]:
            if len(r) < len(h):
                continue
            rec = {"trade_date": today, "index_code": r[h.index("INDEX CODE")],
                   "index_name": r[h.index("INDEX")], "group": "market" if ti == 0 else "sector",
                   "scraped_eat": eat.strftime("%Y-%m-%d %H:%M:%S"), "source": "page"}
            for col, field in want.items():
                rec[field] = num(r[h.index(col)]) if col in h else 0
            recs.append(rec)
    if len(recs) < 3:
        raise RuntimeError(f"indices: only {len(recs)} index rows read")
    path = OUT / "dse_indices.csv"
    existing = {}
    if path.exists():
        with path.open(newline="", encoding="utf-8") as f:
            existing = {(r["trade_date"], r["index_code"]): r for r in csv.DictReader(f)}
    saved, skipped = 0, 0
    for rec in recs:
        prior = [r for (d, c), r in existing.items()
                 if c == rec["index_code"] and d < today]
        last = max(prior, key=lambda r: r["trade_date"], default=None)
        if last and num(last["close"]) == rec["close"] and num(last["prev_close"]) == rec["prev_close"]:
            skipped += 1  # stale page (weekend / holiday / pre-open)
            continue
        existing[(today, rec["index_code"])] = rec
        saved += 1
    if saved:
        rows = sorted(existing.values(), key=lambda r: (r["trade_date"], r["index_code"]))
        write_rows(path, INDEX_COLS, rows)
    print(f"indices: saved/updated {saved}, skipped stale {skipped}")


# ---------------------------------------------------------------- indices from daily market report PDFs
NUM = r"([\d,]+\.\d+)"
PDF_ROW_RE = re.compile(rf"\(([A-Z]{{2,5}})\)\s*\|?\s*{NUM}(?:\s+{NUM})?(?:\s+{NUM})?")
PDF_NAME_PATTERNS = {  # fallback when the "(CODE)" label is missing
    "DSEI": r"All[- ]?Share", "TSI": r"Tanzania\s+Share", "FSI": r"Foreign\s+Share",
    "IA": r"Industrial\s*&?\s*Allied", "BI": r"Banks?,?\s*Finance",
    "CS": r"Commercial\s+Services",
}
LONG_DATE_RE = re.compile(r"(\d{1,2})\s+(January|February|March|April|May|June|July|August|"
                          r"September|October|November|December)\s+(\d{4})")


def ocr_pdf(data, pages=4):
    """Image-only PDFs have no text layer: render pages with PyMuPDF and OCR them with
    tesseract. Needs `apt-get install tesseract-ocr` and `pip install pymupdf pytesseract`;
    returns "" (and says so) when those are missing."""
    try:
        import fitz  # PyMuPDF
        import pytesseract
        from PIL import Image
        import io
    except ImportError as e:
        print(f"  OCR unavailable ({e}); install tesseract-ocr, pymupdf, pytesseract, pillow")
        return ""
    out = []
    with fitz.open(stream=data, filetype="pdf") as doc:
        for pg in list(doc)[:pages]:
            pix = pg.get_pixmap(dpi=220)
            img = Image.open(io.BytesIO(pix.tobytes("png")))
            out.append(pytesseract.image_to_string(img, config="--psm 6"))
    return "\n".join(out)


def pdf_text(data, tag=""):
    import io
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(data))
    text = "\n".join((pg.extract_text() or "") for pg in reader.pages[:4])
    if len(text.strip()) < 50:  # no text layer
        try:
            DEBUG.mkdir(parents=True, exist_ok=True)
            (DEBUG / f"pdf_{tag or 'sample'}.pdf").write_bytes(data)
        except Exception:  # noqa: BLE001
            pass
        text = ocr_pdf(data)
        try:
            (DEBUG / f"pdf_{tag or 'sample'}_ocr.txt").write_text(text, encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass
        print(f"  pdf {tag}: no text layer, OCR gave {len(text.strip())} chars")
    return text


def parse_index_pdf(text):
    """Key Market Indicators table: '... (DSEI) 2,466.71 2,449.58 2,102.43' =
    today, previous day, a year ago. Returns ({code: (close, prev, year_ago)}, unknown_codes)."""
    flat = re.sub(r"\s+", " ", text)
    found, unknown = {}, set()
    for code, a, b, c in PDF_ROW_RE.findall(flat):
        vals = [float(x.replace(",", "")) for x in (a, b, c) if x]
        if len(vals) < 2:
            continue
        vals = tuple((vals + [0.0])[:3])
        if code in PDF_INDEX_CODES:
            found.setdefault(code, vals)
        else:
            unknown.add(code)
    for code, pat in PDF_NAME_PATTERNS.items():
        if code in found or code not in PDF_INDEX_CODES:
            continue
        m = re.search(rf"{pat}[^\d]{{0,40}}?{NUM}\s+{NUM}(?:\s+{NUM})?", flat, re.I)
        if m:
            vals = [float(x.replace(",", "")) for x in m.groups() if x]
            found[code] = tuple((vals + [0.0])[:3])
    return found, unknown


def fetch_pdf_bytes(ctx, url):
    r = ctx.request.get(url, timeout=60000)
    body = r.body()
    if body[:4] == b"%PDF":
        return body
    m = re.search(rb'(?:href|src)=["\']([^"\']+\.pdf[^"\']*)["\']', body, re.I)  # viewer page
    if m:
        r = ctx.request.get(urljoin(url, m.group(1).decode()), timeout=60000)
        body = r.body()
        if body[:4] == b"%PDF":
            return body
    raise RuntimeError("not a PDF")


def run_pdf_indices(ctx, state):
    """Fill index rows from the daily market report PDFs listed in dse_reports.csv for
    every trading day (since DSE_START) that has no index row yet. Used for the backfill
    and, on later runs, to pick up yesterday's / today's report once it is uploaded."""
    reports = load_keyed(OUT / "dse_reports.csv", "key")
    path = OUT / "dse_indices.csv"
    existing = {}
    if path.exists():
        with path.open(newline="", encoding="utf-8") as f:
            existing = {(r["trade_date"], r["index_code"]): r for r in csv.DictReader(f)}
    have_dates = {d for d, _ in existing}
    failed = state.setdefault("pdf_failed", {})
    todo = sorted((r for r in reports.values()
                   if r["title"].lower().startswith("daily market report") and r["file_url"]
                   and r["pub_date"] >= START.isoformat()),
                  key=lambda r: r["pub_date"])
    ok = bad = 0
    unknown_all = set()
    for r in todo:
        m = re.search(r"\d{4}-\d{2}-\d{2}", r["title"])
        day = m.group(0) if m else r["pub_date"]
        if day in have_dates or failed.get(day, 0) >= MAX_PDF_ATTEMPTS:
            continue
        text = ""
        try:
            text = pdf_text(fetch_pdf_bytes(ctx, r["file_url"]), day)
            found, unknown = parse_index_pdf(text)
            unknown_all |= unknown
            if not found:
                raise RuntimeError("no index rows found in PDF text")
        except Exception as e:  # noqa: BLE001
            failed[day] = failed.get(day, 0) + 1
            bad += 1
            print(f"pdf {day}: {e}")
            if bad <= 2:  # show what the PDF text looks like so the parser can be fixed
                print(f"  chars extracted: {len(text)}; first 700: "
                      f"{re.sub(chr(92) + 's+', ' ', text)[:700]!r}")
            continue
        for code, (close, prev, year_ago) in found.items():
            change = round(close - prev, 2)
            existing[(day, code)] = {
                "trade_date": day, "index_code": code,
                "index_name": KNOWN_INDEX_NAMES.get(code, code),
                "group": "market" if code in ("TSI", "DSEI", "FSI") else "sector",
                "close": close, "prev_close": prev, "change": change,
                "change_pct": round(change / prev * 100, 3) if prev else 0,
                "high_52w": "", "low_52w": "", "one_year_ago": year_ago,
                "scraped_eat": now_eat().strftime("%Y-%m-%d %H:%M:%S"), "source": "pdf"}
        have_dates.add(day)
        ok += 1
        time.sleep(0.3)
    if ok:
        rows = sorted(existing.values(), key=lambda r: (r["trade_date"], r["index_code"]))
        write_rows(path, INDEX_COLS, rows)
    if unknown_all:
        print("WARN index-like codes in PDFs not saved (add via EXTRA_INDEX_CODES):",
              ", ".join(sorted(unknown_all)))
    print(f"pdf indices: parsed {ok} reports, failed {bad}")


# ---------------------------------------------------------------- summary
def write_new_items(new_by_source, indices_note=""):
    lines = [f"# New DSE items - {now_eat().strftime('%Y-%m-%d %H:%M')} EAT", ""]
    total = sum(len(v) for v in new_by_source.values())
    if not total:
        lines.append("No new announcements, disclosures or reports this run.")
    for important in (1, 0):
        items = [(s, r) for s, v in new_by_source.items() for r in v
                 if int(r["important"]) == important]
        if not items:
            continue
        lines += ["## ⭐ Important" if important else "## Other", ""]
        for s, r in items:
            title = f"[{r['title']}]({r['file_url']})" if r["file_url"] else r["title"]
            who = f" - {r['company']}" if r["company"] else ""
            who += f" ({r['symbol']})" if r["symbol"] else ""
            why = f" - *{r['reason']}*" if r["reason"] else ""
            lines.append(f"- {title}{who} · {r['category'] or s} · {r['pub_date']}{why}")
        lines.append("")
    text = "\n".join(lines)
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "dse_new_items.md").write_text(text, encoding="utf-8")
    summary = os.getenv("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(text + "\n")
    print(text)


def dump_debug(page, name):
    try:
        DEBUG.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(DEBUG / f"{name}_fail.png"), full_page=True)
        (DEBUG / f"{name}_fail.html").write_text(page.content(), encoding="utf-8")
        (DEBUG / f"{name}_fail.txt").write_text(page.inner_text("body"), encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        print("could not write debug files:", e)


def main():
    from playwright.sync_api import sync_playwright
    state = load_state()
    failures = []
    new_by_source = {}
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        ctx = browser.new_context(viewport={"width": 1280, "height": 900}, user_agent=UA,
                                  locale="en-US", timezone_id="Africa/Dar_es_Salaam",
                                  accept_downloads=True)
        page = ctx.new_page()
        urls = get_urls()
        for name in LIST_SOURCES:
            try:
                new_by_source[name] = run_list(page, name, urls[name], state, ctx)
                save_state(state)
            except Exception as e:  # noqa: BLE001
                print(f"FAILED {name}:", e)
                dump_debug(page, name)
                failures.append(name)
        if os.getenv("DSE_PDF_INDICES") == "1":  # off by default: DSE serves the report
            try:                                  # PDFs from a private server, not readable here
                run_pdf_indices(ctx, state)
                save_state(state)
            except Exception as e:  # noqa: BLE001
                print("pdf indices failed (ignored):", e)
        else:
            print("pdf indices: skipped (index history comes from the live indices page)")
        try:
            run_indices(page, urls["indices"])
        except Exception as e:  # noqa: BLE001
            print("FAILED indices:", e)
            dump_debug(page, "indices")
            failures.append("indices")
        browser.close()
    write_new_items(new_by_source)
    if failures:
        print("Failed datasets:", ", ".join(failures))
        sys.exit(1)


if __name__ == "__main__":
    main()
