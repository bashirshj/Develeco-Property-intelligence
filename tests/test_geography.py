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
    ],
)
def test_canonical_area_trims_same_district_wrappers(
    area: str | None, district: str | None, expected: str | None
) -> None:
    assert canonical_area(area, district) == expected
