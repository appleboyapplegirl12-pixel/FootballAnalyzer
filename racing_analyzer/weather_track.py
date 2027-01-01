"""Hong Kong Racecourse Weather (HKO + Open-Meteo) & HKJC Track Condition Module."""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

try:
    import requests
except ImportError:  # pragma: no cover - allows offline cache loading without requests
    requests = None  # type: ignore[assignment]

try:
    from bs4 import BeautifulSoup
except ImportError:  # pragma: no cover
    BeautifulSoup = None  # type: ignore[assignment]

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)

HKT = timezone(timedelta(hours=8))

HKO_API_URL = "https://data.weather.gov.hk/weatherAPI/opendata/weather.php"
OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
HKJC_TRACK_URLS = (
    "https://racing.hkjc.com/racing/information/Chinese/Trackwork/TrackConditions.aspx",
    "https://racing.hkjc.com/racing/information/Chinese/Racing/Weather.aspx",
)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-HK,zh;q=0.9,en;q=0.8",
}

# Exact HKJC racecourse coordinates & nearest HKO weather stations
VENUE_GEO: dict[str, dict[str, Any]] = {
    "ST": {
        "venue": "沙田",
        "lat": 22.3999,
        "lon": 114.2059,
        "hko_temp_stations": ("沙田", "大埔", "將軍澳", "香港天文台"),
        "hko_rain_districts": ("沙田", "大埔", "黃大仙"),
        # Sha Tin home straight / 1000m straight runs roughly NE -> SW (horses run towards ~225 deg)
        # Wind FROM NE (20..70 deg) = tailwind (順風); Wind FROM SW (200..250 deg) = headwind (逆風)
        "straight_run_heading": 225,
    },
    "HV": {
        "venue": "跑馬地",
        "lat": 22.2735,
        "lon": 114.1822,
        "hko_temp_stations": ("跑馬地", "香港公園", "黃竹坑", "香港天文台"),
        "hko_rain_districts": ("灣仔", "中西區", "東區"),
        # Happy Valley home straight runs roughly WSW -> ENE (~70 deg), sheltered by surrounding buildings
        "straight_run_heading": 70,
    },
}

# Official HKJC Sha Tin & Happy Valley Track Dimensions (Width, Home Straight, Rail Shift, Bias Profile)
COURSE_SPECS: dict[tuple[str, str], dict[str, Any]] = {
    # Sha Tin Turf
    ("ST", "A"): {
        "label": "沙田草地 A 賽道",
        "width_m": 30.5,
        "straight_m": 430,
        "rail_shift_m": 0.0,
        "narrowness": "最闊標準",
        "bias_summary": "標準最闊賽道，各跑法相對公平，後上馬直路有充裕發力空間；1000m 直路仍利外檔",
    },
    ("ST", "A+2"): {
        "label": "沙田草地 A+2 賽道",
        "width_m": 28.5,
        "straight_m": 430,
        "rail_shift_m": 2.0,
        "narrowness": "偏闊",
        "bias_summary": "內欄輕微移出 2 米，形勢接近標準 A 跑道，前置與後上平衡",
    },
    ("ST", "A+3"): {
        "label": "沙田草地 A+3 賽道",
        "width_m": 27.5,
        "straight_m": 430,
        "rail_shift_m": 3.0,
        "narrowness": "中等偏闊",
        "bias_summary": "內欄移出 3 米，內檔與跟前馬略佔先機，大外檔轉彎稍蝕",
    },
    ("ST", "B"): {
        "label": "沙田草地 B 賽道",
        "width_m": 26.0,
        "straight_m": 430,
        "rail_shift_m": 4.5,
        "narrowness": "中等",
        "bias_summary": "跑道收窄至 26 米，轉彎場次內檔與前置馬着數提升",
    },
    ("ST", "B+2"): {
        "label": "沙田草地 B+2 賽道",
        "width_m": 24.0,
        "straight_m": 430,
        "rail_shift_m": 6.5,
        "narrowness": "偏窄",
        "bias_summary": "跑道收窄，貼欄前置馬佔優，外疊望空蝕位較明顯",
    },
    ("ST", "C"): {
        "label": "沙田草地 C 賽道",
        "width_m": 21.3,
        "straight_m": 430,
        "rail_shift_m": 9.2,
        "narrowness": "窄跑道",
        "bias_summary": "C 賽道較窄，極利內檔貼欄及前置跑法，後上馬外疊衝刺難度提高",
    },
    ("ST", "C+3"): {
        "label": "沙田草地 C+3 賽道",
        "width_m": 18.3,
        "straight_m": 430,
        "rail_shift_m": 12.2,
        "narrowness": "最窄移欄",
        "bias_summary": "沙田最窄賽道（闊 18.3m），內檔與前領／跟前馬優勢最大（1000m 直路例外仍利外檔）",
    },
    # Sha Tin All-Weather Track (AWT)
    ("ST", "AWT"): {
        "label": "沙田全天候跑道（泥地）",
        "width_m": 22.8,
        "straight_m": 365,
        "rail_shift_m": 0.0,
        "narrowness": "泥地標準",
        "bias_summary": "泥地直路較短（365m），乾快場地利前置與內中檔；若落雨變「濕慢地」則極利前領馬",
    },
    # Happy Valley Turf
    ("HV", "A"): {
        "label": "跑馬地草地 A 賽道",
        "width_m": 30.5,
        "straight_m": 312,
        "rail_shift_m": 0.0,
        "narrowness": "谷草最闊",
        "bias_summary": "谷草最闊跑道，但最後直路僅 312m 偏短，內檔與前置馬仍具明顯優勢",
    },
    ("HV", "A+2"): {
        "label": "跑馬地草地 A+2 賽道",
        "width_m": 28.5,
        "straight_m": 310,
        "rail_shift_m": 2.0,
        "narrowness": "谷草偏闊",
        "bias_summary": "直路最短（310m），前置馬易掌控形勢，外檔轉彎蝕位明顯",
    },
    ("HV", "B"): {
        "label": "跑馬地草地 B 賽道",
        "width_m": 26.5,
        "straight_m": 338,
        "rail_shift_m": 4.0,
        "narrowness": "谷草中等",
        "bias_summary": "向後移欄令直路延長至 338m，內檔仍然有利，居中後上馬稍增追趕空間",
    },
    ("HV", "B+2"): {
        "label": "跑馬地草地 B+2 賽道",
        "width_m": 24.5,
        "straight_m": 338,
        "rail_shift_m": 6.0,
        "narrowness": "谷草偏窄",
        "bias_summary": "窄彎收緊，1–4 檔着數高，外檔馬早段切入成本大",
    },
    ("HV", "B+3"): {
        "label": "跑馬地草地 B+3 賽道",
        "width_m": 23.5,
        "straight_m": 338,
        "rail_shift_m": 7.0,
        "narrowness": "谷草窄欄",
        "bias_summary": "賽道偏窄，內檔貼欄及跟前跑法優勢突出",
    },
    ("HV", "C"): {
        "label": "跑馬地草地 C 賽道",
        "width_m": 22.5,
        "straight_m": 334,
        "rail_shift_m": 8.0,
        "narrowness": "谷草窄跑道",
        "bias_summary": "窄場 C 賽道，高度有利內檔（1–4 檔）及前領／跟前馬，外疊轉彎蝕位嚴重",
    },
    ("HV", "C+3"): {
        "label": "跑馬地草地 C+3 賽道",
        "width_m": 19.5,
        "straight_m": 335,
        "rail_shift_m": 11.0,
        "narrowness": "谷草最窄",
        "bias_summary": "谷草最窄跑道（闊 19.5m），內檔貼欄與前置馬優勢極強，大外檔極難克服",
    },
}

AFFECTED_TURF_GOINGS = ("好至黏地", "黏地", "黏至軟地", "軟地", "大爛地")
AFFECTED_AWT_GOINGS = ("濕慢地", "濕快地", "慢地", "封地", "濕地")
FIRM_GOINGS = ("快地", "好至快地")

PSR_RAIN_PROB_MAP = {
    "高": 75,
    "中高": 60,
    "中": 45,
    "中低": 30,
    "低": 15,
}

# Bilingual HKO warning classification rules (wet-track storm risk vs strong-wind advisory vs non-wet ignored)
WET_TRACK_WARNING_CODES = frozenset({
    "WRAIN", "WRAINA", "WRAINR", "WRAINB",
    "WTS", "WTCSGNL", "WL",
    "TC1", "TC3", "TC8NE", "TC8NW", "TC8SE", "TC8SW", "TC9", "TC10",
})
STRONG_WIND_WARNING_CODES = frozenset({"WMSGNL"})
NON_WET_WARNING_CODES = frozenset({"WCOLD", "WHOT", "WFROST", "WFIRE", "WFIREY", "WFIRER"})

WET_TRACK_WARNING_KEYWORDS = (
    # Chinese
    "暴雨", "黃雨", "紅雨", "黑雨", "雷暴", "熱帶氣旋", "颱風",
    "烈風", "暴風", "八號", "九號", "十號", "風球", "山泥傾瀉",
    # English
    "rainstorm", "thunderstorm", "tropical cyclone", "typhoon",
    "storm signal", "gale", "landslip",
)
STRONG_WIND_WARNING_KEYWORDS = (
    # Chinese
    "強烈季候風", "季候風",
    # English
    "strong monsoon", "monsoon",
)
NON_WET_WARNING_KEYWORDS = (
    # Chinese
    "寒冷", "乾燥", "酷熱", "霜凍", "火災危險",
    # English
    "cold weather", "dry", "very hot", "frost", "fire danger",
)

STRONG_WIND_ADVISORY_TEXT = "吹強風／留意直路風向"


def classify_single_hko_warning(name: str, code: str = "") -> str:
    """
    Classify a single HKO weather warning (Chinese or English) into:
      - 'wet_track'   : rainstorm / thunderstorm / tropical cyclone / typhoon / gale / storm signal
      - 'strong_wind' : strong monsoon signal (advisory only; does NOT imply wet track)
      - 'non_wet'     : cold / dry / very hot / frost / fire danger / other non-wet advisories
    """
    c = str(code or "").strip().upper()
    n = str(name or "").strip()
    n_low = n.lower()

    # 1. Explicit wet-track / storm codes & keywords take highest priority
    if c in WET_TRACK_WARNING_CODES or any(kw in n_low for kw in WET_TRACK_WARNING_KEYWORDS):
        return "wet_track"

    # 2. Strong Monsoon -> wind advisory only (never wetTrackRisk)
    if c in STRONG_WIND_WARNING_CODES or any(kw in n_low for kw in STRONG_WIND_WARNING_KEYWORDS):
        return "strong_wind"

    # 3. Cold / dry / very hot / frost / fire danger -> non-wet (ignored for downgrade)
    if c in NON_WET_WARNING_CODES or any(kw in n_low for kw in NON_WET_WARNING_KEYWORDS):
        return "non_wet"

    return "non_wet"


def classify_hko_warnings(raw_or_list: Any) -> dict[str, Any]:
    """
    Unified bilingual classifier for HKO weather warnings.
    Accepts:
      - HKO warnsum dict: {'WMSGNL': {'code': 'WMSGNL', 'name': '...', 'actionCode': 'ISSUE'}, ...}
      - list of warning dicts: [{'code': ..., 'name': ...}, ...]
      - list of warning strings: ['強烈季候風信號', 'Cold Weather Warning']
    Returns structured separation with `wet_track_risk`, `strong_wind_advisory`,
    `has_rain_or_storm_warning` (alias of `wet_track_risk`), and categorized warning lists.
    """
    items: list[tuple[str, str]] = []
    if isinstance(raw_or_list, dict):
        # Support either raw HKO warnsum dict or pre-wrapped {'active_warnings': [...]}
        if "active_warnings" in raw_or_list and isinstance(raw_or_list["active_warnings"], list):
            for entry in raw_or_list["active_warnings"]:
                if isinstance(entry, dict):
                    nm = str(entry.get("name") or "").strip()
                    cd = str(entry.get("code") or "").strip().upper()
                    act = str(entry.get("actionCode") or "").strip().upper()
                    if nm and act != "CANCEL":
                        items.append((cd, nm))
                elif isinstance(entry, str) and entry.strip():
                    items.append(("", entry.strip()))
        else:
            for key, val in raw_or_list.items():
                if not isinstance(val, dict):
                    continue
                nm = str(val.get("name") or "").strip()
                cd = str(val.get("code") or key).strip().upper()
                act = str(val.get("actionCode") or "").strip().upper()
                if nm and act != "CANCEL":
                    items.append((cd, nm))
    elif isinstance(raw_or_list, (list, tuple)):
        for entry in raw_or_list:
            if isinstance(entry, dict):
                nm = str(entry.get("name") or "").strip()
                cd = str(entry.get("code") or "").strip().upper()
                act = str(entry.get("actionCode") or "").strip().upper()
                if nm and act != "CANCEL":
                    items.append((cd, nm))
            elif isinstance(entry, str) and entry.strip():
                items.append(("", entry.strip()))
    elif isinstance(raw_or_list, str) and raw_or_list.strip():
        items.append(("", raw_or_list.strip()))

    active: list[dict[str, str]] = []
    wet_warnings: list[dict[str, str]] = []
    wind_warnings: list[dict[str, str]] = []
    non_wet_warnings: list[dict[str, str]] = []

    for cd, nm in items:
        cat = classify_single_hko_warning(nm, cd)
        rec = {"code": cd, "name": nm, "category": cat}
        active.append(rec)
        if cat == "wet_track":
            wet_warnings.append(rec)
        elif cat == "strong_wind":
            wind_warnings.append(rec)
        else:
            non_wet_warnings.append(rec)

    wet_track_risk = len(wet_warnings) > 0
    strong_wind_advisory = len(wind_warnings) > 0

    return {
        "active_warnings": active,
        "wet_warnings": wet_warnings,
        "wind_warnings": wind_warnings,
        "non_wet_warnings": non_wet_warnings,
        "wet_track_risk": wet_track_risk,
        "strong_wind_advisory": strong_wind_advisory,
        "strong_wind_note": STRONG_WIND_ADVISORY_TEXT if strong_wind_advisory else "",
        # Backward-compatible field strictly scoped to genuine wet/storm warnings
        "has_rain_or_storm_warning": wet_track_risk,
    }


def get_course_spec(venue_code: str, surface: str, track: str) -> dict[str, Any]:
    """Return official HKJC track geometry and bias profile for (venue_code, surface, track)."""
    vc = (venue_code or "ST").upper()
    surf = surface or "草地"
    trk = (track or "").upper().strip()
    if surf == "全天候跑道" or trk == "AWT":
        return dict(COURSE_SPECS[("ST", "AWT")])

    # Normalize track code like 'C+3', 'A+2', 'B', 'C'
    m = re.search(r"([A-C](?:\+\d)?)", trk)
    code = m.group(1) if m else "A"
    spec = COURSE_SPECS.get((vc, code)) or COURSE_SPECS.get((vc, code[0]))
    if spec:
        return dict(spec)
    return {
        "label": f"{'跑馬地' if vc == 'HV' else '沙田'}{surf} {track or ''}".strip(),
        "width_m": 25.0,
        "straight_m": 334 if vc == "HV" else 430,
        "rail_shift_m": 0.0,
        "narrowness": "標準",
        "bias_summary": "標準賽道配置，請結合步速與檔位偏差綜合判斷",
    }


def penetrometer_to_going(reading: float | None) -> str:
    """Map HKJC official turf penetrometer reading to Chinese Going label."""
    if reading is None:
        return ""
    if reading < 2.50:
        return "快地"
    if reading <= 2.75:
        return "好至快地"
    if reading <= 3.00:
        return "好地"
    if reading <= 3.25:
        return "好至黏地"
    if reading <= 3.50:
        return "黏地"
    return "黏至軟地"


def is_placeholder_going(going: Any) -> bool:
    """Return True if a going string is empty or a '待掛牌' / unknown placeholder."""
    s = str(going or "").strip()
    if not s or s in ("-", "---", "N/A", "未知"):
        return True
    return "待掛牌" in s or "未掛牌" in s


def normalize_going_label(raw: Any, surface: str = "草地") -> str:
    """
    Normalize official HKJC going labels (full Chinese, shorthand like '好至快'/'好至黏',
    or English like 'Good to Firm'/'Yielding'/'Soft') to standard HKJC Chinese labels.
    Returns '' for placeholders ('待掛牌') or unrecognized empty values.
    """
    if is_placeholder_going(raw):
        return ""
    s = re.sub(r"\s+", " ", str(raw or "")).strip()
    is_awt = surface == "全天候跑道"

    # Canonical Chinese labels & shorthand forms (longest match first)
    zh_pairs: tuple[tuple[str, str], ...] = (
        ("好至快地", "好至快地"),
        ("好至快", "好至快地"),
        ("好至黏地", "好至黏地"),
        ("好至黏", "好至黏地"),
        ("黏至軟地", "黏至軟地"),
        ("黏至軟", "黏至軟地"),
        ("大爛地", "大爛地"),
        ("濕慢地", "濕慢地"),
        ("濕慢", "濕慢地"),
        ("濕快地", "濕快地"),
        ("濕快", "濕快地"),
        ("正常場地", "正常場地"),
        ("好地", "好地"),
        ("快地", "快地"),
        ("黏地", "黏地"),
        ("軟地", "軟地"),
        ("慢地", "慢地"),
        ("封地", "封地"),
        ("濕地", "濕地"),
    )
    for token, canonical in zh_pairs:
        if token in s:
            return canonical

    # English HKJC labels
    low = s.lower()
    en_pairs: tuple[tuple[str, str], ...] = (
        ("good to firm", "好至快地"),
        ("good to yielding", "好至黏地"),
        ("yielding to soft", "黏至軟地"),
        ("wet slow", "濕慢地"),
        ("wet fast", "濕快地"),
        ("sealed", "封地"),
        ("heavy", "大爛地"),
        ("yielding", "黏地"),
        ("soft", "軟地"),
        ("firm", "快地"),
        ("fast", "快地" if is_awt else "快地"),
        ("slow", "慢地"),
        ("good", "正常場地" if is_awt else "好地"),
    )
    for token, canonical in en_pairs:
        if token in low:
            return canonical
    return ""


def is_affected_going_label(going: str | None) -> bool:
    """Return True if an HKJC Going string indicates rain-affected / yielding / soft / wet ground."""
    g = (going or "").strip()
    if not g:
        return False
    return any(k in g for k in (*AFFECTED_TURF_GOINGS, *AFFECTED_AWT_GOINGS))


def classify_going_condition(
    going: str | None,
    surface: str = "草地",
    penetrometer: float | None = None,
    clegg_hammer: float | None = None,
    rain_prob_pct: float | None = None,
    rain_mm_window: float | None = None,
    rain_mm_24h: float | None = None,
    has_rain_warning: bool = False,
) -> dict[str, Any]:
    """
    Determine unified track-going state, wetness level (0=dry, 1=damp/rain-risk, 2=wet/affected),
    and human-readable badge tone.
    """
    g = (going or "").strip()
    is_awt = surface == "全天候跑道"
    source = "馬會掛牌"

    if not g and not is_awt and penetrometer is not None:
        g = penetrometer_to_going(penetrometer)
        source = "度地儀推算"
    elif not g and is_awt and clegg_hammer is not None:
        if clegg_hammer < 68.0:
            g = "濕慢地"
        elif clegg_hammer > 86.0:
            g = "快地"
        else:
            g = "正常場地"
        source = "硬度計推算"

    if not g:
        g = "正常場地（待掛牌）" if is_awt else "好地（待掛牌）"
        source = "預設／待馬會掛牌"

    wetness_level = 0
    category = "good"

    if is_awt:
        if any(k in g for k in ("濕慢地", "慢地", "封地", "濕地")):
            wetness_level = 2
            category = "wet_awt"
        elif "濕快地" in g:
            wetness_level = 1
            category = "wet_awt"
        elif "快地" in g:
            category = "firm"
    else:
        if any(k in g for k in ("黏地", "黏至軟地", "軟地", "大爛地")):
            wetness_level = 2
            category = "yielding_soft"
        elif "好至黏地" in g:
            wetness_level = 1
            category = "yielding_soft"
        elif any(k in g for k in FIRM_GOINGS):
            category = "firm"

    # Upgrade wetness level when live/forecast weather indicates substantial rain risk
    r_prob = float(rain_prob_pct or 0.0)
    r_win = float(rain_mm_window or 0.0)
    r_24h = float(rain_mm_24h or 0.0)

    weather_rain_alert = ""
    if has_rain_warning or r_win >= 8.0 or r_24h >= 20.0:
        wetness_level = max(wetness_level, 2)
        weather_rain_alert = "降雨量偏高／暴雨警示，場地極可能轉軟或偏濕"
    elif r_prob >= 55.0 or r_win >= 2.0 or r_24h >= 8.0:
        wetness_level = max(wetness_level, 1)
        weather_rain_alert = f"賽時有雨風險（降雨率 {r_prob:.0f}%），留意臨場掛牌變化"

    tone = "rose" if wetness_level >= 2 else ("amber" if wetness_level == 1 else ("sky" if category == "firm" else "emerald"))
    return {
        "going_label": g,
        "going_source": source,
        "category": category,
        "wetness_level": wetness_level,
        "is_affected_going": wetness_level >= 2 or is_affected_going_label(g),
        "is_wet_awt": is_awt and wetness_level >= 1,
        "tone": tone,
        "weather_rain_alert": weather_rain_alert,
    }


def degrees_to_compass_zh(deg: float | None) -> str:
    """Convert meteorological wind direction (degrees FROM) to Traditional Chinese 8-point compass."""
    if deg is None:
        return ""
    dirs = ("北風", "東北風", "東風", "東南風", "南風", "西南風", "西風", "西北風")
    idx = int(((float(deg) % 360.0) + 22.5) // 45.0) % 8
    return dirs[idx]


def evaluate_straight_wind_effect(
    venue_code: str,
    wind_speed_kmh: float | None,
    wind_dir_deg: float | None,
) -> dict[str, Any]:
    """
    Evaluate whether wind along the home straight acts as headwind (逆風), tailwind (順風),
    or crosswind (側風). Note: meteorological wind_dir_deg is the direction wind blows FROM.
    """
    if wind_speed_kmh is None or wind_dir_deg is None:
        return {"effect": "不明", "impact_level": 0, "note": ""}

    speed = float(wind_speed_kmh)
    compass = degrees_to_compass_zh(wind_dir_deg)
    if speed < 12.0:
        return {"effect": "微風", "impact_level": 0, "note": f"{compass} {speed:.0f}km/h（微風，影響輕微）"}

    geo = VENUE_GEO.get((venue_code or "ST").upper(), VENUE_GEO["ST"])
    run_heading = float(geo["straight_run_heading"])
    # Horses run towards `run_heading`. Wind blowing FROM `run_heading` hits horses in the face = headwind!
    diff = abs(((float(wind_dir_deg) - run_heading + 180.0) % 360.0) - 180.0)

    if diff <= 48.0:
        effect = "直路逆風"
        impact_level = 2 if speed >= 24.0 else 1
        note = f"{compass} {speed:.0f}km/h（{effect}，早段放頭耗力較大，略利跟前遮擋／後上）"
    elif diff >= 132.0:
        effect = "直路順風"
        impact_level = 2 if speed >= 24.0 else 1
        note = f"{compass} {speed:.0f}km/h（{effect}，有利前領馬順勢帶放與造快時間）"
    else:
        effect = "直路側風"
        impact_level = 1 if speed >= 24.0 else 0
        note = f"{compass} {speed:.0f}km/h（{effect}，內欄遮擋位相對省力）"

    return {"effect": effect, "impact_level": impact_level, "note": note}


def _safe_float(v: Any) -> float | None:
    if v is None or v == "":
        return None
    try:
        return float(v)
    except Exception:
        return None


def parse_hko_rhrread(raw: dict[str, Any], venue_code: str = "ST") -> dict[str, Any]:
    """Parse HKO Current Weather Report (rhrread) matched to Sha Tin or Happy Valley station."""
    if not isinstance(raw, dict):
        return {}
    geo = VENUE_GEO.get((venue_code or "ST").upper(), VENUE_GEO["ST"])

    # Temperature matched to closest HKO station
    temp_data = ((raw.get("temperature") or {}).get("data")) or []
    temp_map = {str(x.get("place", "")): _safe_float(x.get("value")) for x in temp_data if isinstance(x, dict)}
    temp_c = None
    temp_station = ""
    for st in geo["hko_temp_stations"]:
        if st in temp_map and temp_map[st] is not None:
            temp_c = temp_map[st]
            temp_station = st
            break
    if temp_c is None and temp_data:
        temp_c = _safe_float(temp_data[0].get("value"))
        temp_station = str(temp_data[0].get("place", ""))

    # Rainfall past 1h matched to venue district
    rain_data = ((raw.get("rainfall") or {}).get("data")) or []
    rain_map = {str(x.get("place", "")): _safe_float(x.get("max")) for x in rain_data if isinstance(x, dict)}
    rain_1h_mm = 0.0
    rain_district = ""
    for dist in geo["hko_rain_districts"]:
        if dist in rain_map and rain_map[dist] is not None:
            rain_1h_mm = rain_map[dist]
            rain_district = dist
            break

    # Relative humidity
    rh_data = ((raw.get("humidity") or {}).get("data")) or []
    humidity_pct = _safe_float(rh_data[0].get("value")) if rh_data and isinstance(rh_data[0], dict) else None

    warnings_raw = raw.get("warningMessage") or []
    if isinstance(warnings_raw, str):
        warnings_list = [warnings_raw] if warnings_raw.strip() else []
    elif isinstance(warnings_raw, list):
        warnings_list = [str(x).strip() for x in warnings_raw if str(x).strip()]
    else:
        warnings_list = []

    return {
        "temp_c": temp_c,
        "temp_station": temp_station,
        "humidity_pct": humidity_pct,
        "rain_1h_mm": round(float(rain_1h_mm or 0.0), 1),
        "rain_district": rain_district,
        "warning_messages": warnings_list,
        "update_time": str(raw.get("updateTime") or ""),
    }


def parse_hko_fnd(raw: dict[str, Any], target_date: str) -> dict[str, Any]:
    """Parse HKO 9-Day Weather Forecast (fnd) matched to the race meeting ISO date (YYYY-MM-DD)."""
    if not isinstance(raw, dict):
        return {}
    ymd = re.sub(r"\D", "", str(target_date or ""))[:8]
    forecasts = raw.get("weatherForecast") or []
    matched = None
    for item in forecasts:
        if isinstance(item, dict) and str(item.get("forecastDate") or "") == ymd:
            matched = item
            break
    if not matched and forecasts and isinstance(forecasts[0], dict):
        matched = forecasts[0]

    if not matched:
        return {"general_situation": str(raw.get("generalSituation") or "")}

    psr = str(matched.get("PSR") or "").strip()
    return {
        "forecast_date": str(matched.get("forecastDate") or ""),
        "weather_desc": str(matched.get("forecastWeather") or "").strip(),
        "wind_desc": str(matched.get("forecastWind") or "").strip(),
        "temp_min_c": _safe_float((matched.get("forecastMintemp") or {}).get("value")),
        "temp_max_c": _safe_float((matched.get("forecastMaxtemp") or {}).get("value")),
        "rh_min_pct": _safe_float((matched.get("forecastMinrh") or {}).get("value")),
        "rh_max_pct": _safe_float((matched.get("forecastMaxrh") or {}).get("value")),
        "psr": psr,
        "psr_rain_prob_est": PSR_RAIN_PROB_MAP.get(psr),
        "general_situation": str(raw.get("generalSituation") or "").strip(),
    }


def parse_hko_warnsum(raw: dict[str, Any]) -> dict[str, Any]:
    """Parse HKO Weather Warning Summary (warnsum) using the dedicated bilingual classifier."""
    return classify_hko_warnings(raw)


def parse_open_meteo_race_window(
    raw: dict[str, Any],
    meeting_date: str,
    post_times: list[str] | None = None,
    venue_code: str = "ST",
) -> dict[str, Any]:
    """
    Extract race-window temperature, rain probability, expected rain mm, pre-race 24h rain,
    and wind speed/direction from Open-Meteo hourly response.
    """
    hourly = (raw or {}).get("hourly") or {}
    times = hourly.get("time") or []
    if not times or not meeting_date:
        return {}

    # Determine start & end hour in HKT for the race meeting
    hours_parsed: list[int] = []
    for pt in post_times or []:
        m = re.match(r"^(\d{1,2}):(\d{2})$", str(pt or "").strip())
        if m:
            hours_parsed.append(int(m.group(1)))
    if hours_parsed:
        start_h = max(0, min(hours_parsed) - 1)
        end_h = min(23, max(hours_parsed) + 1)
    else:
        # Default: HV is typically night (18:00-23:00), ST is typically day (12:00-18:00)
        start_h, end_h = (18, 23) if (venue_code or "").upper() == "HV" else (12, 18)

    temps = hourly.get("temperature_2m") or []
    rhs = hourly.get("relative_humidity_2m") or []
    probs = hourly.get("precipitation_probability") or []
    precs = hourly.get("precipitation") or []
    wspds = hourly.get("wind_speed_10m") or []
    wdirs = hourly.get("wind_direction_10m") or []

    win_temps: list[float] = []
    win_rhs: list[float] = []
    win_probs: list[float] = []
    win_precs: list[float] = []
    win_wspds: list[float] = []
    win_wdirs: list[float] = []
    pre_24h_prec = 0.0

    try:
        win_start_dt = datetime.strptime(f"{meeting_date[:10]} {start_h:02d}:00", "%Y-%m-%d %H:%M")
        pre_24h_dt = win_start_dt - timedelta(hours=24)
    except Exception:
        win_start_dt = None
        pre_24h_dt = None

    for idx, t_str in enumerate(times):
        s = str(t_str)
        if pre_24h_dt and win_start_dt:
            try:
                cur_dt = datetime.strptime(s[:16], "%Y-%m-%dT%H:%M")
                if pre_24h_dt <= cur_dt < win_start_dt and idx < len(precs) and precs[idx] is not None:
                    pre_24h_prec += float(precs[idx])
            except Exception:
                pass

        if not s.startswith(meeting_date[:10]):
            continue
        m_hr = re.search(r"T(\d{2}):", s)
        if not m_hr:
            continue
        hr = int(m_hr.group(1))
        if start_h <= hr <= end_h:
            if idx < len(temps) and temps[idx] is not None:
                win_temps.append(float(temps[idx]))
            if idx < len(rhs) and rhs[idx] is not None:
                win_rhs.append(float(rhs[idx]))
            if idx < len(probs) and probs[idx] is not None:
                win_probs.append(float(probs[idx]))
            if idx < len(precs) and precs[idx] is not None:
                win_precs.append(float(precs[idx]))
            if idx < len(wspds) and wspds[idx] is not None:
                win_wspds.append(float(wspds[idx]))
            if idx < len(wdirs) and wdirs[idx] is not None:
                win_wdirs.append(float(wdirs[idx]))

    if not win_temps and not win_probs:
        return {}

    avg_wind_spd = round(sum(win_wspds) / len(win_wspds), 1) if win_wspds else None
    # Circular average not strictly required for coarse 8-point compass; median / middle hour works reliably
    mid_wind_dir = win_wdirs[len(win_wdirs) // 2] if win_wdirs else None
    wind_eval = evaluate_straight_wind_effect(venue_code, avg_wind_spd, mid_wind_dir)

    return {
        "window_label": f"{start_h:02d}:00–{end_h:02d}:00 HKT",
        "temp_min_c": round(min(win_temps), 1) if win_temps else None,
        "temp_max_c": round(max(win_temps), 1) if win_temps else None,
        "humidity_avg_pct": round(sum(win_rhs) / len(win_rhs), 0) if win_rhs else None,
        "rain_prob_max_pct": round(max(win_probs), 0) if win_probs else None,
        "rain_window_mm": round(sum(win_precs), 1),
        "rain_pre24h_mm": round(pre_24h_prec, 1),
        "wind_speed_kmh": avg_wind_spd,
        "wind_dir_deg": round(mid_wind_dir, 0) if mid_wind_dir is not None else None,
        "wind_dir_zh": degrees_to_compass_zh(mid_wind_dir),
        "wind_effect": wind_eval["effect"],
        "wind_impact_level": wind_eval["impact_level"],
        "wind_note": wind_eval["note"],
    }


def parse_hkjc_track_conditions_html(html_text: str) -> dict[str, Any]:
    """
    Parse HKJC official track/weather page for turf going, AWT going, penetrometer reading,
    Clegg hammer reading, and 24h rainfall/watering if published.
    """
    if not html_text:
        return {}
    if BeautifulSoup is not None:
        try:
            soup = BeautifulSoup(html_text, "lxml")
        except Exception:
            soup = BeautifulSoup(html_text, "html.parser")
        txt = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))
    else:
        txt = re.sub(r"<[^>]+>", " ", html_text)
        txt = re.sub(r"\s+", " ", txt)

    out: dict[str, Any] = {}

    # Penetrometer (度地儀指數, typically 2.40 - 3.90)
    m_pen = re.search(r"(?:度地儀指數|度地儀|Penetrometer)[^0-9]{0,20}(\d\.\d{1,2})", txt, re.IGNORECASE)
    if m_pen:
        val = float(m_pen.group(1))
        if 1.5 <= val <= 5.5:
            out["penetrometer"] = round(val, 2)

    # Clegg Hammer (硬度計指數 / Clegg Hammer Reading, typically 50 - 110)
    m_clg = re.search(r"(?:硬度計指數|硬度計|Clegg\s*Hammer)[^0-9]{0,20}(\d{2,3}(?:\.\d)?)", txt, re.IGNORECASE)
    if m_clg:
        val = float(m_clg.group(1))
        if 20.0 <= val <= 150.0:
            out["clegg_hammer"] = round(val, 1)

    # Turf going near "草地" or "場地狀況" (supports full & shorthand like 好至快 / 好至黏 / 黏至軟)
    going_pat = r"(好至快地?|好至黏地?|黏至軟地?|好地|快地|黏地|軟地|大爛地)"
    m_turf = re.search(rf"草地[^。；]{{0,45}}?{going_pat}", txt)
    if not m_turf:
        m_turf = re.search(rf"(?:場地狀況|掛牌)[^。；]{{0,24}}?{going_pat}", txt)
    if m_turf:
        norm_turf = normalize_going_label(m_turf.group(1), surface="草地")
        if norm_turf:
            out["turf_going"] = norm_turf

    # AWT going near "全天候" or "泥地"
    awt_pat = r"(濕慢地?|濕快地?|正常場地|快地|好地|慢地|封地|濕地)"
    m_awt = re.search(rf"(?:全天候|泥地)[^。；]{{0,45}}?{awt_pat}", txt)
    if m_awt:
        norm_awt = normalize_going_label(m_awt.group(1), surface="全天候跑道")
        if norm_awt:
            out["awt_going"] = norm_awt

    # Rainfall / watering (mm)
    m_rain = re.search(r"(?:總雨量|降雨量|過去24小時雨量|雨量)[^0-9]{0,16}(\d+(?:\.\d+)?)\s*(?:毫米|mm)", txt, re.IGNORECASE)
    if m_rain:
        out["hkjc_rain_mm"] = round(float(m_rain.group(1)), 1)

    m_water = re.search(r"(?:灑水量|灑水|灌溉)[^0-9]{0,16}(\d+(?:\.\d+)?)\s*(?:毫米|mm)", txt, re.IGNORECASE)
    if m_water:
        out["hkjc_watering_mm"] = round(float(m_water.group(1)), 1)

    return out


def fetch_meeting_weather_and_track(
    meeting: dict[str, Any],
    races: list[dict[str, Any]] | None = None,
    session: Any = None,
) -> dict[str, Any]:
    """
    Fetch live HKO weather + 9-day forecast + warnings, Open-Meteo race-window hourly forecast,
    and HKJC official track readings (non-blocking, resilient to any single upstream failure).
    """
    venue_code = (meeting.get("venue_code") or "ST").upper()
    if venue_code not in VENUE_GEO:
        venue_code = "HV" if "跑馬地" in str(meeting.get("venue") or "") else "ST"
    geo = VENUE_GEO[venue_code]
    meeting_date = str(meeting.get("date") or datetime.now(HKT).strftime("%Y-%m-%d"))
    post_times = [str(r.get("post_time") or "") for r in (races or []) if r.get("post_time")]

    # Determine dominant turf track & whether meeting has turf/AWT races
    turf_tracks = [r.get("track") for r in (races or []) if r.get("surface") != "全天候跑道" and r.get("track")]
    dominant_track = turf_tracks[0] if turf_tracks else ("AWT" if any(r.get("surface") == "全天候跑道" for r in (races or [])) else "A")
    racecard_turf_going = next(
        (
            normalize_going_label(r.get("going"), surface="草地")
            for r in (races or [])
            if r.get("surface") != "全天候跑道" and not is_placeholder_going(r.get("going"))
        ),
        "",
    )
    racecard_awt_going = next(
        (
            normalize_going_label(r.get("going"), surface="全天候跑道")
            for r in (races or [])
            if r.get("surface") == "全天候跑道" and not is_placeholder_going(r.get("going"))
        ),
        "",
    )

    hko_current: dict[str, Any] = {}
    hko_forecast: dict[str, Any] = {}
    hko_warnings: dict[str, Any] = classify_hko_warnings({})
    open_meteo: dict[str, Any] = {}
    hkjc_readings: dict[str, Any] = {}
    sources_ok: list[str] = []

    if requests is not None:
        sess = session or requests.Session()

        # 1. HKO Current Weather (rhrread)
        try:
            r = sess.get(f"{HKO_API_URL}?dataType=rhrread&lang=tc", headers=HEADERS, timeout=10)
            if r.status_code == 200:
                hko_current = parse_hko_rhrread(r.json(), venue_code=venue_code)
                if hko_current:
                    sources_ok.append("香港天文台實測")
        except Exception:
            pass

        # 2. HKO 9-Day Forecast (fnd)
        try:
            r = sess.get(f"{HKO_API_URL}?dataType=fnd&lang=tc", headers=HEADERS, timeout=10)
            if r.status_code == 200:
                hko_forecast = parse_hko_fnd(r.json(), target_date=meeting_date)
                if hko_forecast:
                    sources_ok.append("香港天文台預報")
        except Exception:
            pass

        # 3. HKO Active Warnings (warnsum)
        try:
            r = sess.get(f"{HKO_API_URL}?dataType=warnsum&lang=tc", headers=HEADERS, timeout=10)
            if r.status_code == 200:
                hko_warnings = parse_hko_warnsum(r.json())
        except Exception:
            pass

        # 4. Open-Meteo Exact Racecourse Hourly Forecast
        try:
            params = {
                "latitude": geo["lat"],
                "longitude": geo["lon"],
                "hourly": "temperature_2m,relative_humidity_2m,precipitation_probability,precipitation,wind_speed_10m,wind_direction_10m",
                "timezone": "Asia/Hong_Kong",
                "forecast_days": 7,
            }
            r = sess.get(OPEN_METEO_URL, params=params, headers=HEADERS, timeout=10)
            if r.status_code == 200:
                open_meteo = parse_open_meteo_race_window(
                    r.json(),
                    meeting_date=meeting_date,
                    post_times=post_times,
                    venue_code=venue_code,
                )
                if open_meteo:
                    sources_ok.append("Open-Meteo 賽時預報")
        except Exception:
            pass

        # 5. HKJC Official Track Conditions (best-effort across all configured URLs)
        for url in HKJC_TRACK_URLS:
            try:
                r = sess.get(url, headers=HEADERS, timeout=10)
                if r.status_code == 200 and len(r.text) > 500:
                    r.encoding = "utf-8"
                    parsed = parse_hkjc_track_conditions_html(r.text)
                    if parsed:
                        for k, v in parsed.items():
                            if v is not None and v != "":
                                hkjc_readings.setdefault(k, v)
                        if "馬會場地報告" not in sources_ok:
                            sources_ok.append("馬會場地報告")
                        if hkjc_readings.get("turf_going") and hkjc_readings.get("penetrometer") is not None:
                            break
            except Exception:
                continue

    return compile_weather_track_summary(
        venue_code=venue_code,
        meeting_date=meeting_date,
        dominant_track=dominant_track,
        has_awt_races=any(r.get("surface") == "全天候跑道" for r in (races or [])),
        racecard_turf_going=racecard_turf_going,
        racecard_awt_going=racecard_awt_going,
        hko_current=hko_current,
        hko_forecast=hko_forecast,
        hko_warnings=hko_warnings,
        open_meteo=open_meteo,
        hkjc_readings=hkjc_readings,
        sources_ok=sources_ok,
    )


def compile_weather_track_summary(
    venue_code: str,
    meeting_date: str,
    dominant_track: str = "A",
    has_awt_races: bool = False,
    racecard_turf_going: str = "",
    racecard_awt_going: str = "",
    hko_current: dict[str, Any] | None = None,
    hko_forecast: dict[str, Any] | None = None,
    hko_warnings: dict[str, Any] | None = None,
    open_meteo: dict[str, Any] | None = None,
    hkjc_readings: dict[str, Any] | None = None,
    sources_ok: list[str] | None = None,
) -> dict[str, Any]:
    """Assemble a clean, unified weather + track condition dict ready for models, UI, and Telegram."""
    vc = (venue_code or "ST").upper()
    if vc not in VENUE_GEO:
        vc = "ST"
    geo = VENUE_GEO[vc]
    hko_c = hko_current or {}
    hko_f = hko_forecast or {}
    raw_hko_w = hko_warnings or {}
    if isinstance(raw_hko_w, dict) and raw_hko_w.get("active_warnings"):
        hko_w = classify_hko_warnings(raw_hko_w)
    else:
        hko_w = classify_hko_warnings({})
        if isinstance(raw_hko_w, dict):
            explicit_wet = bool(raw_hko_w.get("wet_track_risk") or raw_hko_w.get("has_rain_or_storm_warning"))
            explicit_wind = bool(raw_hko_w.get("strong_wind_advisory"))
            hko_w["wet_track_risk"] = explicit_wet
            hko_w["has_rain_or_storm_warning"] = explicit_wet
            hko_w["strong_wind_advisory"] = explicit_wind
            hko_w["strong_wind_note"] = STRONG_WIND_ADVISORY_TEXT if explicit_wind else ""
    om = open_meteo or {}
    hkjc = hkjc_readings or {}

    rc_turf = normalize_going_label(racecard_turf_going, surface="草地")
    rc_awt = normalize_going_label(racecard_awt_going, surface="全天候跑道")
    hkjc_turf = normalize_going_label(hkjc.get("turf_going"), surface="草地")
    hkjc_awt = normalize_going_label(hkjc.get("awt_going"), surface="全天候跑道")
    turf_going_raw = rc_turf or hkjc_turf or ""
    awt_going_raw = rc_awt or hkjc_awt or ""

    rain_prob = om.get("rain_prob_max_pct")
    if rain_prob is None:
        rain_prob = hko_f.get("psr_rain_prob_est")

    rain_window_mm = om.get("rain_window_mm")
    rain_24h_mm = hkjc.get("hkjc_rain_mm")
    if rain_24h_mm is None:
        rain_24h_mm = om.get("rain_pre24h_mm")
    if rain_24h_mm is None and hko_c.get("rain_1h_mm") is not None:
        rain_24h_mm = hko_c.get("rain_1h_mm")

    wet_track_risk = bool(hko_w.get("wet_track_risk"))
    strong_wind_advisory = bool(hko_w.get("strong_wind_advisory"))
    strong_wind_note = str(hko_w.get("strong_wind_note") or (STRONG_WIND_ADVISORY_TEXT if strong_wind_advisory else ""))
    turf_state = classify_going_condition(
        turf_going_raw,
        surface="草地",
        penetrometer=hkjc.get("penetrometer"),
        rain_prob_pct=rain_prob,
        rain_mm_window=rain_window_mm,
        rain_mm_24h=rain_24h_mm,
        has_rain_warning=wet_track_risk,
    )
    awt_state = (
        classify_going_condition(
            awt_going_raw,
            surface="全天候跑道",
            clegg_hammer=hkjc.get("clegg_hammer"),
            rain_prob_pct=rain_prob,
            rain_mm_window=rain_window_mm,
            rain_mm_24h=rain_24h_mm,
            has_rain_warning=wet_track_risk,
        )
        if has_awt_races
        else None
    )

    course_spec = get_course_spec(vc, "全天候跑道" if dominant_track == "AWT" else "草地", dominant_track)

    return {
        "ok": bool(sources_ok or hkjc or hko_c or hko_f or om),
        "venue_code": vc,
        "venue": geo["venue"],
        "meeting_date": meeting_date,
        "updated_at": datetime.now(HKT).strftime("%Y-%m-%d %H:%M HKT"),
        "sources": sources_ok or [],
        "weather": {
            "temp_c": hko_c.get("temp_c"),
            "temp_station": hko_c.get("temp_station") or geo["venue"],
            "humidity_pct": hko_c.get("humidity_pct") or om.get("humidity_avg_pct"),
            "rain_1h_mm": hko_c.get("rain_1h_mm"),
            "rain_district": hko_c.get("rain_district") or geo["venue"],
            "forecast_desc": hko_f.get("weather_desc") or "",
            "forecast_wind": hko_f.get("wind_desc") or "",
            "forecast_temp_min_c": om.get("temp_min_c") if om.get("temp_min_c") is not None else hko_f.get("temp_min_c"),
            "forecast_temp_max_c": om.get("temp_max_c") if om.get("temp_max_c") is not None else hko_f.get("temp_max_c"),
            "psr": hko_f.get("psr") or "",
            "window_label": om.get("window_label") or "",
            "rain_prob_pct": rain_prob,
            "rain_window_mm": rain_window_mm,
            "rain_24h_mm": rain_24h_mm,
            "wind_speed_kmh": om.get("wind_speed_kmh"),
            "wind_dir_deg": om.get("wind_dir_deg"),
            "wind_dir_zh": om.get("wind_dir_zh") or "",
            "wind_effect": om.get("wind_effect") or "",
            "wind_impact_level": int(om.get("wind_impact_level") or 0),
            "wind_note": om.get("wind_note") or "",
            "active_warnings": hko_w.get("active_warnings") or [],
            "wet_warnings": hko_w.get("wet_warnings") or [],
            "wind_warnings": hko_w.get("wind_warnings") or [],
            "non_wet_warnings": hko_w.get("non_wet_warnings") or [],
            "wet_track_risk": wet_track_risk,
            "strong_wind_advisory": strong_wind_advisory,
            "strong_wind_note": strong_wind_note,
            "has_rain_or_storm_warning": wet_track_risk,
        },
        "track": {
            "dominant_track": dominant_track,
            "has_awt_races": has_awt_races,
            "course_spec": course_spec,
            "turf_going": turf_state["going_label"],
            "turf_going_source": turf_state["going_source"],
            "turf_wetness_level": turf_state["wetness_level"],
            "turf_tone": turf_state["tone"],
            "awt_going": awt_state["going_label"] if awt_state else "",
            "awt_wetness_level": awt_state["wetness_level"] if awt_state else 0,
            "penetrometer": hkjc.get("penetrometer"),
            "clegg_hammer": hkjc.get("clegg_hammer"),
            "watering_mm": hkjc.get("hkjc_watering_mm"),
            "rain_alert": turf_state["weather_rain_alert"],
            "wind_advisory": strong_wind_note,
        },
    }


def apply_live_going_to_weather_track(
    weather_track_payload: dict[str, Any],
    turf_going: str = "",
    awt_going: str = "",
    penetrometer: float | None = None,
    clegg_hammer: float | None = None,
    going_source: str = "馬會掛牌",
) -> tuple[dict[str, Any], bool]:
    """
    Overlay newly published live HKJC turf/AWT going (and optional penetrometer/Clegg readings)
    onto an existing `weather_track_payload`, upgrading placeholders ('待掛牌') or mid-meeting
    going changes (e.g. 好地 -> 黏地) without re-fetching HKO/Open-Meteo forecasts.

    Returns `(updated_payload, changed)`.
    """
    if not isinstance(weather_track_payload, dict):
        return weather_track_payload, False

    out = json.loads(json.dumps(weather_track_payload, ensure_ascii=False))
    w_info = out.setdefault("weather", {})
    t_info = out.setdefault("track", {})

    old_turf = str(t_info.get("turf_going") or "")
    old_awt = str(t_info.get("awt_going") or "")
    old_pen = t_info.get("penetrometer")
    old_clg = t_info.get("clegg_hammer")

    norm_turf = normalize_going_label(turf_going, surface="草地")
    norm_awt = normalize_going_label(awt_going, surface="全天候跑道")
    eff_pen = penetrometer if penetrometer is not None else old_pen
    eff_clg = clegg_hammer if clegg_hammer is not None else old_clg

    changed = False
    wet_track_risk = bool(w_info.get("wet_track_risk", w_info.get("has_rain_or_storm_warning")))
    rain_prob = w_info.get("rain_prob_pct")
    rain_window_mm = w_info.get("rain_window_mm")
    rain_24h_mm = w_info.get("rain_24h_mm")

    if norm_turf or (eff_pen is not None and eff_pen != old_pen):
        turf_raw = norm_turf or ("" if is_placeholder_going(old_turf) else old_turf)
        turf_state = classify_going_condition(
            turf_raw,
            surface="草地",
            penetrometer=eff_pen,
            rain_prob_pct=rain_prob,
            rain_mm_window=rain_window_mm,
            rain_mm_24h=rain_24h_mm,
            has_rain_warning=wet_track_risk,
        )
        if turf_state["going_label"] != old_turf or eff_pen != old_pen:
            changed = True
        t_info["turf_going"] = turf_state["going_label"]
        t_info["turf_going_source"] = going_source if norm_turf else turf_state["going_source"]
        t_info["turf_wetness_level"] = turf_state["wetness_level"]
        t_info["turf_tone"] = turf_state["tone"]
        t_info["penetrometer"] = eff_pen
        t_info["rain_alert"] = turf_state["weather_rain_alert"]

    if norm_awt or (eff_clg is not None and eff_clg != old_clg):
        awt_raw = norm_awt or ("" if is_placeholder_going(old_awt) else old_awt)
        awt_state = classify_going_condition(
            awt_raw,
            surface="全天候跑道",
            clegg_hammer=eff_clg,
            rain_prob_pct=rain_prob,
            rain_mm_window=rain_window_mm,
            rain_mm_24h=rain_24h_mm,
            has_rain_warning=wet_track_risk,
        )
        if awt_state["going_label"] != old_awt or eff_clg != old_clg:
            changed = True
        t_info["awt_going"] = awt_state["going_label"]
        t_info["awt_wetness_level"] = awt_state["wetness_level"]
        t_info["clegg_hammer"] = eff_clg
        t_info["has_awt_races"] = True

    if changed:
        now_hkt = datetime.now(HKT).strftime("%Y-%m-%d %H:%M HKT")
        out["updated_at"] = now_hkt
        t_info["going_updated_at"] = now_hkt
        sources = list(out.get("sources") or [])
        if going_source and going_source not in sources:
            sources.append(going_source)
        out["sources"] = sources
    return out, changed


def save_weather_track_cache(payload: dict[str, Any]) -> None:
    with open(DATA_DIR / "weather_track.json", "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)


def load_weather_track_cache() -> dict[str, Any] | None:
    path = DATA_DIR / "weather_track.json"
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
