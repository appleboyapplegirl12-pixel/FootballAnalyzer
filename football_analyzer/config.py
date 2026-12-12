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
        "espn_slug": "eng.1",
    },
    "SP1": {
        "code": "SP1",
        "name_zh": "西甲",
        "name_en": "La Liga",
        "country": "Spain",
        "espn_slug": "esp.1",
    },
    "I1": {
        "code": "I1",
        "name_zh": "意甲",
        "name_en": "Serie A",
        "country": "Italy",
        "espn_slug": "ita.1",
    },
    "D1": {
        "code": "D1",
        "name_zh": "德甲",
        "name_en": "Bundesliga",
        "country": "Germany",
        "espn_slug": "ger.1",
    },
    "F1": {
        "code": "F1",
        "name_zh": "法甲",
        "name_en": "Ligue 1",
        "country": "France",
        "espn_slug": "fra.1",
    },
    "E1": {
        "code": "E1",
        "name_zh": "英冠",
        "name_en": "Championship",
        "country": "England",
        "espn_slug": "eng.2",
    },
}


def get_recent_seasons(count: int = 3, ref_date: datetime | None = None) -> list[str]:
    """Return recent European football season codes like ['2627', '2526', '2425']."""
    now = ref_date or datetime.now()
    # European seasons start around August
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

# Normalization map from ESPN / external team names -> football-data.co.uk canonical names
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
    # Ligue 1
    "paris saint-germain": "Paris SG",
    "paris saint germain": "Paris SG",
    "psg": "Paris SG",
    "olympique de marseille": "Marseille",
    "olympique marseille": "Marseille",
    "olympique lyonnais": "Lyon",
    "as monaco": "Monaco",
    "lille osc": "Lille",
    "losc lille": "Lille",
    "ogc nice": "Nice",
    "rc lens": "Lens",
    "stade rennais": "Rennes",
    "stade brestois 29": "Brest",
    "stade brestois": "Brest",
    "stade de reims": "Reims",
    "rc strasbourg alsace": "Strasbourg",
    "rc strasbourg": "Strasbourg",
    "fc nantes": "Nantes",
    "toulouse fc": "Toulouse",
    "montpellier hsc": "Montpellier",
    "aj auxerre": "Auxerre",
    "angers sco": "Angers",
    "le havre ac": "Le Havre",
    "as saint-etienne": "St Etienne",
    "saint-étienne": "St Etienne",
    # Championship
    "west bromwich albion": "West Brom",
    "queens park rangers": "QPR",
    "sheffield wednesday": "Sheffield Weds",
    "blackburn rovers": "Blackburn",
    "bristol city": "Bristol City",
    "cardiff city": "Cardiff",
    "coventry city": "Coventry",
    "derby county": "Derby",
    "hull city": "Hull",
    "middlesbrough fc": "Middlesbrough",
    "millwall fc": "Millwall",
    "norwich city": "Norwich",
    "oxford united": "Oxford",
    "plymouth argyle": "Plymouth",
    "portsmouth fc": "Portsmouth",
    "preston north end": "Preston",
    "stoke city": "Stoke",
    "swansea city": "Swansea",
    "watford fc": "Watford",
    "burnley fc": "Burnley",
}
