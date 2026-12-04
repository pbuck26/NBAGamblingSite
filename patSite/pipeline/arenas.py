"""Where games are played: enough geography for travel, time-zone and altitude features."""
import math
from collections import namedtuple

# utc: standard-time offset from UTC in hours. elevation in feet.
Place = namedtuple("Place", "lat lon utc elevation")

ARENAS = {
    "Atlanta Hawks": Place(33.757, -84.396, -5, 1050),
    "Boston Celtics": Place(42.366, -71.062, -5, 20),
    "Brooklyn Nets": Place(40.683, -73.975, -5, 30),
    "Charlotte Hornets": Place(35.225, -80.839, -5, 750),
    "Chicago Bulls": Place(41.881, -87.674, -6, 595),
    "Cleveland Cavaliers": Place(41.497, -81.688, -5, 650),
    "Dallas Mavericks": Place(32.790, -96.810, -6, 430),
    "Denver Nuggets": Place(39.749, -105.008, -7, 5280),
    "Detroit Pistons": Place(42.341, -83.055, -5, 600),
    "Golden State Warriors": Place(37.768, -122.388, -8, 10),
    "Houston Rockets": Place(29.751, -95.362, -6, 50),
    "Indiana Pacers": Place(39.764, -86.156, -5, 715),
    "Los Angeles Clippers": Place(33.945, -118.343, -8, 100),
    "Los Angeles Lakers": Place(34.043, -118.267, -8, 270),
    "Memphis Grizzlies": Place(35.138, -90.051, -6, 260),
    "Miami Heat": Place(25.781, -80.188, -5, 10),
    "Milwaukee Bucks": Place(43.045, -87.917, -6, 620),
    "Minnesota Timberwolves": Place(44.980, -93.276, -6, 830),
    "New Orleans Pelicans": Place(29.949, -90.082, -6, 5),
    "New York Knicks": Place(40.751, -73.994, -5, 35),
    "Oklahoma City Thunder": Place(35.463, -97.515, -6, 1200),
    "Orlando Magic": Place(28.539, -81.384, -5, 100),
    "Philadelphia 76ers": Place(39.901, -75.172, -5, 15),
    "Phoenix Suns": Place(33.446, -112.071, -7, 1090),
    "Portland Trail Blazers": Place(45.532, -122.667, -8, 50),
    "Sacramento Kings": Place(38.580, -121.500, -8, 30),
    "San Antonio Spurs": Place(29.427, -98.438, -6, 650),
    "Toronto Raptors": Place(43.643, -79.379, -5, 250),
    "Utah Jazz": Place(40.768, -111.901, -7, 4230),
    "Washington Wizards": Place(38.898, -77.021, -5, 50),
}

# Cities that host games away from a team's own arena.
OTHER_SITES = {
    "Las Vegas": Place(36.103, -115.178, -8, 2000),
    "Paradise": Place(36.103, -115.178, -8, 2000),
    "Mexico City": Place(19.420, -99.130, -6, 7350),
    "Austin": Place(30.280, -97.730, -6, 500),
    "Paris": Place(48.840, 2.380, 1, 115),
    "London": Place(51.500, 0.000, 0, 35),
    "Berlin": Place(52.510, 13.440, 1, 110),
    "Manchester": Place(53.490, -2.240, 0, 125),
}

HIGH_ALTITUDE_FT = 4000   # Denver and Salt Lake City (and Mexico City)

EAST = {"Atlanta Hawks", "Boston Celtics", "Brooklyn Nets", "Charlotte Hornets", "Chicago Bulls",
        "Cleveland Cavaliers", "Detroit Pistons", "Indiana Pacers", "Miami Heat", "Milwaukee Bucks",
        "New York Knicks", "Orlando Magic", "Philadelphia 76ers", "Toronto Raptors", "Washington Wizards"}
CONFERENCE = {team: ("East" if team in EAST else "West") for team in ARENAS}


def game_site(home_team, neutral_site, venue_city):
    """Where a game is played, or None for a neutral site we don't know."""
    if venue_city in OTHER_SITES:
        return OTHER_SITES[venue_city]
    return None if neutral_site else ARENAS[home_team]


def distance_km(a, b):
    """Great-circle distance between two places."""
    lat1, lon1, lat2, lon2 = map(math.radians, (a.lat, a.lon, b.lat, b.lon))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 2 * 6371 * math.asin(math.sqrt(h))
