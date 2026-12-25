"""Wellbeing derivation rules and defaults without a database (synthetic values only)."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from conftest import google_headers
from fastapi.testclient import TestClient

from health_assist.wellbeing import (activity, blood_pressure, common, heart_rate, reference, series, sleep, spo2,
                                     views, weight)
from health_assist.wellbeing.refresh import RefreshError, check_range, metrics_for

UTC = timezone.utc


def at(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


# ---- Offsets, keys, units --------------------------------------------------------------------

@pytest.mark.parametrize("text, minutes", [
    ("+0100", 60), ("+01:00", 60), ("-0530", -330), ("+05", 300), ("UTC+0200", 120), ("Z", 0), ("UTC", 0),
    ("+1400", 840), ("-14:00", -840), ("+1401", None), ("+1500", None), ("+2359", None), ("+0160", None),
    ("", None), (None, None), ("Europe/Berlin", None), ("+1", None), (60, None),
])
def test_one_offset_parser_iso_range(text, minutes):
    assert common.parse_offset(text) == minutes


def test_offset_fallback_uses_home_timezone():
    instant = at("2024-07-01T22:30:00")
    recorded = common.place(instant, "+0000", "Europe/Berlin")
    assert (recorded.day, recorded.offset_minutes, recorded.assumed) == (date(2024, 7, 1), 0, False)
    assumed = common.place(instant, None, "Europe/Berlin")  # summer: +02:00 -> next local day
    assert (assumed.day, assumed.offset_minutes, assumed.assumed) == (date(2024, 7, 2), 120, True)
    invalid = common.place(instant, "+2500", "Europe/Berlin")
    assert invalid.assumed and invalid.offset_minutes == 120
    winter = common.place(at("2024-01-10T23:30:00"), "bogus", "Europe/Berlin")
    assert (winter.day, winter.offset_minutes) == (date(2024, 1, 11), 60)
    assert common.place(instant, None, "Not/AZone").offset_minutes == 0  # unknown zone counts as UTC


def test_source_key_is_canonical_and_method_free():
    one = common.source_key("weight", device_code="d", source_code="s", ingest_source="huawei_health_export")
    two = common.source_key("weight", ingest_source="huawei_health_export", source_code="s", device_code="d")
    assert one == two and common.is_source_key(one)
    assert one != common.source_key("weight", device_code="d", source_code="s", ingest_source="manual_entry")
    assert common.digest({"b": 1, "a": [1, "x"]}) == common.digest({"a": [1, "x"], "b": 1})
    assert all(method not in common.canonical({"metric": "weight"}) for method in common.METHODS.values())


def test_unit_defaults():
    assert common.unit_basis("kg", "confirmed", "kg") == "source"
    assert common.unit_basis("lb", "confirmed", "kg") is None  # no imperial support
    assert common.unit_basis(None, "unverified", "kg") == "default"
    assert common.unit_basis("mmHg", "confirmed", "mmHg") == "source"


def test_mean_keeps_precision():
    assert common.mean([Decimal("70.4"), Decimal("70.6")]) == Decimal("70.5")
    assert str(common.mean([Decimal("80.1"), Decimal("80.2")])) == "80.15"
    assert str(common.mean([Decimal("80"), Decimal("81")])) == "80.5"
    assert str(common.mean([Decimal("1"), Decimal("2"), Decimal("2")])) == "1.67"


def test_midnight_split_is_proportional():
    pieces = common.split_at_midnight(at("2024-01-10T22:30:00"), at("2024-01-11T00:30:00"), Decimal("100"), 60)
    # local 23:30-00:00 (30 min) and 00:00-01:30 (90 min)
    assert [p["day"] for p in pieces] == [date(2024, 1, 10), date(2024, 1, 11)]
    assert [p["value"] for p in pieces] == [Decimal("25"), Decimal("75")]
    assert pieces[0]["end_at"] == at("2024-01-10T23:00:00") and all("split_at_midnight" in p["flags"] for p in pieces)
    single = common.split_at_midnight(at("2024-01-10T10:00:00"), at("2024-01-10T11:00:00"), Decimal("7"), 0)
    assert len(single) == 1 and single[0]["flags"] == [] and single[0]["value"] == Decimal("7")
    thirds = common.split_at_midnight(at("2024-01-10T23:00:00"), at("2024-01-12T01:00:00"), Decimal("10"), 0)
    assert len(thirds) == 3 and sum(p["value"] for p in thirds) == Decimal("10")


# ---- Sleep -----------------------------------------------------------------------------------

def _session(ident, start, end, tz="+0100", device="watch"):
    return {"id": ident, "metric": "sleep.session", "value_text": "recorded_sleep_session", "start_at": at(start),
            "end_at": at(end), "timezone_name": tz, "device_code": device, "source_code": "app",
            "ingest_source": "huawei_health_export"}


def _stage(ident, start, end, label, device="watch"):
    return {"id": ident, "metric": "sleep.stage", "value_text": f"PROFESSIONAL_SLEEP_{label}", "start_at": at(start),
            "end_at": at(end), "timezone_name": "+0100", "device_code": device, "source_code": "app",
            "ingest_source": "huawei_health_export"}


NIGHT = [
    _session(1, "2024-01-09T21:00:00", "2024-01-10T05:00:00"),
    _stage(10, "2024-01-09T21:00:00", "2024-01-09T23:00:00", "SHALLOW"),
    _stage(11, "2024-01-09T23:00:00", "2024-01-10T01:00:00", "DEEP"),
    _stage(12, "2024-01-10T01:00:00", "2024-01-10T02:00:00", "DREAM"),
    _stage(13, "2024-01-10T02:00:00", "2024-01-10T02:30:00", "WAKE"),
    _stage(14, "2024-01-10T02:30:00", "2024-01-10T05:00:00", "SHALLOW"),
    _stage(20, "2024-01-10T04:00:00", "2024-01-10T04:30:00", "DEEP"),  # later-recorded overlap
    _session(2, "2024-01-10T03:00:00", "2024-01-10T06:00:00"),  # overlaps session 1, less asleep
    _stage(21, "2024-01-10T05:00:00", "2024-01-10T06:00:00", "SHALLOW"),
    _session(3, "2024-01-10T13:00:00", "2024-01-10T14:00:00"),  # nap session
    _stage(30, "2024-01-10T13:00:00", "2024-01-10T14:00:00", "NOON"),
]


def test_sleep_overlap_keeps_most_asleep_session_and_later_stage_wins():
    result = sleep.derive(NIGHT, "UTC", date(2024, 1, 1), date(2024, 1, 31))
    [night] = result.rows
    assert night["day"] == date(2024, 1, 10)  # wake day under +01:00
    assert [s["ids"] for s in night["sessions"]] == [[1], [3]]  # session 2 dropped
    assert night["conflict_count"] == 2  # one dropped session + one resolved stage overlap
    assert set(night["flags"]) == {"overlap_resolved", "inputs_discarded"}  # sleep-v6: never "partial"
    assert night["main_session"] == 0 and night["stage_coverage"] == Decimal("100.0")
    assert (night["sleep_onset_at"], night["final_wake_at"]) == (at("2024-01-09T21:00:00"), at("2024-01-10T05:00:00"))
    hour = 3_600_000
    assert night["sleep_ms"] == int(7.5 * hour)  # deep 04:00-04:30 cut out of the light stage
    assert night["awake_ms"] == hour // 2 and night["nap_ms"] == hour  # nap never asleep
    assert night["session_ms"] == night["covered_ms"] == 9 * hour
    assert night["awakening_count"] == 1  # computed although inputs were discarded
    stages = [(i["stage"], i["start_at"].hour, i["start_at"].minute) for i in night["intervals"]]
    assert ("deep", 4, 0) in stages and ("light", 4, 30) in stages and ("light", 2, 30) in stages
    assert ("dream", 1, 0) in stages  # Dream stays dream (not REM) and counts as asleep
    resolved = [i for i in night["intervals"] if i["flags"]]
    assert {i["stage"] for i in resolved} == {"deep", "light"}


HOUR = 3_600_000


def _night(rows):
    [night] = sleep.derive(rows, "UTC", date(2024, 1, 1), date(2024, 1, 31)).rows
    return night


def test_sleep_onset_and_final_wake_of_the_main_session():
    session = _session(1, "2024-01-09T22:00:00", "2024-01-10T07:00:00")
    night = _night([session,
                    _stage(2, "2024-01-09T22:00:00", "2024-01-09T22:30:00", "WAKE"),  # in bed, not yet asleep
                    _stage(3, "2024-01-09T22:30:00", "2024-01-10T02:00:00", "SHALLOW"),
                    _stage(4, "2024-01-10T02:00:00", "2024-01-10T02:20:00", "WAKE"),  # wake period inside the night
                    _stage(5, "2024-01-10T02:20:00", "2024-01-10T05:30:00", "DEEP"),
                    _stage(6, "2024-01-10T05:30:00", "2024-01-10T06:30:00", "WAKE"),  # awake at the end: excluded
                    _stage(7, "2024-01-10T06:30:00", "2024-01-10T07:00:00", "NOON"),  # a nap label is never asleep
                    _session(8, "2024-01-10T13:00:00", "2024-01-10T13:40:00"),  # an afternoon nap session
                    _stage(9, "2024-01-10T13:00:00", "2024-01-10T13:40:00", "SHALLOW")])
    assert night["session_count"] == 2 and night["main_session"] == 0
    assert night["sleep_onset_at"] == at("2024-01-09T22:30:00")
    assert night["final_wake_at"] == at("2024-01-10T05:30:00")  # neither the awake time nor the nap session
    span = sleep.ms(night["sleep_onset_at"], night["final_wake_at"])
    assert span == 7 * HOUR and night["sleep_ms"] == span - HOUR // 3 + 40 * 60_000  # nap session asleep counts in the total
    assert night["utc_offset_minutes"] == 60 and night["stage_coverage"] == Decimal("100.0") and night["flags"] == []
    # the nap session is the main one when it holds the most asleep time
    nap_main = _night([_session(1, "2024-01-09T22:00:00", "2024-01-10T06:00:00"),
                       _stage(2, "2024-01-09T22:00:00", "2024-01-10T06:00:00", "WAKE"),
                       _session(3, "2024-01-10T13:00:00", "2024-01-10T14:00:00", tz="+0200"),
                       _stage(4, "2024-01-10T13:10:00", "2024-01-10T13:50:00", "SHALLOW")])
    assert nap_main["main_session"] == 1 and nap_main["utc_offset_minutes"] == 120
    assert (nap_main["sleep_onset_at"], nap_main["final_wake_at"]) == (at("2024-01-10T13:10:00"),
                                                                     at("2024-01-10T13:50:00"))


def test_sleep_without_asleep_stage_has_no_onset():
    night = _night([_session(1, "2024-01-09T22:00:00", "2024-01-10T06:00:00"),
                    _stage(2, "2024-01-09T22:00:00", "2024-01-10T02:00:00", "WAKE"),
                    _stage(3, "2024-01-10T02:00:00", "2024-01-10T06:00:00", "NOON")])
    assert night["sleep_ms"] is None and night["sleep_onset_at"] is None and night["final_wake_at"] is None
    assert night["stage_coverage"] == Decimal("100.0") and night["main_session"] == 0
    bare = _night([_session(1, "2024-01-09T22:00:00", "2024-01-10T06:00:00")])
    assert bare["sleep_onset_at"] is None and bare["stage_coverage"] == Decimal("0.0")
    assert bare["flags"] == ["low_coverage"]


@pytest.mark.parametrize("covered_until, coverage, low", [
    ("2024-01-10T04:24:00", "80.0", False),  # exactly 80 % of 8 h: not low
    ("2024-01-10T04:23:59", "79.9", True),  # truncated, never rounded up to 80.0
    ("2024-01-10T04:23:00", "79.7", True),
    ("2024-01-10T05:59:59", "99.9", False),  # 100.0 only when fully covered
    ("2024-01-10T06:00:00", "100.0", False),
])
def test_sleep_stage_coverage_threshold(covered_until, coverage, low):
    night = _night([_session(1, "2024-01-09T22:00:00", "2024-01-10T06:00:00"),
                    _stage(2, "2024-01-09T22:00:00", covered_until, "SHALLOW")])
    assert night["stage_coverage"] == Decimal(coverage)
    assert ("low_coverage" in night["flags"]) is low and "partial" not in night["flags"]
    assert sleep.stage_coverage(0, 0) == Decimal("0.0") and sleep.stage_coverage(10, 10) == Decimal("100.0")


def test_sleep_flags_discarded_inputs_and_coverage_of_the_main_session_only():
    session = _session(1, "2024-01-09T22:00:00", "2024-01-10T06:00:00")
    # unknown and nap time cover the session; they are their own values, not a flag
    clean = _night([session, _stage(2, "2024-01-09T22:00:00", "2024-01-10T03:00:00", "SHALLOW"),
                    _stage(3, "2024-01-10T03:00:00", "2024-01-10T04:00:00", "SOMETHING"),
                    _stage(4, "2024-01-10T04:00:00", "2024-01-10T05:45:00", "NOON")])
    assert clean["unknown_ms"] == HOUR and clean["nap_ms"] == HOUR + HOUR * 3 // 4
    assert clean["covered_ms"] == clean["session_ms"] - HOUR // 4 and clean["flags"] == []
    assert clean["stage_coverage"] == Decimal("96.8")
    # a stage sticking out of the session is discarded for the night
    outside = _night([session, _stage(2, "2024-01-09T22:00:00", "2024-01-10T06:00:00", "SHALLOW"),
                      _stage(3, "2024-01-10T05:50:00", "2024-01-10T06:20:00", "WAKE")])
    assert outside["flags"] == ["inputs_discarded"] and outside["final_wake_at"] == at("2024-01-10T06:00:00")
    # a stage with an invalid interval inside the session
    invalid = _night([session, _stage(2, "2024-01-09T22:00:00", "2024-01-10T06:00:00", "SHALLOW"),
                      _stage(3, "2024-01-10T02:00:00", "2024-01-10T02:00:00", "WAKE")])
    assert invalid["flags"] == ["inputs_discarded"]
    # a second session without stages does not lower the main session's coverage
    nap = _night([session, _stage(2, "2024-01-09T22:00:00", "2024-01-10T06:00:00", "SHALLOW"),
                  _session(5, "2024-01-10T13:00:00", "2024-01-10T14:00:00")])
    assert nap["session_count"] == 2 and nap["flags"] == [] and nap["stage_coverage"] == Decimal("100.0")


def test_sleep_timing_on_the_nights_clock_and_flag_reasons():
    row = {"sleep_onset_at": at("2024-01-09T22:30:00"), "final_wake_at": at("2024-01-10T05:45:00"),
           "utc_offset_minutes": 90, "stage_coverage": Decimal("72.5"), "flags": ["low_coverage", "offset_assumed"]}
    timed = sleep.with_timing(row)
    assert timed["sleep_onset_at"].isoformat() == "2024-01-10T00:00:00+01:30" and timed["sleep_onset_local"] == "00:00"
    assert timed["final_wake_local"] == "07:15" and timed["asleep_span_ms"] == 7 * HOUR + HOUR // 4
    assert timed["flag_reasons"]["low_coverage"] == "stages cover 72.5 % of the main session (below 80 %)"
    assert "home time zone" in timed["flag_reasons"]["offset_assumed"]
    empty = sleep.with_timing({"sleep_onset_at": None, "final_wake_at": None, "utc_offset_minutes": None, "flags": []})
    assert (empty["sleep_onset_local"], empty["asleep_span_ms"], empty["flag_reasons"]) == (None, None, {})
    bucket = sleep.flag_reasons({"recorded_days": 7, "low_coverage_days": 2, "inputs_discarded_days": 1,
                                 "min_stage_coverage": "61.0", "flags": ["low_coverage", "inputs_discarded"]})
    assert bucket["low_coverage"].endswith("on 2 of 7 nights (lowest 61.0 %)")
    assert bucket["inputs_discarded"].endswith("on 1 of 7 nights")
    assert set(sleep.FADED_FLAGS) == {"low_coverage", "inputs_discarded"} <= common.FLAGS


def test_sleep_offset_fallback_and_exclusions():
    rows = [_session(1, "2024-01-10T22:00:00", "2024-01-11T04:00:00", tz=None),
            _stage(2, "2024-01-10T22:00:00", "2024-01-11T04:00:00", "SHALLOW"),
            _session(3, "2024-01-01T00:00:00", "2024-01-02T01:00:00"),  # over 24 h
            {**_session(4, "2024-01-05T00:00:00", "2024-01-05T01:00:00"), "device_code": None}]
    result = sleep.derive(rows, "Asia/Tokyo", date(2024, 1, 1), date(2024, 1, 31))
    [night] = result.rows
    assert night["day"] == date(2024, 1, 11) and night["sessions"][0]["offset"] == 540
    assert night["sessions"][0]["assumed"] and "offset_assumed" in night["flags"]
    assert dict(result.excluded) == {"session_over_24h": 1, "missing_device_or_source": 1}


def test_sleep_midnight_session_belongs_to_wake_day_and_merges_boundaries():
    rows = [_session(1, "2024-01-10T22:00:00", "2024-01-11T06:00:00", tz="+0000"),
            _session(2, "2024-01-10T22:00:00", "2024-01-11T06:30:00", tz="+0000")]
    [night] = sleep.derive(rows, "UTC", date(2024, 1, 1), date(2024, 1, 31)).rows
    assert night["day"] == date(2024, 1, 11) and night["session_count"] == 1
    assert night["boundary_variant_count"] == 1 and night["sessions"][0]["end_at"] == at("2024-01-11T06:30:00")
    assert night["sleep_ms"] is None  # no asleep stage


def test_sleep_main_session_rule():
    sessions = [{"ordinal": 0, "asleep_ms": 100, "start_at": at("2024-01-10T00:00:00"), "end_at": at("2024-01-10T01:00:00")},
                {"ordinal": 1, "asleep_ms": 100, "start_at": at("2024-01-10T02:00:00"), "end_at": at("2024-01-10T04:00:00")},
                {"ordinal": 2, "asleep_ms": 50, "start_at": at("2024-01-10T05:00:00"), "end_at": at("2024-01-10T09:00:00")}]
    assert sleep.main_session(sessions) == 1 and sleep.main_session([]) is None


# ---- Weight ----------------------------------------------------------------------------------

def _weight(ident, when, value, unit="kg", status="confirmed", tz="+0100", device="scale", ingest="huawei_health_export",
            entered=None, day=None):
    return {"id": ident, "value_num": Decimal(value), "unit": unit, "raw_unit": unit, "unit_status": status,
            "start_at": at(when) if when else None, "timezone_name": tz, "collection_date": day,
            "device_code": device, "source_code": "app", "ingest_source": ingest, "source_type": "weight",
            "entered_at": at(entered) if entered else None}


def test_weight_tie_mean_latest_wins_and_unit_defaults():
    rows = [_weight(1, "2024-01-10T06:00:00", "70.0"),
            _weight(2, "2024-01-10T18:00:00", "70.4"), _weight(3, "2024-01-10T18:00:00", "70.6"),
            _weight(4, "2024-01-11T06:00:00", "71.0", unit=None, status="unverified"),
            _weight(5, "2024-01-11T07:00:00", "155", unit="lb"),
            _weight(6, "2024-01-12T06:00:00", "71.2"), _weight(7, "2024-01-12T06:00:00", "71.2")]
    result = weight.derive(rows, "UTC", date(2024, 1, 1), date(2024, 1, 31))
    days = {row["day"]: row for row in result.rows}
    tied = days[date(2024, 1, 10)]
    assert tied["value_num"] == Decimal("70.5") and tied["observation_id"] is None and tied["flags"] == ["tie_averaged"]
    assert tied["sample_count"] == 3 and len(tied["samples"]) == 3
    defaulted = days[date(2024, 1, 11)]
    assert (defaulted["value_num"], defaulted["unit"], defaulted["unit_basis"]) == (Decimal("71.0"), "kg", "default")
    same = days[date(2024, 1, 12)]
    assert same["observation_id"] == 6 and same["flags"] == []  # equal values: no tie, lowest id
    assert result.excluded["unit_not_kg"] == 1


def test_weight_manual_entries_are_their_own_series_latest_entry_wins():
    rows = [_weight(1, "2024-01-10T06:00:00", "70.0"),
            _weight(2, None, "69.0", device="manual", ingest="manual_entry", day=date(2024, 1, 10),
                    entered="2024-01-15T10:00:00"),
            _weight(3, None, "69.5", device="manual", ingest="manual_entry", day=date(2024, 1, 10),
                    entered="2024-01-15T11:00:00")]
    rows[1]["source_code"] = rows[2]["source_code"] = "manual"
    result = weight.derive(rows, "UTC", date(2024, 1, 1), date(2024, 1, 31))
    assert len({row["source_key"] for row in result.rows}) == 2
    manual = next(row for row in result.rows if row["ingest_source"] == "manual_entry")
    assert (manual["day"], manual["value_num"], manual["observation_id"]) == (date(2024, 1, 10), Decimal("69.5"), 3)


# ---- Blood pressure ----------------------------------------------------------------------------

@pytest.mark.parametrize("systolic, diastolic, category, low", [
    (180, 120, "Stage 2", False),  # exactly 180/120: not a crisis (> only)
    (181, 80, "Severe", False), (120, 121, "Severe", False), (179, 119, "Stage 2", False),
    (140, 70, "Stage 2", False), (110, 90, "Stage 2", False), (139, 89, "Stage 1", False), (125, 80, "Stage 1", False),
    (130, 70, "Stage 1", False), (120, 79, "Elevated", False), (119, 79, "Normal", False), (89, 70, "Normal", True),
    (100, 59, "Normal", True),
])
def test_bp_thresholds(systolic, diastolic, category, low):
    result = reference.classify_bp(systolic, diastolic, date(1980, 1, 1), date(2024, 1, 10))
    assert (result["category"], result["low"], result["unavailable"]) == (category, low, None)


def test_bp_needs_adult_birth_date():
    assert reference.classify_bp(150, 95, None, date(2024, 1, 1))["unavailable"] == "birth_date_required"
    assert reference.classify_bp(150, 95, date(2010, 1, 1), date(2024, 1, 1))["category"] is None
    assert reference.classify_bp(150, 95, date(2006, 1, 1), date(2024, 1, 1))["category"] == "Stage 2"


def _band(bands, value):
    for band in bands:
        above = value > band["lower"] or (band["lower_inclusive"] and value == band["lower"])
        below = band["upper"] is None or value < band["upper"] or (band["upper_inclusive"] and value == band["upper"])
        if above and below:
            return band["category"]
    raise AssertionError(value)


def test_bp_bands_and_classifier_share_one_table():
    bands = reference.bp_bands()
    for systolic in range(91, 260):  # a diastolic of 60 never decides
        expected = reference.classify_bp(systolic, 60, date(1980, 1, 1), date(2024, 1, 1))["category"]
        assert _band(bands["systolic"], systolic) == expected, systolic
    for diastolic in range(61, 200):  # a systolic of 100 never decides
        expected = reference.classify_bp(100, diastolic, date(1980, 1, 1), date(2024, 1, 1))["category"]
        assert _band(bands["diastolic"], diastolic) == expected, diastolic
    assert _band(bands["systolic"], 180) == "Stage 2" and _band(bands["diastolic"], 120) == "Stage 2"
    assert _band(bands["systolic"], 80) == "Low"


def _bp(ident, metric, value, record, when="2024-01-10T07:00:00", tz="+0100", status="confirmed", unit="mmHg"):
    return {"id": ident, "metric": metric, "value_num": Decimal(value), "unit": unit, "raw_unit": unit,
            "unit_status": status, "origin": "device", "start_at": at(when), "timezone_name": tz,
            "collection_date": None, "device_code": "cuff", "source_code": "app", "ingest_source": "huawei_health_export",
            "semantic_key": f"{ident:064x}", "record_id": record, "record_hash": f"{record:064x}", "type_code": "bp"}


def test_bp_same_record_pairing_and_stable_pair_key():
    rows = [_bp(1, "blood_pressure.systolic", "180", 100), _bp(2, "blood_pressure.diastolic", "120", 100),
            _bp(3, "ecg.mean_heart_rate", "70", 100, unit="bpm"),
            _bp(4, "blood_pressure.systolic", "130", 101, tz=None, status="unverified", unit=None),
            _bp(5, "blood_pressure.diastolic", "85", 101, tz=None, status="unverified", unit=None),
            _bp(6, "blood_pressure.systolic", "120", 102), _bp(7, "blood_pressure.diastolic", "80", 103)]  # split
    result = blood_pressure.derive(rows, "UTC", date(2024, 1, 1), date(2024, 1, 31))
    assert len(result.rows) == 2 and result.excluded == {"unpaired_or_invalid": 2}
    first, second = result.rows
    assert (first["systolic"], first["pulse_value"], first["pulse_basis"]) == (Decimal("180"), Decimal("70"), "source")
    assert second["systolic_basis"] == second["diastolic_basis"] == "default" and second["offset_assumed"]
    renumbered = [{**row, "id": row["id"] + 1000, "record_id": row["record_id"]} for row in rows]
    again = blood_pressure.derive(renumbered, "UTC", date(2024, 1, 1), date(2024, 1, 31))
    assert [r["pair_key"] for r in again.rows] == [r["pair_key"] for r in result.rows]  # ids do not matter


def _synced_bp(ident, metric, value, when="2024-01-10T07:00:00", **changes):
    """One Apple Health sample: its own record, no offset."""
    return {**_bp(ident, f"blood_pressure.{metric}", value, 500 + ident, when, tz=None),
            "ingest_source": "apple_health_sync", "device_code": "Apple Health", "end_at": at(when),
            "type_code": f"HK-{metric}", **changes}


def _derive_bp(*rows):
    return blood_pressure.derive(list(rows), "UTC", date(2024, 1, 1), date(2024, 1, 31))


def test_bp_synced_samples_pair_by_time():
    later = "2024-01-10T07:05:00"
    result = _derive_bp(_synced_bp(1, "systolic", "128"), _synced_bp(2, "diastolic", "82"),
                        _synced_bp(3, "diastolic", "79", later), _synced_bp(4, "systolic", "121", later))
    assert [(r["systolic"], r["diastolic"]) for r in result.rows] == [(Decimal("128"), Decimal("82")),
                                                                      (Decimal("121"), Decimal("79"))]
    assert all(r["flags"] == ["offset_assumed", "paired_by_time"] and r["pulse_id"] is None for r in result.rows)
    assert result.rows[0]["source_type"] == "HK-diastolic,HK-systolic" and not result.excluded
    assert len({r["pair_key"] for r in result.rows}) == 2


@pytest.mark.parametrize("change", [
    {"source_code": "other.app"}, {"device_code": "Apple Health/Watch"}, {"start_at": at("2024-01-10T07:00:01")},
    {"end_at": at("2024-01-10T07:01:00")}, {"value_num": Decimal("128")}, {"unit": "kPa"},
    {"ingest_source": "huawei_health_export"}])
def test_bp_time_pairing_needs_the_same_reading(change):
    result = _derive_bp(_synced_bp(1, "systolic", "128"), _synced_bp(2, "diastolic", "82", **change))
    assert result.rows == [] and result.excluded == {"unpaired_or_invalid": 2}


def test_bp_ambiguous_or_exported_samples_are_not_paired_by_time():
    result = _derive_bp(_synced_bp(1, "systolic", "128"), _synced_bp(2, "diastolic", "82"), _synced_bp(3, "diastolic", "80"))
    assert result.rows == [] and result.excluded == {"unpaired_or_invalid": 3}


# ---- Heart rate and SpO2 ---------------------------------------------------------------------

def _sample(ident, when, value, metric="heart_rate.dynamic", unit="bpm", tz="+0100"):
    return {"id": ident, "metric": metric, "value_num": Decimal(value), "unit": unit, "raw_unit": unit,
            "unit_status": "confirmed", "start_at": at(when), "timezone_name": tz, "collection_date": None,
            "device_code": "watch", "source_code": "app", "ingest_source": "huawei_health_export"}


def test_heart_rate_duplicates_ties_and_resting():
    rows = [_sample(1, "2024-01-10T10:00:00", "60"), _sample(2, "2024-01-10T10:01:00", "62"),
            _sample(3, "2024-01-10T10:01:00", "62"), _sample(4, "2024-01-10T10:02:00", "70"),
            _sample(5, "2024-01-10T10:02:00", "75"), _sample(6, "2024-01-10T23:30:00", "50", tz=None),
            _sample(7, "2024-01-10T06:00:00", "55", metric="heart_rate.resting"),
            _sample(8, "2024-01-10T07:00:00", "54", metric="heart_rate.resting")]
    result = heart_rate.derive(rows, "Europe/Berlin", date(2024, 1, 1), date(2024, 1, 31))
    samples = {row["day"]: row for row in result.rows if row["kind"] == "samples"}
    day = samples[date(2024, 1, 10)]
    assert (day["minimum"], day["maximum"], day["value_sum"], day["sample_count"]) == (60, 75, 197, 3)
    assert day["excluded_count"] == 2 and day["flags"] == ["tie_resolved"]
    assert [s["observation_id"] for s in day["samples"]] == [1, 2, 5]
    assumed = samples[date(2024, 1, 11)]  # 23:30Z in Berlin winter = 00:30 next day
    assert assumed["flags"] == ["offset_assumed"] and assumed["samples"][0]["assumed"]
    [resting] = [row for row in result.rows if row["kind"] == "resting"]
    assert (resting["value_num"], resting["observation_id"], resting["sample_count"]) == (Decimal("54"), 8, 2)


def test_spo2_range_and_unit():
    rows = [_sample(1, "2024-01-10T10:00:00", "97", metric="oxygen_saturation", unit="%"),
            _sample(2, "2024-01-10T10:05:00", "101", metric="oxygen_saturation", unit="%"),
            _sample(3, "2024-01-10T10:06:00", "0.97", metric="oxygen_saturation", unit="ratio")]
    result = spo2.derive(rows, "UTC", date(2024, 1, 1), date(2024, 1, 31))
    [day] = result.rows
    assert day["sample_count"] == 1 and day["unit"] == "%"
    assert result.excluded == {"invalid_value": 1, "unit_not_%": 1}


# ---- BMI ------------------------------------------------------------------------------------

def test_bmi_and_adult_category():
    assert reference.bmi(Decimal("70.5"), Decimal("170")) == Decimal("24.4")
    assert reference.bmi(70, None) is None
    birth = date(2004, 3, 1)
    assert reference.bmi_category(70, 170, birth, date(2024, 2, 29)) is None  # 19 years old
    assert reference.bmi_category(70, 170, birth, date(2024, 3, 1)) == "Healthy weight"
    assert reference.bmi_category(Decimal("53.4"), 170, birth, date(2024, 3, 1)) == "Underweight"
    assert reference.bmi_category(Decimal("86.6"), 170, birth, date(2024, 3, 1)) == "Overweight"
    assert reference.bmi_category(Decimal("86.7"), 170, birth, date(2024, 3, 1)) == "Obesity"  # 30.0
    assert reference.bmi_category(Decimal("86.7"), 170, None, date(2024, 3, 1)) is None
    facts = weight.bmi_facts(Decimal("70"), date(2024, 3, 1),
                             {"height": {"height_cm": Decimal("170"), "effective_date": date(2020, 1, 1)},
                              "birth_date": None})
    assert facts["bmi"] == Decimal("24.2") and facts["bmi_unavailable"] == "category_needs_birth_date"
    assert weight.bmi_facts(Decimal("70"), date(2024, 3, 1), {"height": None, "birth_date": None})["bmi_unavailable"] \
        == "height_required"


# ---- Series helpers, auto source, views ----------------------------------------------------------

def test_series_range_rules():
    assert series.bucket_count(date(2024, 1, 1), date(2025, 1, 1), "day") == 366
    assert series.bucket_count(date(2024, 1, 3), date(2024, 1, 10), "week") == 2
    assert series.bucket_count(date(2015, 1, 1), date(2025, 1, 1), "month") == 120
    with pytest.raises(series.RangeError):
        series.check_range(date(2024, 1, 1), date(2024, 1, 1))
    with pytest.raises(series.RangeError):
        series.check_range(date(2014, 1, 1), date(2025, 1, 1), "day")  # > 400 buckets
    with pytest.raises(series.RangeError):
        series.check_source("not-a-key")
    assert series.check_source("auto") == "auto"


def test_auto_source_selection_rule():
    one = [{"source_key": "a" * 64}]
    two = one + [{"source_key": "b" * 64}]
    assert series.select_source(None, one) == "a" * 64
    assert series.select_source(None, two) == series.AUTO
    assert series.select_source("b" * 64, two) == "b" * 64
    assert series.select_source(None, []) is None
    sql = weight.SERIES.series_sql("week", auto=True)
    assert "DISTINCT ON (t.day)" in sql and "sum(t.sample_count) DESC" in sql and "t.source_key" in sql


def test_view_windows():
    anchor = date(2024, 5, 15)  # a Wednesday
    assert views.window_bounds("day", anchor) == (anchor, date(2024, 5, 16))
    assert views.window_bounds("week", anchor) == (date(2024, 5, 13), date(2024, 5, 20))
    assert views.window_bounds("month", anchor) == (date(2024, 5, 1), date(2024, 6, 1))
    assert views.window_bounds("year", anchor) == (date(2024, 1, 1), date(2025, 1, 1))
    assert views.window_bounds("3y", anchor) == (date(2022, 1, 1), date(2025, 1, 1))
    assert views.window_bounds("10y", anchor) == (date(2015, 1, 1), date(2025, 1, 1))
    assert views.previous_bounds("month", date(2024, 5, 1), date(2024, 6, 1)) == (date(2024, 4, 1), date(2024, 5, 1))


def test_hourly_complete_rule():
    day_start = at("2024-01-09T23:00:00")  # local 00:00 at +01:00
    hours = [{"bucket_start": day_start + timedelta(hours=h), "end_at": day_start + timedelta(hours=h + 1),
              "utc_offset_minutes": 60, "flags": ["partial"]} for h in range(24)]
    assert activity.hourly_status(hours, False)["hourly_complete"]  # partial flags do not matter
    assert not activity.hourly_status(hours[:-1], False)["hourly_complete"]
    assert not activity.hourly_status(hours[:5] + hours[6:], False)["hourly_complete"]  # gap
    assert not activity.hourly_status(hours, True)["hourly_complete"]


def test_workout_samples_from_epoch_ms_pairs():
    start = at("2024-01-10T09:00:00")
    ms = 1704877200000
    samples, excluded = activity.workout_samples(
        [[ms, 120], [ms + 1500, 121.5], [ms + 60000.0, 130], [ms - 2000, 99], [ms, 1001], [ms, None], [True, 80],
         [ms, float("nan")], "t=0;hr=1", [ms, 100, 1]], start)
    assert samples == [{"t": 0, "bpm": 120}, {"t": 1.5, "bpm": 121.5}, {"t": 60.0, "bpm": 130}, {"t": -2, "bpm": 99}]
    assert excluded == 6
    assert activity.workout_samples([], start) == ([], 0)


def test_refresh_request_validation():
    assert metrics_for("all") == common.REFRESH_METRICS and metrics_for("spo2") == ("spo2",)
    with pytest.raises(RefreshError):
        metrics_for("steps")
    with pytest.raises(RefreshError):
        check_range(date(2024, 1, 2), None)
    with pytest.raises(RefreshError):
        check_range(date(2024, 1, 2), date(2024, 1, 1))
    assert check_range(None, None) == (None, None)
    assert set(common.METHODS.values()) == {"sleep-v7", "weight-v5", "bp-v3", "heart-rate-v2", "spo2-v1"}


def test_flag_vocabulary_matches_the_newest_schema_definition():
    import re

    from conftest import ROOT
    texts = [path.read_text() for path in sorted((ROOT / "src" / "db" / "schema").glob("*.sql"))]
    newest = [text for text in texts if "FUNCTION wellbeing.valid_flags" in text][-1]
    body = newest[newest.index("FUNCTION wellbeing.valid_flags"):]
    body = body[body.index("ARRAY["):body.index("]::TEXT[]")]
    assert set(re.findall(r"'([a-z_]+)'", body)) == common.FLAGS


def test_wellbeing_routes_without_database(settings):
    from conftest import FakePrincipals
    from health_assist.web import create_app
    from health_assist.web.principals import Principal
    principals = FakePrincipals({"reader@example.com": Principal("reader", "alex"),
                                 "user@example.com": Principal("user", "alex")})
    with TestClient(create_app(settings, principals=principals)) as client:
        reader = google_headers("reader@example.com")
        user = google_headers("user@example.com")
        response = client.post("/api/wellbeing/body/measurements", headers=reader,
                               json={"measurement": "body_weight", "day": "2024-01-01", "value": "70"})
        assert response.status_code == 403 and response.json()["error"] == "forbidden"
        response = client.post("/api/wellbeing/body/measurements", headers=user,
                               json={"measurement": "height", "day": "2024-01-01", "value": "70"})
        assert response.status_code == 422
        response = client.get("/api/wellbeing/sleep/series?start=2024-01-01&end=2024-02-01&source=xyz", headers=reader)
        assert response.status_code == 422
        response = client.get("/api/wellbeing/weight/view?window=fortnight&anchor=2024-01-01", headers=reader)
        assert response.status_code == 422
        response = client.get("/api/wellbeing/sleep/series?start=2024-01-01&end=2024-02-01", headers=reader)
        assert response.status_code == 503  # database down
