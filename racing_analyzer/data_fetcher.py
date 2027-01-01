"""Official HKJC (racing.hkjc.com) Race Card & Recent Results Fetcher."""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import re
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

try:
    import requests
except ImportError:  # pragma: no cover - allows offline cache loading without requests
    requests = None  # type: ignore[assignment]

try:
    from bs4 import BeautifulSoup
except ImportError:  # pragma: no cover - allows offline cache loading without bs4
    BeautifulSoup = None  # type: ignore[assignment]

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
STATIC_DIR = BASE_DIR / "static"
DATA_DIR.mkdir(parents=True, exist_ok=True)
STATIC_DIR.mkdir(parents=True, exist_ok=True)

HKT = timezone(timedelta(hours=8))

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-HK,zh;q=0.9,en;q=0.8",
}

RACECARD_URL = "https://racing.hkjc.com/racing/information/Chinese/Racing/RaceCard.aspx"
RESULTS_URL = "https://racing.hkjc.com/racing/information/Chinese/Racing/LocalResults.aspx"

GOING_KEYWORDS = (
    "好至快地",
    "好至快",
    "好至黏地",
    "好至黏",
    "黏至軟地",
    "黏至軟",
    "大爛地",
    "濕慢地",
    "濕慢",
    "濕快地",
    "濕快",
    "正常場地",
    "好地",
    "快地",
    "黏地",
    "軟地",
    "慢地",
    "封地",
    "濕地",
)

GOING_CANONICAL_MAP: dict[str, str] = {
    "好至快": "好至快地",
    "好至黏": "好至黏地",
    "黏至軟": "黏至軟地",
    "濕慢": "濕慢地",
    "濕快": "濕快地",
}

SCRATCHED_MARKER_RE = re.compile(
    r"(退出競賽|已退出|退出|退賽|停售|取消|SCRATCHED|WITHDRAWN|NON[- ]?RUNNER|SUSPENDED|\bSCR\b|\bWD\b|\bNR\b|\bSUSP\b)",
    re.IGNORECASE,
)


def is_scratched_marker(val: Any) -> bool:
    """Return True if a text value explicitly signals a scratched/withdrawn/suspended runner."""
    if val is None:
        return False
    s = str(val).strip()
    if not s:
        return False
    return bool(SCRATCHED_MARKER_RE.search(s))


def is_runner_scratched(runner: dict[str, Any]) -> bool:
    """Unified scratching detector across racecard rows, GraphQL pools, and analyzed runners."""
    if not isinstance(runner, dict):
        return False
    if runner.get("scratched") is True or runner.get("is_scratched") is True:
        return True
    for key in ("status", "runner_status", "sell_status", "horse_name", "draw_raw", "jockey", "jockey_raw"):
        if is_scratched_marker(runner.get(key)):
            return True
    for key in ("oddsValue", "live_win_odds_raw"):
        if is_scratched_marker(runner.get(key)):
            return True
    raw_odd = runner.get("live_win_odds")
    if isinstance(raw_odd, str) and is_scratched_marker(raw_odd):
        return True
    return False


def filter_scratched_runners(
    runners: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """
    Partition runners into (active_runners, scratched_runners) while ensuring every runner
    carries an explicit boolean `scratched` flag.
    """
    active: list[dict[str, Any]] = []
    scratched: list[dict[str, Any]] = []
    for r in runners or []:
        if not isinstance(r, dict):
            continue
        is_scr = is_runner_scratched(r)
        item = dict(r)
        item["scratched"] = is_scr
        if is_scr:
            item["status"] = "SCRATCHED"
            scratched.append(item)
        else:
            if not item.get("status") or is_scratched_marker(item.get("status")):
                item["status"] = "ACTIVE"
            active.append(item)
    return active, scratched


# CamelCase alias matching spec naming (`filterScratchedRunners`)
filterScratchedRunners = filter_scratched_runners


def compute_scratched_hash(source: Any) -> str:
    """
    Compute deterministic 12-char SHA-256 fingerprint over all scratched runners.

    Accepts:
    - Full meeting dict (`{"races": [...]}`)
    - Single race dict (`{"race_no": 1, "runners": [...]}`)
    - List of race dicts (`[{"race_no": 1, ...}]`)
    - Mapping of `{race_no: [horse_nos]}` or `{race_no: {"scratched_nos": [...]}}`
    """
    by_race: dict[int, set[int]] = {}

    def _add(rno_raw: Any, hnos: Any) -> None:
        try:
            rno = int(rno_raw)
        except Exception:
            return
        if rno <= 0:
            return
        for h in hnos or []:
            try:
                hno = int(h)
            except Exception:
                continue
            if hno > 0:
                by_race.setdefault(rno, set()).add(hno)

    def _ingest_race(r: dict[str, Any]) -> None:
        rno = r.get("race_no")
        if rno is None:
            return
        _add(rno, r.get("scratched_nos") or [])
        for runner in r.get("runners") or []:
            if is_runner_scratched(runner) and runner.get("horse_no") is not None:
                _add(rno, [runner["horse_no"]])

    if isinstance(source, dict):
        if isinstance(source.get("races"), list):
            for r in source["races"]:
                if isinstance(r, dict):
                    _ingest_race(r)
        elif source.get("race_no") is not None and (
            "runners" in source or "scratched_nos" in source
        ):
            _ingest_race(source)
        elif isinstance(source.get("by_race"), dict):
            for rno_k, val in source["by_race"].items():
                if isinstance(val, dict):
                    _add(rno_k, val.get("scratched_nos") or [])
                elif isinstance(val, (list, tuple, set)):
                    _add(rno_k, val)
        else:
            for rno_k, val in source.items():
                if isinstance(val, dict):
                    _add(rno_k, val.get("scratched_nos") or [])
                elif isinstance(val, (list, tuple, set)):
                    _add(rno_k, val)
    elif isinstance(source, list):
        for r in source:
            if isinstance(r, dict):
                _ingest_race(r)

    parts = [
        f"R{rno}:{','.join(str(h) for h in sorted(hset))}"
        for rno, hset in sorted(by_race.items())
        if hset
    ]
    canonical = ";".join(parts) if parts else "NONE"
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]


def build_cache_key(meeting_date: str, venue_code: str, scratched_hash: str) -> str:
    """Build deterministic cache/snapshot key incorporating meeting date, venue, and scratched_hash."""
    dt = str(meeting_date or "unknown").strip()
    vc = re.sub(r"[^A-Za-z0-9]", "", str(venue_code or "HK")).upper() or "HK"
    sh = str(scratched_hash or compute_scratched_hash({})).strip()
    return f"{dt}_{vc}_{sh}"


def _require_scraping_deps() -> None:
    if requests is None or BeautifulSoup is None:
        raise RuntimeError(
            "抓取馬會即時網頁需要安裝 requests 與 beautifulsoup4（pip install -r requirements.txt lxml）"
        )


def _make_soup(html_text: str) -> Any:
    _require_scraping_deps()
    try:
        return BeautifulSoup(html_text, "lxml")
    except Exception:
        return BeautifulSoup(html_text, "html.parser")


def _clean(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _to_int(val: Any) -> int | None:
    s = _clean(val).replace(",", "")
    m = re.search(r"-?\d+", s)
    return int(m.group(0)) if m else None


def _to_float(val: Any) -> float | None:
    s = _clean(val).replace(",", "")
    m = re.search(r"-?\d+(?:\.\d+)?", s)
    return float(m.group(0)) if m else None


def _parse_time_seconds(val: str) -> float | None:
    """Convert HKJC race time string like '2.15.50' or '1:09.94' to total seconds."""
    s = _clean(val)
    if not s or s in ("-", "---"):
        return None
    parts = re.split(r"[:.]", s)
    try:
        if len(parts) == 3:
            return round(int(parts[0]) * 60.0 + int(parts[1]) + int(parts[2]) / 100.0, 2)
        if len(parts) == 2:
            return round(int(parts[0]) + int(parts[1]) / 100.0, 2)
    except Exception:
        return None
    return None


def _parse_lbw(val: str) -> float | None:
    """Parse HKJC '頭馬距離' (lengths behind winner) into float lengths."""
    s = _clean(val)
    if not s or s in ("-", "---"):
        return 0.0
    if "鼻" in s:
        return 0.05
    if "短馬頭" in s or "短頭" in s:
        return 0.1
    if "頭" in s:
        return 0.2
    if "頸" in s:
        return 0.3
    if "多馬位" in s or "遙遙" in s:
        return 20.0

    # Handle formats like "1-1/4", "2-3/4", "1/2", "3/4", "2", "1.5"
    m_mix = re.match(r"^(\d+)-(\d+)/(\d+)$", s)
    if m_mix:
        return round(int(m_mix.group(1)) + int(m_mix.group(2)) / max(1, int(m_mix.group(3))), 2)
    m_frac = re.match(r"^(\d+)/(\d+)$", s)
    if m_frac:
        return round(int(m_frac.group(1)) / max(1, int(m_frac.group(2))), 2)
    num = _to_float(s)
    return round(num, 2) if num is not None else None


def _parse_jockey(raw: str) -> tuple[str, int]:
    """Split '袁幸堯 (-7)' -> ('袁幸堯', 7)."""
    s = _clean(raw)
    m = re.match(r"^(.+?)\s*\(\s*-?(\d+)\s*\)$", s)
    if m:
        return m.group(1).strip(), int(m.group(2))
    return s, 0


def _parse_race_class(text: str) -> str:
    """Extract HKJC race class with priority on 第X班 & Group races over 盃 in trophy names."""
    for pattern in (
        r"(第[一二三四五]班)",
        r"(一級賽|二級賽|三級賽|表列賽|分級賽|四歲馬|新馬賽|香港經典|打吡)",
        r"(盃)",
    ):
        m = re.search(pattern, text)
        if m:
            return m.group(1)
    return ""


def _parse_rating_band(text: str) -> tuple[str, int | None, int | None]:
    """Extract rating band like '60-40', '80+', '(40-0)' -> (band_str, rating_max, rating_min)."""
    m = re.search(r"評分[:：]?\s*(\d+\s*-\s*\d+|\d+\+)", text)
    if not m:
        m = re.search(r"\((\d+\s*-\s*\d+|\d+\+)\)", text)
    if not m:
        return "", None, None
    band = re.sub(r"\s+", "", m.group(1))
    if "-" in band:
        parts = band.split("-")
        hi, lo = int(parts[0]), int(parts[1])
        return band, max(hi, lo), min(hi, lo)
    if band.endswith("+"):
        lo = int(band[:-1])
        return band, None, lo
    return band, None, None


def _is_placeholder_going(val: Any) -> bool:
    s = str(val or "").strip()
    if not s or s in ("-", "---", "N/A", "未知"):
        return True
    return "待掛牌" in s or "未掛牌" in s


def _parse_going(text: str) -> str:
    raw = str(text or "")
    if _is_placeholder_going(raw):
        return ""
    for g in GOING_KEYWORDS:
        if g in raw:
            return GOING_CANONICAL_MAP.get(g, g)
    return ""


def _parse_track_surface(text: str) -> tuple[str, str]:
    """Extract (surface, track) from HKJC header/race_tab text."""
    if "全天候" in text or "泥地" in text:
        return "全天候跑道", "AWT"
    trk_m = re.search(r'["「“]?([A-C](?:\+\d)?)["」”]?\s*賽道', text)
    track = trk_m.group(1) if trk_m else "草地"
    return "草地", track


def _parse_race_header(soup: Any, race_no: int) -> dict[str, Any]:
    """Extract race metadata from RaceCard.aspx header block."""
    block_text = ""
    for el in soup.select(".f_fs13, .margin_top10"):
        txt = _clean(el.get_text(" ", strip=True))
        if f"第 {race_no} 場" in txt or f"第{race_no}場" in txt:
            if len(txt) < len(block_text) or not block_text:
                block_text = txt

    if not block_text:
        full_txt = _clean(soup.get_text(" ", strip=True))
        m_pos = re.search(rf"第\s*{race_no}\s*場", full_txt)
        if m_pos:
            start = max(0, m_pos.start() - 100)
            block_text = full_txt[start : start + 600]
        else:
            block_text = full_txt[:1500]

    # Race name
    name_m = re.search(r"第\s*\d+\s*場\s*[-－]\s*([^\s,，]+)", block_text)
    race_name = name_m.group(1) if name_m else f"第 {race_no} 場"

    # Date
    date_m = re.search(r"(\d{4})年(\d{1,2})月(\d{1,2})日", block_text)
    race_date = (
        f"{int(date_m.group(1)):04d}-{int(date_m.group(2)):02d}-{int(date_m.group(3)):02d}"
        if date_m
        else ""
    )

    # Weekday
    wk_m = re.search(r"(星期[一二三四五六日])", block_text)
    weekday = wk_m.group(1) if wk_m else ""

    # Venue
    if "跑馬地" in block_text:
        venue, venue_code = "跑馬地", "HV"
    elif "沙田" in block_text:
        venue, venue_code = "沙田", "ST"
    else:
        venue, venue_code = "香港", "HK"

    # Post time (HKT)
    time_m = re.search(r"\b(\d{1,2}:\d{2})\b", block_text)
    post_time = time_m.group(1) if time_m else ""

    # Surface, Track & Going
    surface, track = _parse_track_surface(block_text)
    going = _parse_going(block_text)

    # Distance
    dist_m = re.search(r"(\d{3,4})\s*米", block_text)
    distance = int(dist_m.group(1)) if dist_m else 1200

    # Class & Rating Band (prioritize 第X班 over 盃 in trophy race names)
    race_class = _parse_race_class(block_text)
    rating_band, rating_max, rating_min = _parse_rating_band(block_text)

    # Prize (avoid trailing comma)
    prize_m = re.search(r"獎金[:：]\s*(\$\d{1,3}(?:,\d{3})*)", block_text)
    prize = prize_m.group(1) if prize_m else ""

    return {
        "race_no": race_no,
        "race_name": race_name,
        "date": race_date,
        "weekday": weekday,
        "venue": venue,
        "venue_code": venue_code,
        "post_time": post_time,
        "surface": surface,
        "track": track,
        "going": going,
        "distance": distance,
        "race_class": race_class,
        "rating_band": rating_band,
        "rating_max": rating_max,
        "rating_min": rating_min,
        "prize": prize,
    }


def _parse_racecard_runners(soup: Any) -> list[dict[str, Any]]:
    """Parse all runners from table.starter on RaceCard.aspx."""
    tbl = soup.find("table", class_=lambda c: c and "starter" in c)
    if not tbl:
        for t in soup.find_all("table"):
            txt = t.get_text(" ", strip=True)
            if "馬匹編號" in txt and "馬名" in txt and "檔位" in txt and len(t.find_all("tr")) >= 4:
                tbl = t
                break
    if not tbl:
        return []

    rows = tbl.find_all("tr")
    if len(rows) < 2:
        return []

    headers = [_clean(th.get_text(" ", strip=True)) for th in rows[0].find_all(["th", "td"])]
    col_idx = {h: i for i, h in enumerate(headers)}

    def _get(cells: list[str], names: tuple[str, ...]) -> str:
        for n in names:
            if n in col_idx and col_idx[n] < len(cells):
                return cells[col_idx[n]]
        return ""

    runners: list[dict[str, Any]] = []
    for tr in rows[1:]:
        td_els = tr.find_all(["td", "th"])
        cells = [_clean(td.get_text(" ", strip=True)) for td in td_els]
        if len(cells) < 8:
            continue
        horse_no = _to_int(_get(cells, ("馬匹編號", "馬號")))
        horse_name_raw = _get(cells, ("馬名",))
        if not horse_no or not horse_name_raw:
            continue

        # Detect scratched runners via text markers, strikethrough tags/CSS, or missing draw
        draw_raw = _get(cells, ("檔位",))
        draw = _to_int(draw_raw)
        jockey_raw = _get(cells, ("騎師",))
        row_classes = " ".join(tr.get("class") or [])
        row_style = str(tr.get("style") or "")
        row_text = " ".join(cells)
        has_strike = bool(
            tr.find(["s", "del", "strike"])
            or "line-through" in row_style.lower()
            or any("line-through" in str(td.get("style") or "").lower() for td in td_els)
            or re.search(r"scratch|withdrawn", row_classes, re.IGNORECASE)
        )
        scratched_reason = ""
        if is_scratched_marker(horse_name_raw) or is_scratched_marker(draw_raw) or is_scratched_marker(jockey_raw):
            scratched_reason = "排位表標示退出"
        elif is_scratched_marker(row_text) or has_strike:
            scratched_reason = "排位表標示退出／劃線"
        elif not draw:
            scratched_reason = "無檔位（退出／未獲配檔）"

        is_scratched = bool(scratched_reason)
        horse_name = (
            re.sub(
                r"(?:\s*[\(（]\s*(?:已?退出競賽|已?退出|SCR|SCRATCHED)\s*[\)）]|\s+(?:已?退出競賽|已?退出|SCR|SCRATCHED)$)",
                "",
                horse_name_raw,
                flags=re.IGNORECASE,
            ).strip()
            or horse_name_raw
        )

        jockey, claim = _parse_jockey(jockey_raw)
        trainer = _get(cells, ("練馬師",))
        last6_raw = _get(cells, ("6次近績",))
        last6 = [x.strip() for x in last6_raw.split("/") if x.strip()] if last6_raw and last6_raw != "-" else []
        best_time_raw = _get(cells, ("最佳時間",))
        handicap_weight = _to_int(_get(cells, ("負磅",))) or 125
        effective_weight = max(103, handicap_weight - claim)

        runners.append(
            {
                "horse_no": horse_no,
                "horse_name": horse_name,
                "brand_no": _get(cells, ("烙號",)),
                "draw": draw,
                "draw_raw": draw_raw,
                "scratched": is_scratched,
                "status": "SCRATCHED" if is_scratched else "ACTIVE",
                "scratched_reason": scratched_reason,
                "weight": handicap_weight,
                "effective_weight": effective_weight,
                "jockey": jockey,
                "jockey_raw": jockey_raw,
                "claim": claim,
                "trainer": trainer,
                "rating": _to_int(_get(cells, ("評分",))),
                "rating_change": _to_int(_get(cells, ("評分+/-",))) or 0,
                "body_weight": _to_int(_get(cells, ("排位體重", "馬匹體重", "體重"))),
                "body_weight_change": _to_int(_get(cells, ("排位體重+/-", "馬匹體重+/-", "體重+/-"))) or 0,
                "last6_raw": last6_raw,
                "last6": last6,
                "best_time": best_time_raw if best_time_raw not in ("", "-") else None,
                "best_time_sec": _parse_time_seconds(best_time_raw),
                "age": _to_int(_get(cells, ("馬齡",))),
                "season_stakes": _to_int(_get(cells, ("今季獎金",))) or 0,
                "days_since_last": _to_int(_get(cells, ("上賽距今日數",))),
                "gear": _get(cells, ("配備",)),
                "import_type": _get(cells, ("進口類別",)),
            }
        )
    return runners


def _detect_current_race_no(soup: Any) -> int:
    """Detect which RaceNo is actually displayed on the default RaceCard.aspx page."""
    for el in soup.select(".f_fs13, .margin_top10"):
        txt = _clean(el.get_text(" ", strip=True))
        m = re.search(r"第\s*(\d{1,2})\s*場\s*[-－]", txt)
        if m:
            return int(m.group(1))
    full_txt = _clean(soup.get_text(" ", strip=True))
    m_all = re.search(r"第\s*(\d{1,2})\s*場\s*[-－]", full_txt)
    return int(m_all.group(1)) if m_all else 1


def fetch_upcoming_meeting(
    session: Any = None,
    racedate: str | None = None,
    venue_code: str | None = None,
) -> dict[str, Any]:
    """Fetch ALL races of the next upcoming HKJC race meeting (or a specific date/venue if given)."""
    _require_scraping_deps()
    sess = session or requests.Session()
    req_url = RACECARD_URL
    if racedate and venue_code:
        d_slash = str(racedate).strip().replace("-", "/")
        vc = str(venue_code).strip().upper()
        req_url = f"{RACECARD_URL}?racedate={d_slash}&Racecourse={vc}&RaceNo=1"
    resp = sess.get(req_url, headers=HEADERS, timeout=18)
    resp.encoding = "utf-8"
    if resp.status_code != 200:
        return {"ok": False, "error": f"無法連線馬會排位表 (HTTP {resp.status_code})", "races": []}

    soup1 = _make_soup(resp.text)
    # During/after a race meeting, RaceCard.aspx defaults to the current/last race (e.g. R9), NOT R1!
    initial_rno = _detect_current_race_no(soup1)

    # Discover all race URLs (RaceNo=1..N)
    race_urls: dict[int, str] = {}
    racedate_param = ""
    racecourse_param = ""
    for a in soup1.find_all("a", href=True):
        href = a["href"]
        m = re.search(r"racedate=([\d/]+)&Racecourse=([A-Z]+)&RaceNo=(\d+)", href, re.IGNORECASE)
        if m:
            racedate_param = m.group(1)
            racecourse_param = m.group(2)
            rno = int(m.group(3))
            race_urls[rno] = f"{RACECARD_URL}?racedate={racedate_param}&Racecourse={racecourse_param}&RaceNo={rno}"

    # Ensure every race 1..max_rno has an explicit URL (including Race 1 if initial_rno > 1)
    if racedate_param and racecourse_param:
        max_rno = max([initial_rno, *race_urls.keys()])
        for k in range(1, max_rno + 1):
            race_urls.setdefault(
                k,
                f"{RACECARD_URL}?racedate={racedate_param}&Racecourse={racecourse_param}&RaceNo={k}",
            )

    races: list[dict[str, Any]] = []
    # Parse the initially loaded race under its TRUE race_no
    init_meta = _parse_race_header(soup1, initial_rno)
    init_runners = _parse_racecard_runners(soup1)
    if init_runners:
        races.append({**init_meta, "runners": init_runners})

    # Fetch all remaining races in parallel (polite 4 workers)
    other_rnos = sorted(k for k in race_urls.keys() if k != initial_rno)

    def _fetch_one(rno: int) -> dict[str, Any] | None:
        try:
            r = sess.get(race_urls[rno], headers=HEADERS, timeout=15)
            r.encoding = "utf-8"
            if r.status_code != 200:
                return None
            sp = _make_soup(r.text)
            meta = _parse_race_header(sp, rno)
            runners = _parse_racecard_runners(sp)
            if not runners:
                return None
            return {**meta, "runners": runners}
        except Exception:
            return None

    if other_rnos:
        with ThreadPoolExecutor(max_workers=4) as ex:
            futs = [ex.submit(_fetch_one, rno) for rno in other_rnos]
            for fut in as_completed(futs):
                res = fut.result()
                if res:
                    races.append(res)

    races.sort(key=lambda x: x["race_no"])
    for r in races:
        r_scr = sorted(int(h["horse_no"]) for h in r.get("runners", []) if is_runner_scratched(h))
        r["scratched_nos"] = r_scr
        r["scratched_hash"] = compute_scratched_hash({r["race_no"]: r_scr})
    ref_race = next((r for r in races if r.get("date")), races[0] if races else None)
    m_date = ref_race["date"] if ref_race else racedate_param.replace("/", "-")
    m_venue_code = ref_race["venue_code"] if ref_race else racecourse_param
    meeting_scr_hash = compute_scratched_hash(races)
    meeting_info = {
        "date": m_date,
        "weekday": ref_race["weekday"] if ref_race else "",
        "venue": ref_race["venue"] if ref_race else ("跑馬地" if racecourse_param == "HV" else "沙田"),
        "venue_code": m_venue_code,
        "total_races": len(races),
        "scratched_hash": meeting_scr_hash,
        "cache_key": build_cache_key(m_date, m_venue_code, meeting_scr_hash),
        "updated_at": datetime.now(HKT).strftime("%Y-%m-%d %H:%M HKT"),
    }
    return {
        "ok": True,
        "meeting": meeting_info,
        "scratched_hash": meeting_scr_hash,
        "cache_key": meeting_info["cache_key"],
        "races": races,
    }


def parse_running_style_and_kick(pos_str: str, field_size: int) -> tuple[str, float]:
    """
    Classify horse running style and home-straight closing kick from HKJC '沿途走位'.

    Uses all pre-finish sectional positions (not only the first split) so horses that
    improve mid-race to lead (e.g. '5 1 1 1 4') are properly recognized as '領放'.
    Returns: (style_label, late_gain_ratio)
      late_gain_ratio > 0 means closed ground in final split; < 0 means faded.
    """
    nums = [int(x) for x in re.findall(r"\d+", _clean(pos_str))]
    if not nums:
        return "未知", 0.0

    fs = max(4, int(field_size or 12))
    if len(nums) >= 2:
        mid_splits = nums[:-1]
        late_gain = round((nums[-2] - nums[-1]) / fs, 4)
    else:
        mid_splits = nums
        late_gain = 0.0

    first_pos = mid_splits[0]
    avg_mid = sum(mid_splits) / len(mid_splits)
    best_early = min(mid_splits[:2])
    mid_ratio = avg_mid / fs

    # True leader: led early or took command mid-race and stayed on/near lead
    if (first_pos <= 2 and avg_mid <= 2.8) or (best_early == 1 and avg_mid <= 3.0):
        style = "領放"
    elif avg_mid <= 4.2 or mid_ratio <= 0.36:
        style = "跟前"
    elif mid_ratio <= 0.68:
        style = "居中"
    else:
        style = "後上"
    return style, late_gain


def _parse_running_position(pos_str: str, field_size: int) -> str:
    """Backward-compatible wrapper returning running style label."""
    style, _ = parse_running_style_and_kick(pos_str, field_size)
    return style


def _extract_results_race_meta(soup: Any, race_no: int) -> dict[str, Any]:
    """
    Accurately extract venue_code, surface, track, distance, race_class, rating_band, going
    from HKJC LocalResults.aspx without getting fooled by top navigation menu text.
    """
    venue_code = "HK"

    # 1. Most reliable venue detection: Racecourse=HV or Racecourse=ST in page links
    for a in soup.find_all("a", href=True):
        m_vc = re.search(r"Racecourse=(HV|ST)\b", a["href"], re.IGNORECASE)
        if m_vc:
            venue_code = m_vc.group(1).upper()
            break

    # 2. Meeting header block (e.g. "賽事日期: 13/12/2026 沙田")
    if venue_code == "HK":
        for sel in (".raceMeeting_select", "span.f_fl.f_fs13", ".f_fs13"):
            for el in soup.select(sel):
                txt = _clean(el.get_text(" ", strip=True))
                if "賽事日期" in txt or f"第 {race_no} 場" in txt or f"第{race_no}場" in txt:
                    if "跑馬地" in txt:
                        venue_code = "HV"
                        break
                    if "沙田" in txt:
                        venue_code = "ST"
                        break
            if venue_code != "HK":
                break

    # 3. Extract the dedicated race info block (table.race_tab or div.race_tab)
    race_info_txt = ""
    race_tab = soup.select_one(".race_tab")
    if race_tab:
        race_info_txt = _clean(race_tab.get_text(" ", strip=True))

    if not race_info_txt:
        # Fallback: find the smallest table/div containing both "第 X 場" and "米"
        best_txt = ""
        for el in soup.find_all(["table", "div"]):
            txt = _clean(el.get_text(" ", strip=True))
            if (
                (f"第 {race_no} 場" in txt or f"第{race_no}場" in txt)
                and "米" in txt
                and len(txt) < 1200
            ):
                if not best_txt or len(txt) < len(best_txt):
                    best_txt = txt
        race_info_txt = best_txt

    if not race_info_txt:
        # Last resort: locate "第 X 場" anywhere in document body and read the next 500 chars
        full_txt = _clean(soup.get_text(" ", strip=True))
        m_pos = re.search(rf"第\s*{race_no}\s*場", full_txt)
        if m_pos:
            race_info_txt = full_txt[max(0, m_pos.start() - 80) : m_pos.start() + 600]

    # Secondary venue fallback inside race_info_txt
    if venue_code == "HK":
        if "跑馬地" in race_info_txt:
            venue_code = "HV"
        elif "沙田" in race_info_txt:
            venue_code = "ST"

    dist_m = re.search(r"(\d{3,4})\s*米", race_info_txt)
    distance = int(dist_m.group(1)) if dist_m else 1200
    surface, track = _parse_track_surface(race_info_txt)
    race_class = _parse_race_class(race_info_txt)
    rating_band, rating_max, rating_min = _parse_rating_band(race_info_txt)
    going = _parse_going(race_info_txt)

    return {
        "venue_code": venue_code,
        "surface": surface,
        "track": track,
        "distance": distance,
        "race_class": race_class,
        "rating_band": rating_band,
        "rating_max": rating_max,
        "rating_min": rating_min,
        "going": going,
    }


def _extract_results_page_date_and_race(soup: Any) -> tuple[str, int | None]:
    """
    Extract the actual meeting date (YYYY-MM-DD) and race number displayed on a LocalResults.aspx
    page so we can reject HKJC silent fallbacks to the previous race day or wrong race number.
    """
    page_date = ""
    page_race_no: int | None = None

    # 1. Check dedicated date header blocks first (e.g. "賽事日期: 29/12/2026 跑馬地")
    for sel in (".raceMeeting_select", "span.f_fl.f_fs13", ".f_fs13"):
        for el in soup.select(sel):
            txt = _clean(el.get_text(" ", strip=True))
            if not page_date:
                m_dmy = re.search(r"賽事日期[:：]?\s*(\d{1,2})/(\d{1,2})/(\d{4})", txt)
                if m_dmy:
                    page_date = f"{int(m_dmy.group(3)):04d}-{int(m_dmy.group(2)):02d}-{int(m_dmy.group(1)):02d}"
                else:
                    m_zh = re.search(r"(\d{4})年(\d{1,2})月(\d{1,2})日", txt)
                    if m_zh:
                        page_date = f"{int(m_zh.group(1)):04d}-{int(m_zh.group(2)):02d}-{int(m_zh.group(3)):02d}"
            if page_date:
                break
        if page_date:
            break

    # Fallback: check selected <option selected> in date dropdown or full text "賽事日期: DD/MM/YYYY"
    if not page_date:
        sel_opt = soup.select_one("select option[selected]")
        if sel_opt:
            m_opt = re.match(r"^\s*(\d{1,2})/(\d{1,2})/(\d{4})\s*$", sel_opt.get_text(strip=True))
            if m_opt:
                page_date = f"{int(m_opt.group(3)):04d}-{int(m_opt.group(2)):02d}-{int(m_opt.group(1)):02d}"
    if not page_date:
        full_txt = _clean(soup.get_text(" ", strip=True))
        m_full = re.search(r"賽事日期[:：]\s*(\d{1,2})/(\d{1,2})/(\d{4})", full_txt)
        if m_full:
            page_date = f"{int(m_full.group(3)):04d}-{int(m_full.group(2)):02d}-{int(m_full.group(1)):02d}"

    # 2. Extract displayed race number from dedicated .race_tab block
    race_tab = soup.select_one(".race_tab")
    if race_tab:
        rt_txt = _clean(race_tab.get_text(" ", strip=True))
        m_rno = re.search(r"第\s*(\d{1,2})\s*場", rt_txt)
        if m_rno:
            page_race_no = int(m_rno.group(1))

    return page_date, page_race_no


def _parse_results_page(html_text: str, date_str: str, race_no: int) -> list[dict[str, Any]]:
    """Parse one race's official results from LocalResults.aspx with strict date/race verification."""
    soup = _make_soup(html_text)
    full_txt = _clean(soup.get_text(" ", strip=True))
    if "沒有相關資料" in full_txt:
        return []

    # Reject HKJC silent fallback pages (e.g. querying an unrun today date returns previous race day!)
    req_date = str(date_str or "").strip()[:10]
    page_date, page_race_no = _extract_results_page_date_and_race(soup)
    if req_date and page_date and page_date != req_date:
        return []
    if page_race_no is not None and int(page_race_no) != int(race_no):
        return []

    meta = _extract_results_race_meta(soup, race_no)

    tbl = None
    for t in soup.find_all("table"):
        txt = t.get_text(" ", strip=True)
        if "馬名" in txt and "獨贏" in txt and "檔位" in txt and len(t.find_all("tr")) >= 4:
            tbl = t
            break
    if not tbl:
        return []

    rows = tbl.find_all("tr")
    headers = [_clean(th.get_text(" ", strip=True)) for th in rows[0].find_all(["th", "td"])]
    col_idx = {h: i for i, h in enumerate(headers)}

    def _get(cells: list[str], key_sub: str) -> str:
        for h, idx in col_idx.items():
            if key_sub in h and idx < len(cells):
                return cells[idx]
        return ""

    valid_rows = []
    for tr in rows[1:]:
        cells = [_clean(td.get_text(" ", strip=True)) for td in tr.find_all(["td", "th"])]
        if len(cells) < 10:
            continue
        pla = _to_int(_get(cells, "名次"))
        name_raw = _get(cells, "馬名")
        if not pla or not name_raw:
            continue
        valid_rows.append((pla, cells, name_raw))

    field_size = len(valid_rows)
    out: list[dict[str, Any]] = []
    for pla, cells, name_raw in valid_rows:
        # Split '馬寶寶 (K586)' -> name, brand_no
        bm = re.match(r"^(.+?)\s*\(([A-Z]\d+)\)$", name_raw)
        horse_name = bm.group(1).strip() if bm else name_raw
        brand_no = bm.group(2) if bm else ""
        jockey, _ = _parse_jockey(_get(cells, "騎師"))
        trainer = _get(cells, "練馬師")
        actual_weight = _to_int(_get(cells, "負磅"))
        body_weight = _to_int(_get(cells, "體重"))
        draw = _to_int(_get(cells, "檔位"))
        lbw_raw = _get(cells, "頭馬距離")
        lbw = _parse_lbw(lbw_raw) if pla > 1 else 0.0
        run_pos = _get(cells, "走位")
        finish_time_sec = _parse_time_seconds(_get(cells, "完成時間"))
        win_odds = _to_float(_get(cells, "獨贏"))
        style, late_gain = parse_running_style_and_kick(run_pos, field_size)

        out.append(
            {
                "date": date_str,
                "venue_code": meta["venue_code"],
                "surface": meta["surface"],
                "track": meta["track"],
                "going": meta["going"],
                "distance": meta["distance"],
                "race_class": meta["race_class"],
                "rating_band": meta["rating_band"],
                "race_no": race_no,
                "field_size": field_size,
                "place": pla,
                "horse_name": horse_name,
                "brand_no": brand_no,
                "jockey": jockey,
                "trainer": trainer,
                "actual_weight": actual_weight,
                "body_weight": body_weight,
                "draw": draw,
                "lbw": lbw,
                "running_pos": run_pos,
                "style": style,
                "late_gain": late_gain,
                "finish_time_sec": finish_time_sec,
                "win_odds": win_odds,
            }
        )
    return out


def fetch_recent_results(
    max_meetings: int = 16,
    session: Any = None,
) -> list[dict[str, Any]]:
    """Fetch official results from the most recent `max_meetings` HKJC race days."""
    _require_scraping_deps()
    sess = session or requests.Session()
    try:
        r0 = sess.get(RESULTS_URL, headers=HEADERS, timeout=15)
        r0.encoding = "utf-8"
        if r0.status_code != 200:
            return []
    except Exception:
        return []

    soup0 = _make_soup(r0.text)
    raw_dates = [o.get_text(strip=True) for o in soup0.select("select option")]
    # Parse dd/mm/yyyy dates strictly in the past (<= today HKT)
    today_hkt = datetime.now(HKT).date()
    meeting_dates: list[str] = []
    for d in raw_dates:
        m = re.match(r"^(\d{2})/(\d{2})/(\d{4})$", d)
        if not m:
            continue
        dt_obj = datetime(int(m.group(3)), int(m.group(2)), int(m.group(1))).date()
        if dt_obj <= today_hkt:
            meeting_dates.append(f"{m.group(3)}/{m.group(2)}/{m.group(1)}")
        if len(meeting_dates) >= max_meetings:
            break

    # For each meeting date, fetch Race 1 first to discover how many races ran, then fetch R2..RN
    tasks: list[tuple[str, int]] = []
    all_records: list[dict[str, Any]] = []

    def _fetch_race_res(d_slash: str, rno: int) -> tuple[str, int, str]:
        url = f"{RESULTS_URL}?RaceDate={d_slash}&RaceNo={rno}"
        try:
            r = sess.get(url, headers=HEADERS, timeout=14)
            r.encoding = "utf-8"
            return d_slash, rno, r.text if r.status_code == 200 else ""
        except Exception:
            return d_slash, rno, ""

    # Step 1: Fetch Race 1 of each meeting date to discover race count
    with ThreadPoolExecutor(max_workers=4) as ex:
        futs = [ex.submit(_fetch_race_res, d, 1) for d in meeting_dates]
        for fut in as_completed(futs):
            d_slash, _, html_txt = fut.result()
            if not html_txt:
                continue
            d_iso = d_slash.replace("/", "-")
            recs = _parse_results_page(html_txt, d_iso, 1)
            if not recs:
                # Race 1 has no valid results for this date (e.g. unrun race day); skip R2..RN
                continue
            all_records.extend(recs)
            # Find max race number from links on page
            sp = _make_soup(html_txt)
            rnos = set()
            for a in sp.find_all("a", href=True):
                rm = re.search(r"RaceNo=(\d+)", a["href"], re.IGNORECASE)
                if rm:
                    rnos.add(int(rm.group(1)))
            max_r = max(rnos) if rnos else 9
            for rno in range(2, min(max_r, 12) + 1):
                tasks.append((d_slash, rno))

    # Step 2: Fetch R2..RN across meetings politely
    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = [ex.submit(_fetch_race_res, d, rno) for d, rno in tasks]
        for fut in as_completed(futs):
            d_slash, rno, html_txt = fut.result()
            if not html_txt:
                continue
            recs = _parse_results_page(html_txt, d_slash.replace("/", "-"), rno)
            all_records.extend(recs)

    all_records.sort(key=lambda x: (x["date"], x["race_no"], x["place"]))
    return all_records


def refresh_racing_data(max_meetings: int = 16) -> dict[str, Any]:
    """Fetch upcoming HKJC meeting race cards + recent official results + weather/track and cache to data/."""
    _require_scraping_deps()
    from weather_track import fetch_meeting_weather_and_track, save_weather_track_cache

    sess = requests.Session()
    meeting_data = fetch_upcoming_meeting(session=sess)
    results_data = fetch_recent_results(max_meetings=max_meetings, session=sess)

    weather_track_data: dict[str, Any] | None = None
    if meeting_data.get("ok") and meeting_data.get("races"):
        try:
            weather_track_data = fetch_meeting_weather_and_track(
                meeting_data.get("meeting", {}),
                meeting_data.get("races", []),
                session=sess,
            )
            save_weather_track_cache(weather_track_data)
        except Exception:
            weather_track_data = None
        with open(DATA_DIR / "racecard.json", "w", encoding="utf-8") as f:
            json.dump(meeting_data, f, ensure_ascii=False, indent=2)

    if results_data:
        with open(DATA_DIR / "recent_results.json", "w", encoding="utf-8") as f:
            json.dump(results_data, f, ensure_ascii=False, indent=2)

    summary = {
        "ok": bool(meeting_data.get("ok")),
        "updated_at": datetime.now(HKT).strftime("%Y-%m-%d %H:%M HKT"),
        "meeting": meeting_data.get("meeting", {}),
        "races_count": len(meeting_data.get("races", [])),
        "runners_count": sum(len(r.get("runners", [])) for r in meeting_data.get("races", [])),
        "history_starts": len(results_data),
        "history_meetings": len({x["date"] for x in results_data}),
        "weather_track_ok": bool(weather_track_data and weather_track_data.get("ok")),
    }
    with open(DATA_DIR / "meta.json", "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
    return summary


def load_racecard() -> dict[str, Any]:
    path = DATA_DIR / "racecard.json"
    if not path.exists():
        return {"ok": False, "meeting": {}, "races": []}
    return json.loads(path.read_text(encoding="utf-8"))


def load_recent_results() -> list[dict[str, Any]]:
    path = DATA_DIR / "recent_results.json"
    if not path.exists():
        return []
    return json.loads(path.read_text(encoding="utf-8"))


HKJC_DIRECT_GRAPHQL_URL = "https://info.cld.hkjc.com/graphql/base/"

# Live-verified HKJC whitelisted GraphQL query (`sp4e_racing_pmPool`) used for schedule/race-day probe
# because HKJC enforces a strict server-side GraphQL query whitelist (custom queries get WHITELIST_ERROR).
RACE_SCHEDULE_GRAPHQL_QUERY = (
    "query sp4e_racing_pmPool($date: String, $venueCode: String, $oddsTypes: [OddsType], $raceNo: Int) { "
    "raceMeetings(date: $date, venueCode: $venueCode) { "
    "pmPools(oddsTypes: $oddsTypes, raceNo: $raceNo) { "
    "id status sellStatus oddsType lastUpdateTime oddsLastUpdateTime "
    "guarantee minTicketCost name_en name_ch "
    "leg { number races } "
    "cWinSelections { composite name_ch name_en starters } "
    "oddsNodes { combString oddsValue hotFavourite oddsDropValue "
    "bankerOdds { combString oddsValue } } } } }"
)


def parse_post_time_hkt(meeting_date: str, post_time: Any) -> datetime | None:
    """Parse 'HH:MM', 'HH:MM:SS', or ISO-8601 postTime into timezone-aware HKT datetime."""
    raw = str(post_time or "").strip()
    if not raw:
        return None
    if "T" in raw:
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=HKT)
            return dt.astimezone(HKT)
        except Exception:
            pass
    m = re.match(r"^\s*(\d{1,2}):(\d{2})(?::(\d{2}))?\s*$", raw)
    if not m or not meeting_date:
        return None
    try:
        base = datetime.strptime(str(meeting_date)[:10], "%Y-%m-%d")
        return base.replace(
            hour=int(m.group(1)),
            minute=int(m.group(2)),
            second=int(m.group(3) or 0),
            tzinfo=HKT,
        )
    except Exception:
        return None


def _normalize_post_time_hhmm(meeting_date: str, post_time: Any) -> str:
    dt = parse_post_time_hkt(meeting_date, post_time)
    if dt is not None:
        return dt.strftime("%H:%M")
    m = re.search(r"\b(\d{1,2}:\d{2})\b", str(post_time or ""))
    return m.group(1) if m else ""


def evaluate_pre_race_window(
    races: list[dict[str, Any]],
    meeting_date: str,
    now_hkt: datetime | None = None,
    pre_window_minutes: int = 35,
    post_grace_minutes: int = 5,
) -> dict[str, Any]:
    """
    Evaluate which races of `meeting_date` fall inside the pre-race odds capture window:
    `[post_time - pre_window_minutes, post_time + post_grace_minutes]` (default T-35m to T+5m).
    """
    now_dt = now_hkt or datetime.now(HKT)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=HKT)
    else:
        now_dt = now_dt.astimezone(HKT)

    schedule: list[dict[str, Any]] = []
    in_window_races: list[int] = []
    upcoming_races: list[int] = []
    post_dts: list[tuple[int, datetime, str]] = []

    for r in sorted(races or [], key=lambda x: int(x.get("race_no") or 0)):
        rno = int(r.get("race_no") or 0)
        if rno <= 0:
            continue
        pt_str = _normalize_post_time_hhmm(meeting_date, r.get("post_time"))
        pt_dt = parse_post_time_hkt(meeting_date, r.get("post_time"))
        mins_to_post: float | None = None
        in_win = False
        if pt_dt is not None:
            mins_to_post = round((pt_dt - now_dt).total_seconds() / 60.0, 2)
            post_dts.append((rno, pt_dt, pt_str))
            if -float(post_grace_minutes) <= mins_to_post <= float(pre_window_minutes):
                in_win = True
                in_window_races.append(rno)
            if mins_to_post >= -float(post_grace_minutes):
                upcoming_races.append(rno)
        schedule.append(
            {
                "race_no": rno,
                "post_time": pt_str,
                "minutes_to_post": mins_to_post,
                "in_window": in_win,
            }
        )

    first_post_time = post_dts[0][2] if post_dts else ""
    last_post_time = post_dts[-1][2] if post_dts else ""
    meeting_window_active = False
    if post_dts:
        win_start = post_dts[0][1] - timedelta(minutes=pre_window_minutes)
        win_end = post_dts[-1][1] + timedelta(minutes=post_grace_minutes)
        meeting_window_active = win_start <= now_dt <= win_end

    next_race_no: int | None = None
    next_post_time = ""
    minutes_to_next_race: float | None = None
    for item in schedule:
        mtp = item.get("minutes_to_post")
        if mtp is not None and mtp >= -float(post_grace_minutes):
            next_race_no = int(item["race_no"])
            next_post_time = str(item.get("post_time") or "")
            minutes_to_next_race = float(mtp)
            break

    return {
        "window_active": len(in_window_races) > 0,
        "meeting_window_active": meeting_window_active,
        "in_window_races": in_window_races,
        "upcoming_races": upcoming_races,
        "first_post_time": first_post_time,
        "last_post_time": last_post_time,
        "next_race_no": next_race_no,
        "next_post_time": next_post_time,
        "minutes_to_next_race": minutes_to_next_race,
        "pre_window_minutes": int(pre_window_minutes),
        "post_grace_minutes": int(post_grace_minutes),
        "races_schedule": schedule,
    }


def _graphql_headers_for_endpoint(endpoint: str) -> dict[str, str]:
    ep = str(endpoint or "").strip().lower()
    is_direct = "info.cld.hkjc.com" in ep or "bet.hkjc.com" in ep
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Accept-Encoding": "gzip",
        "User-Agent": HEADERS["User-Agent"],
    }
    if is_direct:
        headers["Origin"] = "https://bet.hkjc.com"
        headers["Referer"] = "https://bet.hkjc.com/"
    else:
        proxy_token = os.environ.get("HKJC_PROXY_TOKEN", "").strip()
        if proxy_token:
            headers["X-Proxy-Token"] = proxy_token
    return headers


def probe_race_day_via_graphql(
    target_date: str,
    endpoint: str | None = None,
    timeout_sec: float = 12.0,
    transport: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    venue_code: str = "ST",
) -> dict[str, Any]:
    """
    Lightweight race-day schedule probe via HKJC whitelisted `sp4e_racing_pmPool` GraphQL query
    (or Cloudflare Worker `hkjc_proxy_worker.js`).

    Note: HKJC enforces a strict query allowlist (custom queries return WHITELIST_ERROR) and
    `sp4e_racing_pmPool` returns the next active selling meeting even on non-race days, with
    pool IDs like `MTG_YYYYMMDD_0001WIN1`. We strictly compare the extracted pool meeting date
    against `target_date` so non-race days return `is_race_day=False` + `next_meeting_date`.
    """
    ep = (
        str(endpoint).strip()
        if endpoint is not None and str(endpoint).strip()
        else (os.environ.get("HKJC_PROXY_URL", "").strip() or HKJC_DIRECT_GRAPHQL_URL)
    )
    target_iso = str(target_date).strip()[:10]
    payload = {
        "operationName": "sp4e_racing_pmPool",
        "variables": {
            "date": target_iso,
            "venueCode": str(venue_code or "ST").strip().upper(),
            "oddsTypes": ["WIN"],
            "raceNo": 1,
        },
        "query": RACE_SCHEDULE_GRAPHQL_QUERY,
    }
    try:
        if transport is not None:
            body = transport(payload)
        elif requests is not None:
            resp = requests.post(
                ep,
                json=payload,
                headers=_graphql_headers_for_endpoint(ep),
                timeout=timeout_sec,
            )
            resp.raise_for_status()
            body = resp.json()
        else:
            req = urllib.request.Request(
                ep,
                data=json.dumps(payload).encode("utf-8"),
                headers=_graphql_headers_for_endpoint(ep),
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                raw = resp.read()
                if resp.headers.get("Content-Encoding") == "gzip" or raw[:2] == b"\x1f\x8b":
                    raw = gzip.decompress(raw)
                body = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        return {"ok": False, "is_race_day": False, "error": str(exc), "races": []}

    if (body or {}).get("errors"):
        err_msgs = "; ".join(str(e.get("message", e)) for e in ((body or {}).get("errors") or [])[:2])
        return {"ok": False, "is_race_day": False, "error": err_msgs, "races": []}

    meetings = ((body or {}).get("data") or {}).get("raceMeetings") or []
    matched = None
    detected_next_date = ""
    for m in meetings:
        if not isinstance(m, dict):
            continue
        m_dt = str(m.get("date") or "").strip()[:10]
        if not m_dt:
            for pool in m.get("pmPools") or []:
                if not isinstance(pool, dict):
                    continue
                pid = str(pool.get("id") or "")
                dm = re.match(r"^MTG_(\d{4})(\d{2})(\d{2})_", pid)
                if dm:
                    m_dt = f"{dm.group(1)}-{dm.group(2)}-{dm.group(3)}"
                    break
        if m_dt == target_iso:
            matched = (m, m_dt)
            break
        if m_dt and not detected_next_date:
            detected_next_date = m_dt
        elif not m_dt and (m.get("races") or m.get("pmPools")):
            matched = (m, target_iso)
            break

    if matched is None:
        return {
            "ok": True,
            "is_race_day": False,
            "date": target_iso,
            "next_meeting_date": detected_next_date,
            "venue_code": "",
            "races": [],
        }

    m_obj, m_date = matched
    vc = str(m_obj.get("venueCode") or "").strip().upper()
    venue = "跑馬地" if vc == "HV" else ("沙田" if vc == "ST" else "香港")
    races_out: list[dict[str, Any]] = []
    for r in m_obj.get("races") or []:
        if not isinstance(r, dict):
            continue
        rno = _to_int(r.get("no") or r.get("raceNo") or r.get("race_no"))
        if not rno:
            continue
        races_out.append(
            {
                "race_no": rno,
                "post_time": _normalize_post_time_hhmm(m_date, r.get("postTime") or r.get("post_time")),
                "status": str(r.get("status") or ""),
                "venue_code": vc,
                "venue": venue,
                "date": m_date,
            }
        )
    if not races_out and (m_obj.get("pmPools") or []):
        pool_rnos: set[int] = set()
        for p in m_obj.get("pmPools") or []:
            if not isinstance(p, dict):
                continue
            for rn in ((p.get("leg") or {}).get("races") or []):
                rn_i = _to_int(rn)
                if rn_i:
                    pool_rnos.add(rn_i)
        for rn_i in sorted(pool_rnos or {1}):
            races_out.append(
                {
                    "race_no": rn_i,
                    "post_time": "",
                    "status": str(((m_obj.get("pmPools") or [{}])[0] or {}).get("sellStatus") or ""),
                    "venue_code": vc,
                    "venue": venue,
                    "date": m_date,
                }
            )
    races_out.sort(key=lambda x: x["race_no"])
    return {
        "ok": True,
        "is_race_day": True,
        "date": m_date,
        "venue_code": vc,
        "venue": venue,
        "meeting_status": str(m_obj.get("status") or ""),
        "races": races_out,
    }


def _atomic_write_json_local(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _load_locked_going_from_snapshots(
    meeting_date: str,
    venue_code: str = "",
    snapshots_dir: Path | None = None,
) -> tuple[set[int], dict[int, str]]:
    """
    Read persisted `prediction_snapshots/` for `meeting_date` to discover already-locked races
    and the going label recorded when each locked race froze.
    """
    s_dir = snapshots_dir or (DATA_DIR / "prediction_snapshots")
    if not meeting_date or not s_dir.exists():
        return set(), {}
    vc = re.sub(r"[^A-Za-z0-9]", "", str(venue_code or "")).upper()
    candidates: list[Path] = []
    if vc:
        pref = s_dir / f"{meeting_date}_{vc}.json"
        if pref.exists():
            candidates.append(pref)
    if not candidates:
        candidates = [p for p in sorted(s_dir.glob(f"{meeting_date}*.json")) if p.is_file()]
    if not candidates:
        return set(), {}
    try:
        doc = json.loads(candidates[0].read_text(encoding="utf-8"))
    except Exception:
        return set(), {}
    locked_rnos: set[int] = set()
    locked_going: dict[int, str] = {}
    for r in doc.get("races") or []:
        if not isinstance(r, dict) or r.get("race_no") is None:
            continue
        if r.get("locked"):
            rno = int(r["race_no"])
            locked_rnos.add(rno)
            g = str(r.get("going") or "").strip()
            if g:
                locked_going[rno] = g
    return locked_rnos, locked_going


def fetch_live_track_going(
    meeting_date: str,
    venue_code: str = "",
    race_nos: list[int] | None = None,
    surface_by_race: dict[int, str] | None = None,
    session: Any = None,
    fetch_all_races: bool = False,
) -> dict[str, Any]:
    """
    Lightweight live HKJC track going fetcher:
    1. Queries HKJC `RaceCard.aspx` for representative unlocked turf & AWT race(s) (or all
       specified unlocked races if `fetch_all_races=True`) to extract official per-race going
       from HKJC's live race header (where HKJC publishes race-day going changes in real time).
    2. Falls back / supplements with `weather_track.HKJC_TRACK_URLS` for penetrometer / Clegg
       hammer readings if available.
    """
    from weather_track import HKJC_TRACK_URLS, normalize_going_label, parse_hkjc_track_conditions_html

    now_str = datetime.now(HKT).strftime("%Y-%m-%d %H:%M HKT")
    out: dict[str, Any] = {
        "ok": False,
        "meeting_date": str(meeting_date or "").strip()[:10],
        "venue_code": str(venue_code or "").strip().upper(),
        "turf_going": "",
        "awt_going": "",
        "by_race": {},
        "penetrometer": None,
        "clegg_hammer": None,
        "source": "",
        "updated_at": now_str,
    }
    if requests is None or BeautifulSoup is None:
        return out

    sess = session or requests.Session()
    m_date = out["meeting_date"]
    vc = out["venue_code"]
    rnos_clean = sorted({int(x) for x in (race_nos or []) if int(x) > 0})
    surf_map = {int(k): str(v) for k, v in (surface_by_race or {}).items()}

    # Choose minimal representative races (1 unlocked turf + 1 unlocked AWT) to keep polling fast (~0.3s)
    target_rnos: list[int] = []
    if fetch_all_races and rnos_clean:
        target_rnos = rnos_clean
    elif rnos_clean:
        turf_rno = next((r for r in rnos_clean if surf_map.get(r, "草地") != "全天候跑道"), None)
        awt_rno = next((r for r in rnos_clean if surf_map.get(r) == "全天候跑道"), None)
        if turf_rno is not None:
            target_rnos.append(turf_rno)
        if awt_rno is not None:
            target_rnos.append(awt_rno)
        if not target_rnos:
            target_rnos.append(rnos_clean[0])

    # 1. Primary source: live HKJC RaceCard.aspx race header (officially updated on race day!)
    if m_date and vc and target_rnos:
        d_slash = m_date.replace("-", "/")
        for rno in target_rnos:
            try:
                url = f"{RACECARD_URL}?racedate={d_slash}&Racecourse={vc}&RaceNo={rno}"
                resp = sess.get(url, headers=HEADERS, timeout=12)
                if resp.status_code != 200 or len(resp.text) < 500:
                    continue
                resp.encoding = "utf-8"
                sp = _make_soup(resp.text)
                meta = _parse_race_header(sp, rno)
                if meta.get("date") and meta["date"] != m_date:
                    continue
                surf = meta.get("surface") or surf_map.get(rno, "草地")
                g = normalize_going_label(meta.get("going"), surface=surf)
                if g:
                    out["by_race"][rno] = g
                    if surf == "全天候跑道":
                        if not out["awt_going"]:
                            out["awt_going"] = g
                    elif not out["turf_going"]:
                        out["turf_going"] = g
                    out["ok"] = True
                    out["source"] = "馬會排位表掛牌"
            except Exception:
                continue

    # 2. Secondary / supplemental source: HKJC TrackConditions / Weather pages (penetrometer / Clegg / fallback going)
    need_turf = not out["turf_going"]
    need_awt = any(v == "全天候跑道" for v in surf_map.values()) and not out["awt_going"]
    if need_turf or need_awt or out["penetrometer"] is None:
        for url in HKJC_TRACK_URLS:
            try:
                r = sess.get(url, headers=HEADERS, timeout=10)
                if r.status_code != 200 or len(r.text) < 500:
                    continue
                r.encoding = "utf-8"
                parsed = parse_hkjc_track_conditions_html(r.text)
                if not parsed:
                    continue
                if need_turf and parsed.get("turf_going"):
                    g_t = normalize_going_label(parsed["turf_going"], surface="草地")
                    if g_t:
                        out["turf_going"] = g_t
                        out["ok"] = True
                        out["source"] = out["source"] or "馬會場地報告"
                if need_awt and parsed.get("awt_going"):
                    g_a = normalize_going_label(parsed["awt_going"], surface="全天候跑道")
                    if g_a:
                        out["awt_going"] = g_a
                        out["ok"] = True
                        out["source"] = out["source"] or "馬會場地報告"
                if parsed.get("penetrometer") is not None and out["penetrometer"] is None:
                    out["penetrometer"] = parsed["penetrometer"]
                if parsed.get("clegg_hammer") is not None and out["clegg_hammer"] is None:
                    out["clegg_hammer"] = parsed["clegg_hammer"]
                if out["turf_going"] and out["penetrometer"] is not None:
                    break
            except Exception:
                continue

    return out


def apply_going_update_to_racecard(
    racecard: dict[str, Any],
    going_info: dict[str, Any] | None = None,
    locked_race_nos: set[int] | None = None,
    locked_going_by_race: dict[int, str] | None = None,
) -> dict[str, Any]:
    """
    Apply latest official HKJC track going onto `racecard["races"]` and `racecard["meeting"]`.

    Safety rules:
    - Races in `locked_race_nos` NEVER have their `going` overwritten by later mid-meeting changes
      (if `locked_going_by_race` supplies the locked-time going, it is preserved verbatim).
    - Unlocked races update whenever a real (non-placeholder) going is available, and are never
      downgraded from a real going back to empty / '待掛牌'.
    """
    from weather_track import normalize_going_label

    locked_set = {int(x) for x in (locked_race_nos or set()) if int(x) > 0}
    locked_map = {int(k): str(v) for k, v in (locked_going_by_race or {}).items() if v}
    g_info = going_info or {}
    by_race = {
        int(k): str(v)
        for k, v in (g_info.get("by_race") or {}).items()
        if str(k).isdigit() and v
    }
    inc_turf = normalize_going_label(g_info.get("turf_going"), surface="草地")
    inc_awt = normalize_going_label(g_info.get("awt_going"), surface="全天候跑道")
    g_source = str(g_info.get("source") or "馬會掛牌")
    now_str = str(g_info.get("updated_at") or datetime.now(HKT).strftime("%Y-%m-%d %H:%M HKT"))

    changed_races: list[dict[str, Any]] = []
    latest_turf = inc_turf
    latest_awt = inc_awt

    for race in racecard.get("races") or []:
        if not isinstance(race, dict) or race.get("race_no") is None:
            continue
        rno = int(race["race_no"])
        surf = str(race.get("surface") or "草地")
        old_g = str(race.get("going") or "").strip()

        if rno in locked_set:
            # Strictly preserve the going recorded when this race locked!
            preserved_g = locked_map.get(rno) or old_g
            if preserved_g and preserved_g != old_g:
                race["going"] = preserved_g
            continue

        cand_raw = by_race.get(rno) or (inc_awt if surf == "全天候跑道" else inc_turf)
        cand_norm = normalize_going_label(cand_raw, surface=surf)
        if not cand_norm:
            # Normalize any existing shorthand on the race itself, without clobbering with placeholder
            existing_norm = normalize_going_label(old_g, surface=surf)
            if existing_norm and existing_norm != old_g:
                race["going"] = existing_norm
                cand_norm = existing_norm
            else:
                cand_norm = existing_norm

        if cand_norm:
            if surf == "全天候跑道":
                latest_awt = latest_awt or cand_norm
            else:
                latest_turf = latest_turf or cand_norm
            if cand_norm != old_g:
                race["going"] = cand_norm
                race["going_updated_at"] = now_str
                changed_races.append({"race_no": rno, "old_going": old_g, "new_going": cand_norm})

    meeting = racecard.setdefault("meeting", {})
    if latest_turf:
        meeting["turf_going"] = latest_turf
    if latest_awt:
        meeting["awt_going"] = latest_awt
    if latest_turf or latest_awt:
        meeting["going"] = latest_turf or latest_awt
        meeting["going_source"] = g_source
        meeting["going_updated_at"] = now_str

    return {
        "changed": len(changed_races) > 0,
        "changed_races": changed_races,
        "turf_going": latest_turf,
        "awt_going": latest_awt,
        "going": latest_turf or latest_awt,
        "source": g_source,
        "updated_at": now_str,
    }


def probe_today_race_day(
    target_date: str | None = None,
    now_hkt: datetime | None = None,
    sync_racecard: bool = True,
    pre_window_minutes: int = 35,
    post_grace_minutes: int = 5,
    session: Any = None,
    graphql_endpoint: str | None = None,
    graphql_transport: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    racecard_path: Path | None = None,
    snapshots_dir: Path | None = None,
    going_fetcher: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Auto-detect whether `target_date` (default: today HKT) is an HKJC race day
    (covering Sat, Sun, Wed nights, AND any public-holiday / special race day).

    Flow:
    1. Fetch official `RaceCard.aspx` via `fetch_upcoming_meeting()`. If `meeting.date == target_date`,
       sync `racecard.json` (with all per-race `post_time`) and evaluate pre-race capture window.
    2. Fallback to HKJC GraphQL / `hkjc_proxy_worker.js` schedule probe if `RaceCard.aspx` fails
       or hasn't flipped to today yet; if GraphQL confirms today's meeting, refetch that exact
       `(racedate, venue_code)` racecard or patch cached `racecard.json` `post_time`s.
    3. On non-race days, returns `is_race_day=False` cleanly so callers can immediately `exit 0`.
    """
    now_dt = now_hkt or datetime.now(HKT)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=HKT)
    else:
        now_dt = now_dt.astimezone(HKT)
    date_str = (str(target_date or "").strip()[:10]) or now_dt.strftime("%Y-%m-%d")
    rc_path = racecard_path or (DATA_DIR / "racecard.json")

    meeting_data: dict[str, Any] | None = None
    next_meeting_date = ""
    source = ""
    errors: list[str] = []

    # 1. Primary probe: official HKJC RaceCard.aspx
    try:
        rc = fetch_upcoming_meeting(session=session)
        if rc.get("ok") and rc.get("races"):
            rc_date = str((rc.get("meeting") or {}).get("date") or "").strip()[:10]
            if rc_date == date_str:
                meeting_data = rc
                source = "racecard"
            elif rc_date:
                next_meeting_date = rc_date
        elif rc.get("error"):
            errors.append(f"racecard: {rc['error']}")
    except Exception as exc:
        errors.append(f"racecard: {exc}")

    # 2. Fallback / secondary confirmation via HKJC GraphQL / hkjc_proxy_worker.js
    gql_res: dict[str, Any] | None = None
    if meeting_data is None:
        gql_res = probe_race_day_via_graphql(
            date_str,
            endpoint=graphql_endpoint,
            transport=graphql_transport,
        )
        if gql_res.get("ok") and gql_res.get("is_race_day"):
            source = "graphql_proxy"
            vc = str(gql_res.get("venue_code") or "").strip().upper()
            # Try fetching the full RaceCard for that exact date & venue
            if vc:
                try:
                    rc_exact = fetch_upcoming_meeting(session=session, racedate=date_str, venue_code=vc)
                    if rc_exact.get("ok") and rc_exact.get("races"):
                        meeting_data = rc_exact
                        source = "graphql_proxy+racecard"
                except Exception as exc:
                    errors.append(f"racecard_exact: {exc}")

            # If RaceCard couldn't be scraped, merge GraphQL post_times into cached racecard if same date
            if meeting_data is None:
                cached_rc = None
                if rc_path.exists():
                    try:
                        cached_rc = json.loads(rc_path.read_text(encoding="utf-8"))
                    except Exception:
                        cached_rc = None
                gql_pt_by_rno = {int(r["race_no"]): r.get("post_time", "") for r in gql_res.get("races", [])}
                if cached_rc and str((cached_rc.get("meeting") or {}).get("date") or "")[:10] == date_str:
                    for r in cached_rc.get("races") or []:
                        rno = int(r.get("race_no") or 0)
                        if gql_pt_by_rno.get(rno):
                            r["post_time"] = gql_pt_by_rno[rno]
                    meeting_data = cached_rc
                else:
                    meeting_data = {
                        "ok": True,
                        "meeting": {
                            "date": date_str,
                            "weekday": "",
                            "venue": gql_res.get("venue") or "",
                            "venue_code": vc,
                            "total_races": len(gql_res.get("races") or []),
                            "updated_at": now_dt.strftime("%Y-%m-%d %H:%M HKT"),
                        },
                        "races": gql_res.get("races") or [],
                    }
        elif gql_res.get("next_meeting_date") and not next_meeting_date:
            next_meeting_date = str(gql_res["next_meeting_date"])
        elif gql_res.get("error"):
            errors.append(f"graphql: {gql_res['error']}")

    if meeting_data is None:
        return {
            "ok": True,
            "is_race_day": False,
            "target_date": date_str,
            "race_date": "",
            "venue": "",
            "venue_code": "",
            "races_count": 0,
            "next_meeting_date": next_meeting_date,
            "racecard_synced": False,
            "source": "none",
            "window_active": False,
            "meeting_window_active": False,
            "in_window_races": [],
            "upcoming_races": [],
            "first_post_time": "",
            "last_post_time": "",
            "next_race_no": None,
            "next_post_time": "",
            "minutes_to_next_race": None,
            "races_schedule": [],
            "errors": errors,
        }

    # Sync latest official HKJC track going while preserving going on already-locked races
    races = meeting_data.get("races") or []
    m_info = meeting_data.get("meeting") or {}
    m_vc = str(m_info.get("venue_code") or "").strip().upper()
    locked_rnos, locked_going_map = _load_locked_going_from_snapshots(
        date_str,
        venue_code=m_vc,
        snapshots_dir=snapshots_dir,
    )
    # Also preserve any previously synced going on cached racecard.json for locked races
    if rc_path.exists():
        try:
            prev_rc = json.loads(rc_path.read_text(encoding="utf-8"))
            if str((prev_rc.get("meeting") or {}).get("date") or "")[:10] == date_str:
                for pr in prev_rc.get("races") or []:
                    prno = int(pr.get("race_no") or 0)
                    pg = str(pr.get("going") or "").strip()
                    if prno in locked_rnos and prno not in locked_going_map and pg:
                        locked_going_map[prno] = pg
        except Exception:
            pass

    unlocked_rnos = [int(r["race_no"]) for r in races if r.get("race_no") and int(r["race_no"]) not in locked_rnos]
    need_live_going_fetch = bool(
        going_fetcher is not None
        or any(_is_placeholder_going(r.get("going")) for r in races if int(r.get("race_no") or 0) in unlocked_rnos)
    )
    live_going_info: dict[str, Any] = {}
    if need_live_going_fetch and unlocked_rnos:
        surf_by_rno = {int(r["race_no"]): str(r.get("surface") or "草地") for r in races if r.get("race_no")}
        try:
            fetcher_fn = going_fetcher or fetch_live_track_going
            live_going_info = fetcher_fn(
                date_str,
                venue_code=m_vc,
                race_nos=unlocked_rnos,
                surface_by_race=surf_by_rno,
                session=session,
            ) or {}
        except Exception as exc:
            errors.append(f"going: {exc}")

    going_apply_res = apply_going_update_to_racecard(
        meeting_data,
        going_info=live_going_info,
        locked_race_nos=locked_rnos,
        locked_going_by_race=locked_going_map,
    )

    # Sync racecard.json when full runner data is present (or no existing file for this date)
    racecard_synced = False
    has_runners = any(bool(r.get("runners")) for r in races)
    if sync_racecard and races and (has_runners or not rc_path.exists()):
        _atomic_write_json_local(rc_path, meeting_data)
        racecard_synced = True

    m_info = meeting_data.get("meeting") or {}
    win_info = evaluate_pre_race_window(
        races,
        meeting_date=date_str,
        now_hkt=now_dt,
        pre_window_minutes=pre_window_minutes,
        post_grace_minutes=post_grace_minutes,
    )
    return {
        "ok": True,
        "is_race_day": True,
        "target_date": date_str,
        "race_date": date_str,
        "venue": str(m_info.get("venue") or ""),
        "venue_code": str(m_info.get("venue_code") or ""),
        "races_count": len(races),
        "next_meeting_date": "",
        "racecard_synced": racecard_synced,
        "source": source,
        "going": going_apply_res.get("going") or str(m_info.get("going") or ""),
        "turf_going": going_apply_res.get("turf_going") or str(m_info.get("turf_going") or ""),
        "awt_going": going_apply_res.get("awt_going") or str(m_info.get("awt_going") or ""),
        "going_changed_races": going_apply_res.get("changed_races") or [],
        **win_info,
        "errors": errors,
    }


def _write_probe_github_outputs(probe: dict[str, Any]) -> None:
    gh_out = os.environ.get("GITHUB_OUTPUT", "").strip()
    if not gh_out:
        return
    in_win_str = ",".join(str(x) for x in (probe.get("in_window_races") or []))
    upcoming_str = ",".join(str(x) for x in (probe.get("upcoming_races") or []))
    lines = [
        f"is_race_day={'true' if probe.get('is_race_day') else 'false'}",
        f"target_date={probe.get('target_date', '')}",
        f"race_date={probe.get('race_date', '')}",
        f"venue_code={probe.get('venue_code', '')}",
        f"races_count={int(probe.get('races_count') or 0)}",
        f"racecard_synced={'true' if probe.get('racecard_synced') else 'false'}",
        f"window_active={'true' if probe.get('window_active') else 'false'}",
        f"meeting_window_active={'true' if probe.get('meeting_window_active') else 'false'}",
        f"in_window_races={in_win_str}",
        f"upcoming_races={upcoming_str}",
        f"first_post_time={probe.get('first_post_time', '')}",
        f"last_post_time={probe.get('last_post_time', '')}",
        f"next_race_no={probe.get('next_race_no') or ''}",
        f"next_post_time={probe.get('next_post_time', '')}",
        f"going={probe.get('going', '')}",
        f"turf_going={probe.get('turf_going', '')}",
        f"awt_going={probe.get('awt_going', '')}",
    ]
    with open(gh_out, "a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def main() -> None:
    parser = argparse.ArgumentParser(description="HKJC Race Card Fetcher & Race-Day Auto-Prober")
    parser.add_argument("--probe-race-day", action="store_true", help="Check if target HKT date is an HKJC race day")
    parser.add_argument("--date", default="", help="Override target HKT date (YYYY-MM-DD)")
    parser.add_argument("--sync-racecard", action="store_true", help="Sync data/racecard.json when today is a race day")
    parser.add_argument("--no-sync-racecard", action="store_true", help="Do not write data/racecard.json during probe")
    parser.add_argument("--pre-window-min", type=int, default=35, help="Pre-race capture window start (minutes before post_time)")
    parser.add_argument("--post-grace-min", type=int, default=5, help="Late-gate grace window after post_time (minutes)")
    parser.add_argument("--json", action="store_true", help="Output probe result as JSON")
    parser.add_argument("--refresh", action="store_true", help="Full refresh of racecard + recent results + weather")
    parser.add_argument("--max-meetings", type=int, default=16, help="Recent meetings to fetch on --refresh")
    args = parser.parse_args()

    if args.probe_race_day:
        do_sync = not args.no_sync_racecard
        if args.sync_racecard:
            do_sync = True
        probe = probe_today_race_day(
            target_date=args.date.strip() or None,
            sync_racecard=do_sync,
            pre_window_minutes=args.pre_window_min,
            post_grace_minutes=args.post_grace_min,
        )
        _write_probe_github_outputs(probe)
        if args.json:
            print(json.dumps(probe, ensure_ascii=False, indent=2))
        elif not probe["is_race_day"]:
            nxt = f"（下一賽日：{probe['next_meeting_date']}）" if probe.get("next_meeting_date") else ""
            print(f"今日 {probe['target_date']} HKT 非香港賽馬日{nxt}，直接結束（exit 0）。")
        else:
            in_win = ",".join(f"R{x}" for x in probe["in_window_races"]) or "無"
            print(
                f"探測到香港賽馬日：{probe['race_date']} {probe['venue']} ({probe['venue_code']})，"
                f"共 {probe['races_count']} 場（首場 {probe['first_post_time'] or '-'} / 尾場 {probe['last_post_time'] or '-'} HKT，"
                f"來源 {probe['source']}，racecard_synced={probe['racecard_synced']}）\n"
                f"開跑前視窗（T-{probe['pre_window_minutes']}m 至 T+{probe['post_grace_minutes']}m）："
                f"window_active={probe['window_active']}，視窗內場次={in_win}，"
                f"下一場=R{probe['next_race_no'] or '-'} ({probe['next_post_time'] or '-'})"
            )
        return

    if args.refresh:
        summary = refresh_racing_data(max_meetings=args.max_meetings)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return

    parser.print_help()


if __name__ == "__main__":
    main()
