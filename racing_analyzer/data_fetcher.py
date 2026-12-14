"""Official HKJC (racing.hkjc.com) Race Card & Recent Results Fetcher."""

from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests
from bs4 import BeautifulSoup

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
            return int(parts[0]) * 60.0 + int(parts[1]) + int(parts[2]) / 100.0
        if len(parts) == 2:
            return int(parts[0]) + int(parts[1]) / 100.0
    except Exception:
        return None
    return None


def _parse_jockey(raw: str) -> tuple[str, int]:
    """Split '袁幸堯 (-7)' -> ('袁幸堯', 7)."""
    s = _clean(raw)
    m = re.match(r"^(.+?)\s*\(\s*-?(\d+)\s*\)$", s)
    if m:
        return m.group(1).strip(), int(m.group(2))
    return s, 0


def _parse_race_header(soup: BeautifulSoup, race_no: int) -> dict[str, Any]:
    """Extract race metadata from RaceCard.aspx header block."""
    block_text = ""
    for el in soup.select(".f_fs13, .margin_top10"):
        txt = _clean(el.get_text(" ", strip=True))
        if f"第 {race_no} 場" in txt or f"第{race_no}場" in txt:
            if len(txt) < len(block_text) or not block_text:
                block_text = txt

    if not block_text:
        block_text = _clean(soup.get_text(" ", strip=True))[:1200]

    # Race name
    name_m = re.search(r"第\s*\d+\s*場\s*-\s*([^\s,，]+)", block_text)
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

    # Surface & Track course
    if "全天候" in block_text or "泥地" in block_text:
        surface = "全天候跑道"
        track = "AWT"
    else:
        surface = "草地"
        trk_m = re.search(r'["「]?([A-C](?:\+\d)?)["」]?\s*賽道', block_text)
        track = trk_m.group(1) if trk_m else "草地"

    # Distance
    dist_m = re.search(r"(\d{3,4})\s*米", block_text)
    distance = int(dist_m.group(1)) if dist_m else 1200

    # Class & Rating Band
    cls_m = re.search(r"(第[一二三四五]班|新馬賽|分級賽|一級賽|二級賽|三級賽|四歲馬|盃)", block_text)
    race_class = cls_m.group(1) if cls_m else ""
    rat_m = re.search(r"評分[:：]\s*([0-9+\-]+)", block_text)
    rating_band = rat_m.group(1) if rat_m else ""

    # Prize
    prize_m = re.search(r"獎金[:：]\s*(\$[\d,]+)", block_text)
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
        "distance": distance,
        "race_class": race_class,
        "rating_band": rating_band,
        "prize": prize,
    }


def _parse_racecard_runners(soup: BeautifulSoup) -> list[dict[str, Any]]:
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
        cells = [_clean(td.get_text(" ", strip=True)) for td in tr.find_all(["td", "th"])]
        if len(cells) < 8:
            continue
        horse_no = _to_int(_get(cells, ("馬匹編號", "馬號")))
        horse_name = _get(cells, ("馬名",))
        if not horse_no or not horse_name:
            continue

        # Skip scratched runners if marked
        draw_raw = _get(cells, ("檔位",))
        draw = _to_int(draw_raw)
        if not draw or "退出" in horse_name or "退出" in draw_raw:
            continue

        jockey_raw = _get(cells, ("騎師",))
        jockey, claim = _parse_jockey(jockey_raw)
        trainer = _get(cells, ("練馬師",))
        last6_raw = _get(cells, ("6次近績",))
        last6 = [x.strip() for x in last6_raw.split("/") if x.strip()] if last6_raw and last6_raw != "-" else []
        best_time_raw = _get(cells, ("最佳時間",))

        runners.append(
            {
                "horse_no": horse_no,
                "horse_name": horse_name,
                "brand_no": _get(cells, ("烙號",)),
                "draw": draw,
                "weight": _to_int(_get(cells, ("負磅",))) or 125,
                "jockey": jockey,
                "jockey_raw": jockey_raw,
                "claim": claim,
                "trainer": trainer,
                "rating": _to_int(_get(cells, ("評分",))),
                "rating_change": _to_int(_get(cells, ("評分+/-",))) or 0,
                "body_weight": _to_int(_get(cells, ("排位體重",))),
                "body_weight_change": _to_int(_get(cells, ("排位體重+/-",))) or 0,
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


def fetch_upcoming_meeting(session: requests.Session | None = None) -> dict[str, Any]:
    """Fetch ALL races of the next upcoming HKJC race meeting."""
    sess = session or requests.Session()
    resp = sess.get(RACECARD_URL, headers=HEADERS, timeout=18)
    resp.encoding = "utf-8"
    if resp.status_code != 200:
        return {"ok": False, "error": f"無法連線馬會排位表 (HTTP {resp.status_code})", "races": []}

    soup1 = BeautifulSoup(resp.text, "lxml")
    # Discover all race URLs (RaceNo=1..N)
    race_urls: dict[int, str] = {1: RACECARD_URL}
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

    races: list[dict[str, Any]] = []
    # Parse Race 1 immediately
    r1_meta = _parse_race_header(soup1, 1)
    r1_runners = _parse_racecard_runners(soup1)
    if r1_runners:
        races.append({**r1_meta, "runners": r1_runners})

    # Fetch Race 2..N in parallel (polite 4 workers)
    other_rnos = sorted(k for k in race_urls.keys() if k > 1)

    def _fetch_one(rno: int) -> dict[str, Any] | None:
        try:
            r = sess.get(race_urls[rno], headers=HEADERS, timeout=15)
            r.encoding = "utf-8"
            if r.status_code != 200:
                return None
            sp = BeautifulSoup(r.text, "lxml")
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
    meeting_info = {
        "date": races[0]["date"] if races else racedate_param.replace("/", "-"),
        "weekday": races[0]["weekday"] if races else "",
        "venue": races[0]["venue"] if races else ("跑馬地" if racecourse_param == "HV" else "沙田"),
        "venue_code": races[0]["venue_code"] if races else racecourse_param,
        "total_races": len(races),
        "updated_at": datetime.now(HKT).strftime("%Y-%m-%d %H:%M HKT"),
    }
    return {"ok": True, "meeting": meeting_info, "races": races}


def _parse_running_position(pos_str: str, field_size: int) -> str:
    """Classify horse running style from HKJC '沿途走位' (e.g. '1 1 1' -> '領放')."""
    nums = [int(x) for x in re.findall(r"\d+", _clean(pos_str))]
    if not nums:
        return "未知"
    early = nums[0]
    ratio = early / max(4, field_size)
    if early <= 2:
        return "領放"
    if early <= 4 or ratio <= 0.35:
        return "跟前"
    if ratio <= 0.68:
        return "居中"
    return "後上"


def _parse_results_page(html_text: str, date_str: str, race_no: int) -> list[dict[str, Any]]:
    """Parse one race's official results from LocalResults.aspx."""
    soup = BeautifulSoup(html_text, "lxml")
    full_txt = _clean(soup.get_text(" ", strip=True))
    if "沒有相關資料" in full_txt:
        return []

    venue_code = "HV" if "跑馬地" in full_txt[:1500] else ("ST" if "沙田" in full_txt[:1500] else "HK")
    dist_m = re.search(r"(\d{3,4})\s*米", full_txt[:2000])
    distance = int(dist_m.group(1)) if dist_m else 1200
    surface = "全天候跑道" if ("全天候" in full_txt[:2000] or "泥地" in full_txt[:2000]) else "草地"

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
        draw = _to_int(_get(cells, "檔位"))
        run_pos = _get(cells, "走位")
        win_odds = _to_float(_get(cells, "獨贏"))
        style = _parse_running_position(run_pos, field_size)

        out.append(
            {
                "date": date_str,
                "venue_code": venue_code,
                "surface": surface,
                "distance": distance,
                "race_no": race_no,
                "field_size": field_size,
                "place": pla,
                "horse_name": horse_name,
                "brand_no": brand_no,
                "jockey": jockey,
                "trainer": trainer,
                "draw": draw,
                "running_pos": run_pos,
                "style": style,
                "win_odds": win_odds,
            }
        )
    return out


def fetch_recent_results(
    max_meetings: int = 10,
    session: requests.Session | None = None,
) -> list[dict[str, Any]]:
    """Fetch official results from the most recent `max_meetings` HKJC race days."""
    sess = session or requests.Session()
    try:
        r0 = sess.get(RESULTS_URL, headers=HEADERS, timeout=15)
        r0.encoding = "utf-8"
        if r0.status_code != 200:
            return []
    except Exception:
        return []

    soup0 = BeautifulSoup(r0.text, "lxml")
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
            sp = BeautifulSoup(html_txt, "lxml")
            rnos = set()
            for a in sp.find_all("a", href=True):
                rm = re.search(r"RaceNo=(\d+)", a["href"], re.IGNORECASE)
                if rm:
                    rnos.add(int(rm.group(1)))
            max_r = max(rnos) if rnos else 9
            for rno in range(2, min(max_r, 11) + 1):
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


def refresh_racing_data(max_meetings: int = 10) -> dict[str, Any]:
    """Fetch upcoming HKJC meeting race cards + recent official results and cache to data/."""
    sess = requests.Session()
    meeting_data = fetch_upcoming_meeting(session=sess)
    results_data = fetch_recent_results(max_meetings=max_meetings, session=sess)

    if meeting_data.get("ok") and meeting_data.get("races"):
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
