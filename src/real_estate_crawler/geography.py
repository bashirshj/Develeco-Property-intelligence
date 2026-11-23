import re
import unicodedata
from typing import Annotated, Literal, Self

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    PrivateAttr,
    StringConstraints,
    model_validator,
)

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


PlaceKind = Literal["city", "area", "neighbourhood"]

_MarketText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
_MarketPlaceId = Annotated[
    str,
    StringConstraints(min_length=1, max_length=128, pattern=r"^[a-z0-9]+(?:[:-][a-z0-9]+)*$"),
]
_MarketSourceId = Annotated[
    str, StringConstraints(min_length=1, max_length=63, pattern=r"^[a-z0-9][a-z0-9-]*$")
]


def _market_district(value: str) -> str:
    if value not in DISTRICTS:
        raise ValueError("Market district must be one of DISTRICTS")
    return value


_MarketDistrict = Annotated[str, AfterValidator(_market_district)]


class MarketPlace(BaseModel):
    """A cited, reviewed market grouping, not an official boundary or municipality."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: _MarketPlaceId
    name: _MarketText
    kind: PlaceKind
    district: _MarketDistrict
    parent_id: _MarketPlaceId | None = None
    source_reference: _MarketText


class MarketAlias(BaseModel):
    """A cited raw locality crosswalk; None source_id explicitly covers all sources."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    district: _MarketDistrict
    locality: _MarketText
    source_id: _MarketSourceId | None = None
    place_id: _MarketPlaceId
    source_reference: _MarketText


class MarketGeography(BaseModel):
    """Reviewed labels do not establish official boundaries or exact property positions."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    version: _MarketText
    reviewed_by: _MarketText
    reviewed_at: AwareDatetime
    places: tuple[MarketPlace, ...]
    aliases: tuple[MarketAlias, ...]

    _places_by_id: dict[str, MarketPlace] = PrivateAttr(default_factory=dict)
    _aliases_by_key: dict[tuple[str, str, str | None], MarketAlias] = PrivateAttr(
        default_factory=dict
    )

    @model_validator(mode="after")
    def validate_hierarchy(self) -> Self:
        places: dict[str, MarketPlace] = {}
        for place in self.places:
            if place.id in places:
                raise ValueError(f"Duplicate market place ID: {place.id}")
            places[place.id] = place

        for place in self.places:
            if place.parent_id is not None:
                parent = places.get(place.parent_id)
                if parent is None:
                    raise ValueError(f"Missing parent for market place: {place.id}")
                if parent.district != place.district:
                    raise ValueError(f"Cross-district parent for market place: {place.id}")

        checked: set[str] = set()
        for place in self.places:
            path: set[str] = set()
            current: str | None = place.id
            while current is not None and current not in checked:
                if current in path:
                    raise ValueError(f"Parent cycle in market geography: {current}")
                path.add(current)
                current = places[current].parent_id
            checked.update(path)

        for place in self.places:
            parent = places[place.parent_id] if place.parent_id is not None else None
            if place.kind == "city" and parent is not None:
                raise ValueError(f"Market city must have no parent: {place.id}")
            if place.kind == "area" and parent is not None and parent.kind != "city":
                raise ValueError(f"Market area parent must be a city: {place.id}")
            if place.kind == "neighbourhood" and (
                parent is None or parent.kind not in {"city", "area"}
            ):
                raise ValueError(f"Market neighbourhood needs an area or city parent: {place.id}")

        aliases: dict[tuple[str, str, str | None], MarketAlias] = {}
        for alias in self.aliases:
            target = places.get(alias.place_id)
            if target is None:
                raise ValueError(f"Missing alias market place: {alias.place_id}")
            if target.district != alias.district:
                raise ValueError(f"Cross-district alias for market place: {alias.place_id}")
            key = (normalized(alias.district), normalized(alias.locality), alias.source_id)
            if key in aliases:
                raise ValueError(f"Duplicate normalized market alias: {alias.locality}")
            aliases[key] = alias

        for (district, locality, source_id), alias in aliases.items():
            global_alias = aliases.get((district, locality, None))
            if (
                source_id is not None
                and global_alias is not None
                and alias.place_id != global_alias.place_id
            ):
                raise ValueError(f"Conflicting global and source-specific alias: {alias.locality}")

        self._places_by_id = places
        self._aliases_by_key = aliases
        return self

    def _matched_alias(
        self, *, district: str | None, locality: str | None, source_id: str
    ) -> MarketAlias | None:
        if (
            not isinstance(district, str)
            or not isinstance(locality, str)
            or not isinstance(source_id, str)
            or not source_id.strip()
        ):
            return None
        district_key, locality_key = normalized(district), normalized(locality)
        if not district_key or not locality_key:
            return None
        return self._aliases_by_key.get(
            (district_key, locality_key, source_id)
        ) or self._aliases_by_key.get((district_key, locality_key, None))

    def resolve(
        self, *, district: str | None, locality: str | None, source_id: str
    ) -> dict[PlaceKind, MarketPlace]:
        """Return only the matched place and its explicitly reviewed ancestors."""
        alias = self._matched_alias(district=district, locality=locality, source_id=source_id)
        if alias is None:
            return {}
        lineage: dict[PlaceKind, MarketPlace] = {}
        place = self._places_by_id[alias.place_id]
        while True:
            lineage[place.kind] = place
            if place.parent_id is None:
                return lineage
            place = self._places_by_id[place.parent_id]

    def assignment_reference(
        self, *, district: str | None, locality: str | None, source_id: str
    ) -> str | None:
        """Return the matched crosswalk citation, not the place's own citation."""
        alias = self._matched_alias(district=district, locality=locality, source_id=source_id)
        return alias.source_reference if alias is not None else None
