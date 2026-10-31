import re
import unicodedata

DISTRICTS = {"Nicosia", "Limassol", "Larnaca", "Paphos", "Famagusta", "Kyrenia"}

# Transliterations seen in source locality strings; canonical English name on the right.
DISTRICT_ALIASES = {
    "nicosia": "Nicosia",
    "lefkosia": "Nicosia",
    "lefkosa": "Nicosia",
    "limassol": "Limassol",
    "limasol": "Limassol",
    "lemesos": "Limassol",
    "larnaca": "Larnaca",
    "larnaka": "Larnaca",
    "paphos": "Paphos",
    "pafos": "Paphos",
    "famagusta": "Famagusta",
    "ammochostos": "Famagusta",
    "kyrenia": "Kyrenia",
    "keryneia": "Kyrenia",
}

# Only spellings of the same quarter; distinct places are never collapsed.
QUARTER_ALIASES = {
    "yermasoyia": "Germasogeia",
    "germasogia": "Germasogeia",
    "germasogeia": "Germasogeia",
    "ayia fyla": "Agia Fyla",
    "agia fyla": "Agia Fyla",
    "ayia zoni": "Agia Zoni",
    "agia zoni": "Agia Zoni",
    "ayia napa": "Ayia Napa",
    "agia napa": "Ayia Napa",
    "agios athanasios": "Agios Athanasios",
    "agios tychon": "Agios Tychon",
    "kato paphos": "Kato Paphos",
    "kato pafos": "Kato Paphos",
    # Transliteration variants reported by different sources for the same place.
    "makenzy": "Mackenzie",
    "agia thekla": "Ayia Thekla",
    "anafotida": "Anafotia",
    "perivolia": "Pervolia",
    "aradippou, agios fanourios": "Aradippou - Agios Fanourios",
    "tsakilero": "Tsiakilero",
    "agios tychonas": "Agios Tychon",
    "lakatamia": "Lakatameia",
    "pallouriotissa": "Palouriotissa",
    "chloraka": "Chlorakas",
    "yeroskipou": "Geroskipou",
    "poli chrysochous": "Polis Chrysochous",
    "polis": "Polis Chrysochous",
    "stroumbi": "Stroumpi",
    "tombs of the kings": "Tombs of the Kings",
    "lykabittos": "Lykavitos",
    "agia trias": "Agia Triada",
    "potami": "Potamia",
    # Quarters that some sources suffix with the town or district they belong to.
    "agios antonios limassol": "Agios Antonios",
    "agios ioannis lemesou": "Agios Ioannis",
    "agios ioannis limassol": "Agios Ioannis",
    "agios nicolaos": "Agios Nikolaos",
    "agios nicolaos limassol": "Agios Nikolaos",
    "agios theodoros lemesou": "Agios Theodoros",
    "agios theodoros larnaca": "Agios Theodoros",
}

_SEPARATOR = re.compile(r"\s*[—–,]\s*|\s+-\s+")
_QUALIFIER = re.compile(r"\s*\([^)]*\)\s*$")


def normalized(text: str) -> str:
    """Casefolded, accent-free, whitespace-collapsed form used only for matching."""
    decomposed = unicodedata.normalize("NFKD", text)
    plain = "".join(char for char in decomposed if not unicodedata.combining(char))
    return " ".join(plain.casefold().split())


def district_name(text: str | None) -> str | None:
    if not isinstance(text, str):
        return None
    return DISTRICT_ALIASES.get(normalized(text))


def _is_district_segment(segment: str, district: str) -> bool:
    candidate = _QUALIFIER.sub("", segment)
    return district_name(candidate) == district


def canonical_area(text: str | None, district: str | None) -> str | None:
    """Trim a same-district prefix or suffix and canonicalize known quarter spellings.

    Segments naming a different district are preserved: the source said them, and the
    explicit region already decides the district.
    """
    if not isinstance(text, str):
        return None
    area = " ".join(text.split())
    if not area or district is None:
        return area or None
    segments = [segment.strip() for segment in _SEPARATOR.split(area) if segment.strip()]
    trimmed = list(segments)
    while len(trimmed) > 1 and _is_district_segment(trimmed[0], district):
        trimmed.pop(0)
    while len(trimmed) > 1 and _is_district_segment(trimmed[-1], district):
        trimmed.pop()
    if trimmed == segments:
        if _is_district_segment(area, district):
            return None
        return QUARTER_ALIASES.get(normalized(area), area)
    cleaned = " - ".join(trimmed) if trimmed else ""
    if not cleaned or _is_district_segment(cleaned, district):
        return None
    return QUARTER_ALIASES.get(normalized(cleaned), cleaned)
