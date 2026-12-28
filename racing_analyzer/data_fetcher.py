"""Official HKJC (racing.hkjc.com) Race Card & Recent Results Fetcher."""

from __future__ import annotations

import hashlib
import json
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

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
    "好至黏地",
    "黏至軟地",
    "好地",
    "快地",
    "黏地",
    "軟地",
    "大爛地",
    "濕慢地",
    "濕快地",
    "正常場地",
    "慢地",
    "封地",
    "濕地",
)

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


def _parse_going(text: str) -> str:
    for g in GOING_KEYWORDS:
        if g in text:
            return g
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


def fetch_upcoming_meeting(session: Any = None) -> dict[str, Any]:
    """Fetch ALL races of the next upcoming HKJC race meeting."""
    _require_scraping_deps()
    sess = session or requests.Session()
    resp = sess.get(RACECARD_URL, headers=HEADERS, timeout=18)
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


def _parse_results_page(html_text: str, date_str: str, race_no: int) -> list[dict[str, Any]]:
    """Parse one race's official results from LocalResults.aspx."""
    soup = _make_soup(html_text)
    full_txt = _clean(soup.get_text(" ", strip=True))
    if "沒有相關資料" in full_txt:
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
