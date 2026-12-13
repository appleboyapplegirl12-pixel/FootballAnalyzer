"""Configuration for Football Auto Analyzer & Backtester."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
STATIC_DIR = BASE_DIR / "static"

DATA_DIR.mkdir(parents=True, exist_ok=True)
STATIC_DIR.mkdir(parents=True, exist_ok=True)

LEAGUES = {
    "E0": {
        "code": "E0",
        "name_zh": "英超",
        "name_en": "Premier League",
        "country": "England",
        "source_type": "fd_eu",
        "espn_slug": "eng.1",
    },
    "SP1": {
        "code": "SP1",
        "name_zh": "西甲",
        "name_en": "La Liga",
        "country": "Spain",
        "source_type": "fd_eu",
        "espn_slug": "esp.1",
    },
    "I1": {
        "code": "I1",
        "name_zh": "意甲",
        "name_en": "Serie A",
        "country": "Italy",
        "source_type": "fd_eu",
        "espn_slug": "ita.1",
    },
    "D1": {
        "code": "D1",
        "name_zh": "德甲",
        "name_en": "Bundesliga",
        "country": "Germany",
        "source_type": "fd_eu",
        "espn_slug": "ger.1",
    },
    "UCL": {
        "code": "UCL",
        "name_zh": "歐聯",
        "name_en": "UEFA Champions League",
        "country": "Europe",
        "source_type": "espn_cup",
        "espn_slug": "uefa.champions",
    },
    "UEL": {
        "code": "UEL",
        "name_zh": "歐霸",
        "name_en": "UEFA Europa League",
        "country": "Europe",
        "source_type": "espn_cup",
        "espn_slug": "uefa.europa",
    },
    "J1": {
        "code": "J1",
        "name_zh": "日職",
        "name_en": "J1 League",
        "country": "Japan",
        "source_type": "fd_new",
        "fd_new_code": "JPN",
        "espn_slug": "jpn.1",
    },
}


def get_recent_seasons(count: int = 3, ref_date: datetime | None = None) -> list[str]:
    """Return recent European football season codes like ['2627', '2526', '2425']."""
    now = ref_date or datetime.now()
    start_year = now.year if now.month >= 8 else now.year - 1
    seasons = []
    for i in range(count):
        y1 = (start_year - i) % 100
        y2 = (start_year - i + 1) % 100
        seasons.append(f"{y1:02d}{y2:02d}")
    return seasons


DEFAULT_MODEL_WEIGHTS = {
    "poisson": 0.45,
    "elo": 0.25,
    "ml": 0.30,
}

DEFAULT_SETTINGS = {
    "min_ev": 0.03,
    "kelly_fraction": 0.25,
    "max_stake_pct": 0.05,
    "elo_k": 24.0,
    "elo_home_adv": 60.0,
    "poisson_decay": 0.0025,
    "dixon_coles_rho": -0.06,
}

# Normalization map from ESPN / external team names -> canonical dataset names
TEAM_NAME_ALIASES = {
    # Premier League
    "manchester united": "Man United",
    "manchester utd": "Man United",
    "man utd": "Man United",
    "manchester city": "Man City",
    "tottenham hotspur": "Tottenham",
    "spurs": "Tottenham",
    "newcastle united": "Newcastle",
    "newcastle utd": "Newcastle",
    "west ham united": "West Ham",
    "west ham utd": "West Ham",
    "wolverhampton wanderers": "Wolves",
    "wolverhampton": "Wolves",
    "brighton & hove albion": "Brighton",
    "brighton and hove albion": "Brighton",
    "nottingham forest": "Nott'm Forest",
    "nottm forest": "Nott'm Forest",
    "afc bournemouth": "Bournemouth",
    "leicester city": "Leicester",
    "ipswich town": "Ipswich",
    "leeds united": "Leeds",
    "sheffield united": "Sheffield United",
    "luton town": "Luton",
    "crystal palace": "Crystal Palace",
    "aston villa": "Aston Villa",
    "sunderland afc": "Sunderland",
    # La Liga
    "atletico madrid": "Ath Madrid",
    "atlético madrid": "Ath Madrid",
    "club atletico de madrid": "Ath Madrid",
    "athletic club": "Ath Bilbao",
    "athletic bilbao": "Ath Bilbao",
    "real betis": "Betis",
    "real sociedad": "Sociedad",
    "celta vigo": "Celta",
    "rc celta": "Celta",
    "rayo vallecano": "Vallecano",
    "deportivo alaves": "Alaves",
    "deportivo alavés": "Alaves",
    "alavés": "Alaves",
    "rcd espanyol": "Espanol",
    "espanyol": "Espanol",
    "rcd mallorca": "Mallorca",
    "ud las palmas": "Las Palmas",
    "real valladolid": "Valladolid",
    "cd leganes": "Leganes",
    "leganés": "Leganes",
    "fc barcelona": "Barcelona",
    "real madrid": "Real Madrid",
    "sevilla fc": "Sevilla",
    "valencia cf": "Valencia",
    "villarreal cf": "Villarreal",
    "getafe cf": "Getafe",
    "ca osasuna": "Osasuna",
    "girona fc": "Girona",
    # Serie A
    "inter milan": "Inter",
    "internazionale": "Inter",
    "ac milan": "Milan",
    "as roma": "Roma",
    "ss lazio": "Lazio",
    "ssc napoli": "Napoli",
    "hellas verona": "Verona",
    "atalanta bc": "Atalanta",
    "acf fiorentina": "Fiorentina",
    "bologna fc": "Bologna",
    "torino fc": "Torino",
    "udinese calcio": "Udinese",
    "genoa cfc": "Genoa",
    "cagliari calcio": "Cagliari",
    "empoli fc": "Empoli",
    "us lecce": "Lecce",
    "parma calcio": "Parma",
    "como 1907": "Como",
    "venezia fc": "Venezia",
    "ac monza": "Monza",
    # Bundesliga
    "bayern munich": "Bayern Munich",
    "fc bayern munich": "Bayern Munich",
    "bayern munchen": "Bayern Munich",
    "borussia dortmund": "Dortmund",
    "bayer leverkusen": "Leverkusen",
    "bayer 04 leverkusen": "Leverkusen",
    "eintracht frankfurt": "Ein Frankfurt",
    "borussia monchengladbach": "M'gladbach",
    "borussia mönchengladbach": "M'gladbach",
    "vfb stuttgart": "Stuttgart",
    "vfl wolfsburg": "Wolfsburg",
    "sc freiburg": "Freiburg",
    "tsg hoffenheim": "Hoffenheim",
    "1. fsv mainz 05": "Mainz",
    "fsv mainz 05": "Mainz",
    "mainz 05": "Mainz",
    "fc augsburg": "Augsburg",
    "sv werder bremen": "Werder Bremen",
    "1. fc union berlin": "Union Berlin",
    "fc union berlin": "Union Berlin",
    "vfl bochum": "Bochum",
    "1. fc heidenheim 1846": "Heidenheim",
    "fc heidenheim": "Heidenheim",
    "fc st. pauli": "St Pauli",
    "st. pauli": "St Pauli",
    "holstein kiel": "Holstein Kiel",
    "1. fc koln": "FC Koln",
    "1. fc köln": "FC Koln",
    "fc koln": "FC Koln",
    "hamburger sv": "Hamburg",
    # J1 League (ESPN -> football-data.co.uk/new/JPN.csv)
    "yokohama f. marinos": "Yokohama F. Marinos",
    "yokohama f marinos": "Yokohama F. Marinos",
    "urawa red diamonds": "Urawa Reds",
    "urawa reds": "Urawa Reds",
    "kashima antlers": "Kashima Antlers",
    "kawasaki frontale": "Kawasaki Frontale",
    "vissel kobe": "Vissel Kobe",
    "sanfrecce hiroshima": "Sanfrecce Hiroshima",
    "fc tokyo": "FC Tokyo",
    "cerezo osaka": "Cerezo Osaka",
    "gamba osaka": "Gamba Osaka",
    "nagoya grampus": "Nagoya Grampus",
    "kashiwa reysol": "Kashiwa Reysol",
    "avispa fukuoka": "Avispa Fukuoka",
    "kyoto sanga fc": "Kyoto",
    "kyoto sanga": "Kyoto",
    "albirex niigata": "Albirex Niigata",
    "shonan bellmare": "Shonan Bellmare",
    "tokyo verdy": "Tokyo Verdy",
    "fc machida zelvia": "Machida",
    "machida zelvia": "Machida",
    "jubilo iwata": "Jubilo Iwata",
    "hokkaido consadole sapporo": "Sapporo",
    "consadole sapporo": "Sapporo",
    "sagan tosu": "Sagan Tosu",
    "shimizu s-pulse": "Shimizu S-Pulse",
    "yokohama fc": "Yokohama FC",
    "fagiano okayama": "Okayama",
}
