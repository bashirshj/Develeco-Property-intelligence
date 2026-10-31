import pytest

from real_estate_crawler.geography import DISTRICTS, canonical_area, district_name


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Limassol", "Limassol"),
        ("limassol", "Limassol"),
        ("Lemesos", "Limassol"),
        ("Larnaka", "Larnaca"),
        ("Pafos", "Paphos"),
        ("Ammochostos", "Famagusta"),
        ("Keryneia", "Kyrenia"),
        ("Lefkosia", "Nicosia"),
        ("Limassol District", None),
        ("Unknown district", None),
        (None, None),
        ("", None),
    ],
)
def test_district_aliases_map_to_canonical_names(text: str | None, expected: str | None) -> None:
    assert district_name(text) == expected
    if expected is not None:
        assert expected in DISTRICTS


@pytest.mark.parametrize(
    ("area", "district", "expected"),
    [
        ("Limassol - Neapolis", "Limassol", "Neapolis"),
        ("Larnaka - Agios Nikolaos", "Larnaca", "Agios Nikolaos"),
        ("Paphos - Kato Paphos", "Paphos", "Kato Paphos"),
        ("Germasogeia, Limassol", "Limassol", "Germasogeia"),
        ("Palouriotissa, Nicosia (City)", "Nicosia", "Palouriotissa"),
        ("Ayia Fyla, Limassol (City)", "Limassol", "Agia Fyla"),
        ("Yermasoyia", "Limassol", "Germasogeia"),
        ("Limassol", "Limassol", None),
        # A locality naming another district is source-reported data, not a prefix to strip.
        ("Limassol — Ekali", "Paphos", "Limassol — Ekali"),
        ("Aradippou - Agios Fanourios", "Larnaca", "Aradippou - Agios Fanourios"),
        ("Agios Georgios, Agios Dometios", "Nicosia", "Agios Georgios, Agios Dometios"),
        ("Unverified place", None, "Unverified place"),
        ("  Ekali  ", None, "Ekali"),
        ("", "Limassol", None),
        (None, "Limassol", None),
        # Transliteration variants of one place must collapse to one selector entry.
        ("Makenzy", "Larnaca", "Mackenzie"),
        ("Mackenzie", "Larnaca", "Mackenzie"),
        ("Agia Thekla", "Famagusta", "Ayia Thekla"),
        ("Anafotida", "Larnaca", "Anafotia"),
        ("Perivolia", "Larnaca", "Pervolia"),
        ("Tsakilero", "Limassol", "Tsiakilero"),
        ("Agios Tychonas", "Limassol", "Agios Tychon"),
        ("Lakatamia", "Nicosia", "Lakatameia"),
        ("Pallouriotissa", "Nicosia", "Palouriotissa"),
        ("Chloraka", "Paphos", "Chlorakas"),
        ("Yeroskipou", "Paphos", "Geroskipou"),
        ("Poli Chrysochous", "Paphos", "Polis Chrysochous"),
        ("Polis", "Paphos", "Polis Chrysochous"),
        ("Stroumbi", "Paphos", "Stroumpi"),
        ("Lykabittos", "Nicosia", "Lykavitos"),
        ("Agia Trias, Limassol (City)", "Limassol", "Agia Triada"),
        ("Potami", "Nicosia", "Potamia"),
        ("Tombs of the Kings", "Paphos", "Tombs of the Kings"),
        ("Aradippou, Agios Fanourios", "Larnaca", "Aradippou - Agios Fanourios"),
        # Quarters some sources suffix with the town they sit in.
        ("Agios Antonios Limassol", "Limassol", "Agios Antonios"),
        ("Agios Ioannis Lemesou", "Limassol", "Agios Ioannis"),
        ("Agios Nicolaos Limassol", "Limassol", "Agios Nikolaos"),
        ("Agios Theodoros Lemesou", "Limassol", "Agios Theodoros"),
        ("Agios Theodoros Larnaca", "Larnaca", "Agios Theodoros"),
        # Similar-looking but genuinely distinct places stay separate.
        ("Kato Polemidia", "Limassol", "Kato Polemidia"),
        ("Pano Polemidia", "Limassol", "Pano Polemidia"),
        ("Empa", "Paphos", "Empa"),
        ("Lempa", "Paphos", "Lempa"),
    ],
)
def test_canonical_area_trims_same_district_wrappers(
    area: str | None, district: str | None, expected: str | None
) -> None:
    assert canonical_area(area, district) == expected
