"""The area page for a place wider than a street: a ZIP code, a
neighborhood or a whole borough.

WHY (owner, Dec 30 2026 meeting): the front page only took a street, and
"10457", "Fordham" or "Bronx" was "We couldn't find that street". The same
box now takes any of them; street + borough works as before.

What each shows
  ZIP code, neighborhood -- the representatives, community boards and facts
    of every tax lot in it, in area_service's own AreaReport. No building
    list: that needs a street, and the page says so.
  Borough -- its community boards. A borough has far too many districts for
    "your representatives" to mean anything, so none are listed.

Neighborhoods come from the City's own list (NTAs, "neighborhood tabulation
areas"), which says which census tracts are in each; tax lots carry their
tract. The City groups some ("Carroll Gardens-Cobble Hill-Gowanus-Red
Hook"), so a report names everything it covers rather than passing the
group off as one neighborhood. Names only the community board directory has
("Central Harlem") show that whole community district, and say so.
Neighborhood lines are not official, and nothing here is guessed: a name
must match in full.
"""

from __future__ import annotations

import logging
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import area_service
import street_suggestions
from area_service import AreaReport, BOROUGHS, InvalidArea
from building_service import LookupUnavailable, _TTLCache
from i18n import gettext

logger = logging.getLogger(__name__)

NEIGHBORHOODS_URL = "https://data.cityofnewyork.us/resource/hm78-6dwm.json"  # 2020 census tracts to NTAs
MAX_ROWS = 20000          # the largest ZIP code (10314) is ~1,500 rows
# 40 points fit in one map request. 40 for a whole ZIP code missed 2 of
# 10463's 4 Assembly districts (live check, 2026-12-30); 200 found them all.
MAX_BATCHES = 5

_BOROUGH_BY_CODE = {code: name for name, (code, *_) in BOROUGHS.items()}
# Typed with one of these at the end, it's a street even if a neighborhood
# shares the name ("Pelham Parkway"). Square and Terrace are left out:
# Westchester Square and Windsor Terrace are neighborhoods.
_ROAD_WORDS = {"STREET", "AVENUE", "ROAD", "BOULEVARD", "PARKWAY", "DRIVE", "LANE", "COURT", "PLACE",
               "HIGHWAY", "EXPRESSWAY", "TURNPIKE"}
_ONE_NAME = {"Bedford-Stuyvesant", "Co-op City"}  # a hyphen that doesn't join two neighborhoods
_ALIASES = {"BED STUY": "BEDFORD STUYVESANT", "LIC": "LONG ISLAND CITY", "UWS": "UPPER WEST SIDE",
            "UES": "UPPER EAST SIDE", "LES": "LOWER EAST SIDE", "FIDI": "FINANCIAL DISTRICT",
            "BORO PARK": "BOROUGH PARK"}

_names_cache = _TTLCache(24 * 3600, 2)
_rows_cache = _TTLCache(area_service.CACHE_TTL_SECONDS, 256)


class ZipNotFound(Exception):
    """A NYC-looking ZIP code with no property in it."""


@dataclass(frozen=True)
class Neighborhood:
    name: str                   # as the City writes it, e.g. "Red Hook"
    borough: str
    column: str                 # which tax-lot column `codes` are for: "bct2020" or "cd"
    codes: tuple[str, ...]
    covers: str | None = None   # what the report really covers, when that's more than `name`


def clear_caches() -> None:
    _names_cache.clear()
    _rows_cache.clear()


# ---------------------------------------------------------------------------
# Reading what was typed
# ---------------------------------------------------------------------------


def _tokens(text: str | None) -> list[str]:
    return re.sub(r"[^A-Z0-9 ]", " ", re.sub(r"['’.]", "", (text or "").upper())).split()


def read_place(text: str | None) -> tuple[str, str] | None:
    """("zip", "10457"), ("borough", "Bronx"), or None if it's neither.

    Only when that is all there is: "Bronx, NY 10457" is a ZIP code, while
    "Queens Blvd" and "Echo Place 10457" are still streets.
    """
    tokens = _tokens(text)
    if len(tokens) == 1 and re.fullmatch(r"\d{5}", tokens[0]):
        return "zip", tokens[0]
    borough, used = street_suggestions._borough_of(tokens)
    if not tokens or used != len(tokens):
        return None
    zip_code = street_suggestions._zip_in(tokens)
    if zip_code:
        return "zip", zip_code
    return ("borough", borough) if borough else None


def _key(text: str) -> str:
    words = _tokens(text)
    if words[:1] == ["THE"]:
        words = words[1:]
    if len(words) > 1:
        words[0] = {"ST": "SAINT", "MT": "MOUNT", "FT": "FORT"}.get(words[0], words[0])
        words[-1] = {"SQ": "SQUARE", "HTS": "HEIGHTS", "HGTS": "HEIGHTS", "PK": "PARK", "VLG": "VILLAGE"}.get(words[-1], words[-1])
    key = " ".join(words)
    return _ALIASES.get(key, key)


def _city_neighborhoods() -> dict[str, list[tuple[str, str, str, str]]]:
    """Name key -> [(name, borough, the City's full name, tract)]."""
    cached = _names_cache.get("nta")
    if cached is not None:
        return cached
    rows = area_service._get_json(NEIGHBORHOODS_URL, {
        "$select": "ntaname,boroname,boroct2020", "$where": "ntatype='0'", "$limit": "5000"})
    names: dict[str, list] = {}
    for row in rows if isinstance(rows, list) else []:
        full, borough, tract = (str(row.get(k) or "").strip() for k in ("ntaname", "boroname", "boroct2020"))
        if borough not in BOROUGHS or not re.fullmatch(r"[1-5]\d{6}", tract):
            continue
        plain = re.sub(r"\s*\([^)]*\)", "", full)  # "Bushwick (East)" -> "Bushwick"
        parts = [plain] if plain in _ONE_NAME else dict.fromkeys([plain, *plain.split("-")])
        for part in parts:
            names.setdefault(_key(part), []).append((part.strip(), borough, full, tract))
    if names:
        _names_cache.put("nta", names)
    return names


def _from_city_list(key: str) -> list[Neighborhood]:
    by_borough: dict[str, list] = {}
    for row in _city_neighborhoods().get(key, []):
        by_borough.setdefault(row[1], []).append(row)
    out = []
    for borough, rows in by_borough.items():
        name = rows[0][0]
        full = sorted({row[2] for row in rows})
        covers = None if all(re.sub(r"\s*\([^)]*\)", "", f) == name for f in full) else "; ".join(
            f.replace("-", ", ") if f not in _ONE_NAME else f for f in full)
        out.append(Neighborhood(name, borough, "bct2020", tuple(sorted({row[3] for row in rows})), covers))
    return out


def _from_community_boards(key: str) -> list[Neighborhood]:
    found: dict[str, list] = {}
    for code, board in area_service.community_boards().items():
        for name in re.split(r",|\band\b", board["neighborhoods"]):
            if name.strip() and _key(name) == key:
                borough = next(b for b, spec in BOROUGHS.items() if spec[3] == code[0])
                found.setdefault(borough, []).append((name.strip(), code, board["name"]))
    return [Neighborhood(rows[0][0], borough, "cd", tuple(sorted({r[1] for r in rows})),
                         gettext("all of %(boards)s", boards=", ".join(sorted({r[2] for r in rows}))))
            for borough, rows in found.items()]


def find_neighborhoods(text: str | None, borough: str | None = None) -> list[Neighborhood]:
    """Every neighborhood with exactly this name, one per borough. Never raises
    for trouble with the city's list: the text is then searched as a street."""
    tokens = _tokens((text or "").split(",")[0])
    if not tokens or area_service.street_words(" ".join(tokens))[-1:][0] in _ROAD_WORDS:
        return []
    _, used = street_suggestions._borough_of(tokens)
    try:
        # Longest first, so "East New York" isn't "East" with a "New York" after it.
        for end in range(len(tokens), max(len(tokens) - used, 1) - 1, -1):
            key = _key(" ".join(tokens[:end]))
            for source in (_from_city_list, _from_community_boards):
                found = [n for n in source(key) if borough in (None, "", n.borough)]
                if found:
                    return sorted(found, key=lambda n: list(BOROUGHS).index(n.borough))
    except LookupUnavailable:
        logger.warning("Neighborhood list unavailable.")
    return []


# ---------------------------------------------------------------------------
# Lookups
# ---------------------------------------------------------------------------


def _fetch(where: str) -> list[dict]:
    """The tax lots matching `where`, added up per block (with a lot count,
    "n") so that a ZIP code of 20,000 lots is about 1,500 rows."""
    cached = _rows_cache.get(where)
    if cached is not None:
        return cached
    group = "borough,block,council,cd,zipcode,policeprct,schooldist,landuse,zonedist1"
    rows = area_service._get_json(area_service.PLUTO_URL, {
        "$select": f"{group},count(*) as n,sum(unitsres) as unitsres,avg(latitude) as latitude,avg(longitude) as longitude",
        "$where": where, "$group": group, "$order": "borough,block", "$limit": str(MAX_ROWS),
    })
    if not isinstance(rows, list):
        raise LookupUnavailable("Property data returned an unexpected shape.")
    _rows_cache.put(where, rows)
    return rows


def _districts(rows: list[dict]) -> dict[str, list[int]]:
    """districts_at for one point per block, in as many requests as that needs.

    A map that failed for part of the area is left out entirely: a list
    that silently misses a district is worse than "unavailable".
    """
    blocks = {}
    for row in rows:
        point = area_service._point(row)
        if point:
            blocks.setdefault((row.get("borough"), row.get("block")), {"latitude": point[0], "longitude": point[1]})
    size = area_service.DISTRICT_SAMPLE_POINTS
    points = area_service.sample_points(list(blocks.values()), size * MAX_BATCHES)
    if not points:
        return area_service.districts_at([])
    with ThreadPoolExecutor(MAX_BATCHES) as pool:
        batches = list(pool.map(area_service.districts_at, [points[i:i + size] for i in range(0, len(points), size)]))
    return {name: sorted({d for b in batches for d in b[name]}) if all(b[name] for b in batches) else []
            for name in area_service.DISTRICT_LAYERS}


def _report(kind: str, title: str, rows: list[dict], borough: str, zip_code=None, covers=None, client=None) -> AreaReport:
    # Parks and airports have codes of their own (226, 480) but no board.
    rows = [r if str(r.get("cd") or "")[1:].isdigit() and int(str(r["cd"])[1:]) <= 18 else {**r, "cd": None} for r in rows]
    return AreaReport(
        street="", borough=borough, zip_code=zip_code, cross_street=None, kind=kind, title=title, covers=covers,
        buildings=[], buildings_total=0, violations_available=False,
        **area_service.area_facts(rows, _districts(rows), client),
    )


def lookup_zip(zip_code: str, client=None) -> AreaReport:
    zip_code = area_service.clean_zip(zip_code)
    if not zip_code:
        raise InvalidArea(gettext("Enter a 5-digit NYC ZIP code."))
    rows = _fetch(f"zipcode='{zip_code}'")
    boroughs: Counter = Counter()
    for row in rows:
        boroughs[_BOROUGH_BY_CODE.get(row.get("borough"))] += area_service.lots_in(row)
    boroughs.pop(None, None)
    if not boroughs:
        raise ZipNotFound(zip_code)
    borough = boroughs.most_common(1)[0][0]
    return _report("zip", gettext("ZIP code %(zip)s, %(borough)s", zip=zip_code, borough=" / ".join(b for b, _ in boroughs.most_common())),
                   rows, borough, zip_code=zip_code, client=client)


def lookup_neighborhood(place: Neighborhood, zip_code: str | None = None, client=None) -> AreaReport:
    """Raises ZipNotOnStreet when `zip_code` isn't in the neighborhood."""
    rows = _fetch(f"{place.column} in (" + ",".join(f"'{c}'" for c in place.codes) + ")")
    if not rows:
        raise LookupUnavailable("No property records for a listed neighborhood.")
    if zip_code:
        rows = [r for r in rows if str(r.get("zipcode") or "") == zip_code]
        if not rows:
            raise area_service.ZipNotOnStreet(zip_code)
    return _report("neighborhood", f"{place.name}, {place.borough}", rows, place.borough,
                   zip_code=zip_code, covers=place.covers, client=client)


def borough_boards(borough: str) -> list[dict]:
    """The borough's community boards, in order. Empty if the directory is down."""
    prefix = BOROUGHS[borough][3]
    return [board for code, board in sorted(area_service.community_boards().items()) if code[0] == prefix]
