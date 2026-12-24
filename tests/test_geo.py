"""Synthetic Cello geolocation replies. No coordinates, devices or paid requests."""

import json

import pytest

from custom_components.cello.geo import resolve_geo

LOCATIONS = {
    7: ("עיר א", {5: "02 · מרכז", 0: "01 · חוף"}),
    8: ("עיר ב", {5: "01 · מרכז"}),
}
CENTER = {"city_id": 7, "city": "עיר א", "zone_id": 5, "zone": "02 · מרכז"}
COAST = {"city_id": 7, "city": "עיר א", "zone_id": 0, "zone": "01 · חוף"}
SECOND = {"city_id": 8, "city": "עיר ב", "zone_id": 5, "zone": "01 · מרכז"}


def reply(*pairs):
    return {
        "Status": 200,
        "Cities": [
            {
                "ID": city,
                "Name": "discard-me",
                "Code": "1",
                "Features": 0,
                "Zones": [
                    {
                        "ID": zone,
                        "Name": "discard-me",
                        "Code": None,
                        "ParkingType": 1,
                        "GroupID": 5,
                        "GeoLocation": "discard-me",
                        "TariffType": 1,
                    }
                ],
            }
            for city, zone in pairs
        ],
    }


def test_resolve_with_catalog_labels_and_no_raw_metadata():
    doc = reply((7, 5))
    doc["Extra"] = "discard-me"
    result = resolve_geo(doc, LOCATIONS)
    assert result["status"] == "matched"
    assert result["match"] == CENTER
    assert result["candidates"] == [CENTER]
    assert result["active_match"] is None
    assert "discard-me" not in json.dumps(result)


def test_group_choices_without_ranking_or_using_active_parking_as_a_tiebreaker():
    pairs = [(8, 5), (7, 5), (7, 0)]
    result = resolve_geo(reply(*pairs), LOCATIONS, active=(7, 5))
    assert result == resolve_geo(reply(*reversed(pairs)), LOCATIONS)
    assert result["status"] == "ambiguous"
    assert result["match"] is result["active_match"] is None
    assert result["candidates"] == [COAST, CENTER, SECOND]
    assert result["groups"] == [
        {
            "city_id": 7,
            "city": "עיר א",
            "zones": [{"zone_id": 0, "zone": "01 · חוף"}, {"zone_id": 5, "zone": "02 · מרכז"}],
        },
        {"city_id": 8, "city": "עיר ב", "zones": [{"zone_id": 5, "zone": "01 · מרכז"}]},
    ]


@pytest.mark.parametrize(
    "active, expected", [((7, 5), True), ((7, 0), False), ((8, 5), False), ((8, 0), None)]
)
def test_active_comparison_requires_both_ids(active, expected):
    result = resolve_geo(reply((7, 5)), LOCATIONS, active=active)
    assert result["match"] == CENTER
    assert result["active_match"] is expected


@pytest.mark.parametrize("other", [(7, 2), (9, 5), (7, False), ("", 5), (7, -1), (7, 0.0)])
def test_unknown_stale_or_bad_ids_cannot_eliminate_a_competing_candidate(other):
    result = resolve_geo(reply((7, 5), other), LOCATIONS, active=(7, 5))
    assert result["status"] == "unknown"
    assert result["match"] is result["active_match"] is None


def test_repeat_hits_with_different_geo_metadata_collapse_to_one_zone():
    doc = reply((7, 0), (7, 0))
    zones = doc["Cities"][1]["Zones"]
    zones.append({**zones[0], "GeoLocation": None, "GroupID": 2})
    result = resolve_geo(doc, LOCATIONS, active=(7, 0))
    assert result["status"] == "matched"
    assert result["match"] == COAST
    assert result["active_match"] is True
    assert result["candidates"] == [COAST]


def test_duplicate_and_second_zone_in_same_city_need_manual_selection():
    doc = reply((7, 5), (7, 0), (7, 5))
    doc["Cities"][0]["Zones"].extend(doc["Cities"].pop(1)["Zones"])
    result = resolve_geo(doc, LOCATIONS, active=(7, 0))
    assert result["status"] == "ambiguous"
    assert result["candidates"] == [COAST, CENTER]
    assert result["match"] is result["active_match"] is None


@pytest.mark.parametrize(
    "bad",
    [
        None,
        {},
        reply(),
        {"Cities": None},
        {"Cities": [None]},
        {"Cities": [{"ID": 8, "Zones": []}]},
        {"Cities": [{"ID": 8, "Zones": [{"Code": "05"}]}]},
        {"Cities": [{"ID": 8, "Zones": [False]}]},
        {**reply((7, 5)), "Status": 403},
        reply((7, "5")),
        reply((7, 2)),
        reply((7, 1)),
    ],
)
def test_never_infer_a_zone_from_sign_code_or_a_city_only_hit(bad):
    result = resolve_geo(bad, LOCATIONS, active=(7, 5))
    assert result == {
        "status": "unknown",
        "match": None,
        "active_match": None,
        "candidates": [],
        "groups": [],
    }


def test_incomplete_competing_city_prevents_false_positive():
    doc = reply((7, 5))
    doc["Cities"].append({"ID": 8, "Zones": []})
    assert resolve_geo(doc, LOCATIONS)["status"] == "unknown"
