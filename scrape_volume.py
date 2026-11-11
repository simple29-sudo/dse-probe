#!/usr/bin/env python3
"""DSE daily volume scraper (read-only, no login, one page visit per run).

Opens https://dse.co.tz/en/all-equities, clicks "Show all securities" and reads
the full table (volume, turnover, deals, high, low, bid/offer depth, ...), plus
the market totals at the top of the page. Page data is 15 minutes delayed.

Output (appended):
  data/dse_volume.csv         one row per stock per run
  data/dse_market_totals.csv  one row per run (value, volume, trades, index)
`same_as_previous`=1 flags a run identical to the one saved before it
(pre-open or no-trading day: stale data). Nothing is skipped because of it.
`final`=1 marks the after-close run (market Closed and EAT time >= 16:15);
once a final run exists for the day, later scheduled runs skip (FORCE=1 overrides).
On failure it saves debug/volume_fail.png/.html/.txt.
Env options: DSE_VOLUME_URL, OUT_DIR, DEBUG_DIR, FORCE=1
"""
import csv
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

URL = os.getenv("DSE_VOLUME_URL", "https://dse.co.tz/en/all-equities")
OUT = Path(os.getenv("OUT_DIR", "data"))
DEBUG = Path(os.getenv("DEBUG_DIR", "debug"))
EAT = timezone(timedelta(hours=3))
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

COLS = {  # table header -> csv column
    "Symbol": "symbol", "Name": "company", "Out. Bid Vol": "out_bid_vol",
    "Out. Offer Vol": "out_offer_vol", "Close": "close",
    "Ref. Price": "ref_price", "Change (%)": "change_pct",
    "Turnover": "turnover", "Volume": "volume", "Deals": "deals",
    "High": "high", "Low": "low", "MCap (TZS bn)": "mcap_bn",
}
TEXT_COLS = {"symbol", "company"}


def num(s):
    """'1,234' -> 1234, '-1.54%' -> -1.54, '' or '-' -> 0."""
    s = (s or "").replace(",", "").replace("%", "").replace("−", "-").strip()
    try:
        v = float(s)
    except ValueError:
        return 0
    return int(v) if v == int(v) and "." not in s else v


def read_table(page):
    data = page.evaluate("""() => {
        const out = [];
        for (const t of document.querySelectorAll('table')) {
            const h = [...t.querySelectorAll('th')].map(x => x.innerText.trim());
            const rows = [...t.querySelectorAll('tbody tr')].map(r =>
                [...r.querySelectorAll('td')].map(c =>
                    c.innerText.trim().replace(/\\s+/g, ' ')))
                .filter(r => r.length > 5);
            out.push({h, rows});
        }
        return out;
    }""")
    best = max(data, key=lambda t: len(t["rows"]), default=None)
    if not best or "Volume" not in best["h"]:
        return []
    h = best["h"]
    res = []
    for r in best["rows"]:
        rec = {}
        for name, col in COLS.items():
            if name in h and h.index(name) < len(r):
                v = r[h.index(name)]
                rec[col] = v if col in TEXT_COLS else num(v)
        if rec.get("symbol"):
            res.append(rec)
    return res


def read_totals(text):
    def grab(label):
        m = re.search(label + r"\s*\n\s*([\d,\.]+)", text)
        return num(m.group(1)) if m else 0
    idx = re.search(r"DSEI\s*\n\s*(\w+)\s*\n\s*([\d,\.]+)\s*\n\s*([+\-−]?[\d,\.]+)"
                    r"\s*\(\s*([+\-−]?[\d\.]+)\s*%\s*\)", text)
    return {
        "value_tzs": grab(r"VALUE \(TZS\)"),
        "volume": grab(r"\nVOLUME"),
        "capitalization_tzs": grab(r"CAPITALIZATION \(TZS\)"),
        "total_trades": grab(r"TOTAL TRADES"),
        "listed_securities": grab(r"LISTED SECURITIES"),
        "market": idx.group(1).lower() if idx else "",
        "tsi": num(idx.group(2)) if idx else 0,
        "tsi_change": num(idx.group(3)) if idx else 0,
        "tsi_change_pct": num(idx.group(4)) if idx else 0,
    }


def click_text(page, label):
    loc = page.get_by_text(re.compile(rf"^\s*{re.escape(label)}\s*$", re.I))
    for i in range(loc.count()):
        el = loc.nth(i)
        try:
            if not el.is_visible():
                continue
            el.scroll_into_view_if_needed()
            try:
                el.click(timeout=2000)
            except Exception:  # noqa: BLE001
                try:
                    el.click(timeout=2000, force=True)
                except Exception:  # noqa: BLE001
                    el.evaluate("e => e.click()")
            return True
        except Exception:  # noqa: BLE001
            continue
    return False


def run(page):
    page.goto(URL, wait_until="domcontentloaded", timeout=60000)
    try:
        page.wait_for_load_state("networkidle", timeout=20000)
    except Exception:  # noqa: BLE001
        pass
    time.sleep(3)
    totals = read_totals(page.inner_text("body"))
    rows = read_table(page)
    for _ in range(3):  # open "Show all securities" if the table isn't there yet
        if len(rows) >= 10:
            break
        click_text(page, "Show all securities")
        for _ in range(10):
            time.sleep(1)
            rows = read_table(page)
            if len(rows) >= 10:
                break
    if len(rows) < 20:
        raise RuntimeError(f"only {len(rows)} stock rows read (expected ~28)")
    if not totals["volume"] and not totals["total_trades"]:
        print("WARN: market totals not found")
    return totals, rows


def append_csv(path, header, rows):
    new = not path.exists()
    with path.open("a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(header)
        w.writerows(rows)


FLAG = "same_as_previous"


def fingerprint(rows):
    keys = ("volume", "turnover", "deals", "close", "high", "low")
    return {r["symbol"]: tuple(str(num(str(r.get(k, 0)))) for k in keys) for r in rows}


def previous_run(path):
    """Fingerprint of the last saved run in dse_volume.csv, or None."""
    if not path.exists():
        return None
    with path.open(encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    if not rows:
        return None
    last = rows[-1]["scraped_utc"]
    return fingerprint([r for r in rows if r["scraped_utc"] == last])


def add_flag_column(path):
    """Old files without the flag column get it added (blank for old rows)."""
    if not path.exists():
        return
    with path.open(newline="", encoding="utf-8") as f:
        rows = list(csv.reader(f))
    if rows and FLAG not in rows[0]:
        rows[0].append(FLAG)
        rows[1:] = [r + [""] for r in rows[1:]]
        with path.open("w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerows(rows)


def save(totals, rows):
    OUT.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    eat = now.astimezone(EAT)
    date = eat.strftime("%Y-%m-%d")
    final = int(totals["market"] == "closed" and eat.hour * 60 + eat.minute >= 16 * 60 + 15)
    vol_path = OUT / "dse_volume.csv"
    if final and os.getenv("FORCE") != "1" and vol_path.exists():
        with vol_path.open(encoding="utf-8") as f:
            for r in csv.DictReader(f):
                if r.get("trade_date") == date and r.get("final") == "1":
                    print(f"Final data for {date} already saved - skipping.")
                    return
    prev = previous_run(vol_path)
    same = int(prev is not None and prev == fingerprint(rows))
    add_flag_column(vol_path)
    add_flag_column(OUT / "dse_market_totals.csv")
    utc = now.strftime("%Y-%m-%d %H:%M:%S")
    eat_s = eat.strftime("%Y-%m-%d %H:%M:%S")
    cols = list(COLS.values())
    append_csv(vol_path, ["scraped_utc", "scraped_eat", "trade_date", "final"] + cols + [FLAG],
               [[utc, eat_s, date, final] + [r.get(c, 0) for c in cols] + [same] for r in rows])
    tcols = ["value_tzs", "volume", "capitalization_tzs", "total_trades",
             "listed_securities", "market", "tsi", "tsi_change", "tsi_change_pct"]
    append_csv(OUT / "dse_market_totals.csv",
               ["scraped_utc", "scraped_eat", "trade_date", "final"] + tcols + [FLAG],
               [[utc, eat_s, date, final] + [totals[c] for c in tcols] + [same]])
    print(f"Saved {len(rows)} stocks, market={totals['market'] or '?'}, "
          f"total volume={totals['volume']}, final={final}, same_as_previous={same}")


def main():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        ctx = browser.new_context(viewport={"width": 1280, "height": 900},
                                  user_agent=UA, locale="en-US",
                                  timezone_id="Africa/Dar_es_Salaam")
        page = ctx.new_page()
        try:
            save(*run(page))
        except Exception as e:  # noqa: BLE001
            print("FAILED:", e)
            try:
                DEBUG.mkdir(parents=True, exist_ok=True)
                page.screenshot(path=str(DEBUG / "volume_fail.png"), full_page=True)
                (DEBUG / "volume_fail.html").write_text(page.content(), encoding="utf-8")
                (DEBUG / "volume_fail.txt").write_text(page.inner_text("body"), encoding="utf-8")
            except Exception as e2:  # noqa: BLE001
                print("could not write debug files:", e2)
            browser.close()
            sys.exit(1)
        browser.close()


if __name__ == "__main__":
    main()
