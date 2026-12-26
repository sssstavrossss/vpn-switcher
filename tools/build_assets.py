"""Rebuild app/static/europe.json and app/static/flags.svg.

    python3 tools/build_assets.py

The app never runs this. Run it after adding a city or a country below.
It downloads the country outlines (world-atlas) and the flags
(circle-flags) at the versions pinned here. Needs Python 3.10 or newer.
"""

import json
import math
import re
import urllib.request
from pathlib import Path

STATIC = Path(__file__).resolve().parent.parent / "app" / "static"
ATLAS_URL = "https://cdn.jsdelivr.net/npm/world-atlas@2.0.2/countries-50m.json"
FLAG_URL = "https://cdn.jsdelivr.net/gh/HatScripts/circle-flags@v2.9.0/flags/{code}.svg"

# Longitude and latitude, keyed the way AirVPN names the city. A city that
# is missing here is still in the page's list. It only has no circle.
CITIES = {
    "al/Tirana": (19.82, 41.33),
    "at/Vienna": (16.37, 48.21),
    "ba/Sarajevo": (18.41, 43.86),
    "be/Brussels": (4.35, 50.85),
    "bg/Sofia": (23.32, 42.70),
    "ch/Geneva": (6.14, 46.20),
    "ch/Zurich": (8.54, 47.37),
    "cz/Prague": (14.42, 50.09),
    "de/Berlin": (13.40, 52.52),
    "de/Dusseldorf": (6.78, 51.23),
    "de/Frankfurt": (8.68, 50.11),
    "de/Munich": (11.58, 48.14),
    "dk/Copenhagen": (12.57, 55.68),
    "ee/Tallinn": (24.75, 59.44),
    "es/Barcelona": (2.17, 41.39),
    "es/Madrid": (-3.70, 40.42),
    "es/Valencia": (-0.38, 39.47),
    "fi/Helsinki": (24.94, 60.17),
    "fr/Marseille": (5.37, 43.30),
    "fr/Paris": (2.35, 48.86),
    "gb/London": (-0.13, 51.51),
    "gb/Manchester": (-2.24, 53.48),
    "gr/Athens": (23.73, 37.98),
    "hr/Zagreb": (15.98, 45.81),
    "hu/Budapest": (19.04, 47.50),
    "ie/Dublin": (-6.26, 53.35),
    "it/Milan": (9.19, 45.46),
    "it/Rome": (12.50, 41.90),
    "lt/Vilnius": (25.28, 54.69),
    "lu/Luxembourg": (6.13, 49.61),
    "lv/Riga": (24.11, 56.95),
    "md/Chisinau": (28.86, 47.01),
    "mk/Skopje": (21.43, 42.00),
    "nl/Alblasserdam": (4.66, 51.87),
    "nl/Amsterdam": (4.90, 52.37),
    "no/Oslo": (10.75, 59.91),
    "pl/Warsaw": (21.01, 52.23),
    "pt/Lisbon": (-9.14, 38.72),
    "ro/Bucharest": (26.10, 44.43),
    "rs/Belgrade": (20.46, 44.79),
    "se/Gothenburg": (11.97, 57.71),
    "se/Stockholm": (18.07, 59.33),
    "si/Ljubljana": (14.51, 46.06),
    "sk/Bratislava": (17.11, 48.15),
    "ua/Kyiv": (30.52, 50.45),
}
# Countries outside Europe where AirVPN has servers. They get a flag only.
ELSEWHERE = ("br", "ca", "jp", "nz", "sg", "tw", "us")

# Country codes by ISO 3166 number, which is how the outlines are keyed.
CODES = {
    "008": "al", "040": "at", "070": "ba", "056": "be", "100": "bg", "756": "ch", "203": "cz", "276": "de",
    "208": "dk", "233": "ee", "724": "es", "246": "fi", "250": "fr", "826": "gb", "300": "gr", "191": "hr",
    "348": "hu", "372": "ie", "380": "it", "440": "lt", "442": "lu", "428": "lv", "498": "md", "807": "mk",
    "528": "nl", "578": "no", "616": "pl", "620": "pt", "642": "ro", "688": "rs", "752": "se", "705": "si",
    "703": "sk", "804": "ua",
}  # fmt: skip

# Lambert conformal conic, the usual projection for a map of Europe.
_P1, _P2, _P0, _L0 = (math.radians(degrees) for degrees in (42, 58, 50, 10))
_N = math.log(math.cos(_P1) / math.cos(_P2)) / math.log(
    math.tan(math.pi / 4 + _P2 / 2) / math.tan(math.pi / 4 + _P1 / 2)
)
_F = math.cos(_P1) * math.tan(math.pi / 4 + _P1 / 2) ** _N / _N
_R0 = _F / math.tan(math.pi / 4 + _P0 / 2) ** _N
SCALE = 1300
WIDTH, HEIGHT, MARGIN = 800, 630, 30
SMALLEST_ISLAND = 6
CLOSEST_POINTS = 1.4


def project(longitude: float, latitude: float) -> tuple[float, float]:
    latitude = max(min(latitude, 85), -60)
    radius = _F / math.tan(math.pi / 4 + math.radians(latitude) / 2) ** _N
    angle = _N * (math.radians(longitude) - _L0)
    return radius * math.sin(angle) * SCALE + 400, (radius * math.cos(angle) - _R0) * SCALE + 300


def clip(outline: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Cut an outline at the edges of the map (Sutherland-Hodgman)."""
    edges = ((0, -MARGIN, 1), (0, WIDTH + MARGIN, -1), (1, -MARGIN, 1), (1, HEIGHT + MARGIN, -1))
    for axis, limit, side in edges:
        kept = []
        for index, point in enumerate(outline):
            before = outline[index - 1]
            if ((point[axis] - limit) * side >= 0) != ((before[axis] - limit) * side >= 0):
                part = (limit - before[axis]) / (point[axis] - before[axis])
                kept.append(tuple(before[i] + part * (point[i] - before[i]) for i in (0, 1)))
            if (point[axis] - limit) * side >= 0:
                kept.append(point)
        outline = kept
    return outline


def path(outline: list[tuple[float, float]]) -> str:
    """An SVG path in relative steps, which is the shortest way to write it."""
    area = abs(sum(a[0] * b[1] - b[0] * a[1] for a, b in zip(outline, outline[1:] + outline[:1], strict=True))) / 2
    if area < SMALLEST_ISLAND:
        return ""
    points: list[tuple[int, int]] = []
    for x, y in outline:
        point = (round(x * 10), round(y * 10))
        if not points or math.dist(point, points[-1]) >= CLOSEST_POINTS * 10:
            points.append(point)
    if len(points) < 3:
        return ""
    steps = [(b[0] - a[0], b[1] - a[1]) for a, b in zip(points, points[1:], strict=False)]
    text = " ".join(f"{dx / 10:g} {dy / 10:g}" for dx, dy in steps)
    text = re.sub(r"\b0\.", ".", text).replace(" -", "-")
    return f"M{points[0][0] / 10:g} {points[0][1] / 10:g}l{text}z"


def outlines(atlas: dict) -> tuple[dict[str, str], str]:
    """Paths by country code, and one path for all the other land."""
    (scale_x, scale_y), (move_x, move_y) = atlas["transform"]["scale"], atlas["transform"]["translate"]
    arcs = []
    for arc in atlas["arcs"]:
        x = y = 0
        points = []
        for dx, dy in arc:
            x, y = x + dx, y + dy
            points.append((x * scale_x + move_x, y * scale_y + move_y))
        arcs.append(points)

    countries: dict[str, str] = {}
    other = ""
    for country in atlas["objects"]["countries"]["geometries"]:
        polygons = country.get("arcs") or []
        drawn = ""
        for polygon in [polygons] if country["type"] == "Polygon" else polygons:
            coast: list[tuple[float, float]] = []
            for index in polygon[0]:
                arc = arcs[index] if index >= 0 else arcs[~index][::-1]
                coast += arc[1:] if coast else arc
            if any(-30 < longitude < 60 and 25 < latitude < 75 for longitude, latitude in coast):
                drawn += path(clip([project(*point) for point in coast]))
        code = CODES.get(country.get("id", ""))
        if code:
            countries[code] = countries.get(code, "") + drawn
        else:
            other += drawn
    return countries, other


def download(url: str) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": "vpn-switcher"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return response.read().decode()


def flag(code: str) -> str:
    """One flag as a symbol. The page cuts the circle, so the mask goes."""
    drawing = re.sub(r"</?svg[^>]*>|<mask.*?</mask>|</?g[^>]*mask[^>]*>", "", download(FLAG_URL.format(code=code)))
    if " id=" in drawing or "url(" in drawing or drawing.count("<g") != drawing.count("</g>") - 1:
        raise SystemExit(f"The {code} flag is drawn in a way this script does not handle.")
    return f'<symbol id="{code}" viewBox="0 0 512 512">{drawing.removesuffix("</g>")}</symbol>'


def main() -> None:
    countries, other = outlines(json.loads(download(ATLAS_URL)))
    missing = {city.partition("/")[0] for city in CITIES} - countries.keys()
    if missing:
        raise SystemExit(f"No outline for {', '.join(sorted(missing))}.")
    cities = {city: [round(axis, 1) for axis in project(*place)] for city, place in CITIES.items()}
    europe = {"countries": countries, "other": other, "cities": cities}
    (STATIC / "europe.json").write_text(json.dumps(europe, separators=(",", ":")) + "\n", encoding="utf-8")
    flags = "".join(flag(code) for code in sorted({*countries, *ELSEWHERE}))
    (STATIC / "flags.svg").write_text(f'<svg xmlns="http://www.w3.org/2000/svg">{flags}</svg>\n', encoding="utf-8")


if __name__ == "__main__":
    main()
