import json
import sys
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path

import openpyxl

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.monthly_scrape import (
    EXIT_OK,
    EXIT_PARTIAL,
    EXIT_TIME_BUDGET,
    EXIT_UNREACHABLE,
    YearState,
    advance_done_through,
    exit_code,
    extend_year,
    first_existing_ahead,
    group_by_prefix,
    health_check,
    load_state,
    mark_month,
    save_state,
    select_revisions,
    stalled,
    years_to_extend,
)
from src.doc_scraper.orchestrator import RunStats


def _dense(low, high):
    def probe(tail):
        return low <= tail <= high and tail % 10 == 1

    return probe


def _write_workbook(path, records, errors=()):
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = "Records"
    sheet.append(["Query ID", "Doc Number", "Entity Name", "Validity"])
    for doc, validity in records:
        sheet.append([doc, doc, "EMPRESA FICTICIA", validity])
    error_sheet = workbook.create_sheet("Errors")
    error_sheet.append(["Query ID", "Error", "Category"])
    for qid, category in errors:
        error_sheet.append([qid, "mensagem", category])
    workbook.save(path)


def test_state_seeded_from_ranges_as_fully_scraped(tmp_path):
    ranges = tmp_path / "year_ranges.json"
    ranges.write_text(
        json.dumps({"2024": [11, 296061], "2025": [31, 273901], "2019": None})
    )
    state = load_state(tmp_path / "state.json", ranges)
    assert state == {
        2024: YearState(11, 296061, 296061),
        2025: YearState(31, 273901, 273901),
    }


def test_state_round_trip(tmp_path):
    path = tmp_path / "sub" / "state.json"
    state = {2026: YearState(11, 2001, 1500)}
    save_state(path, state)
    assert load_state(path, tmp_path / "missing.json") == state
    # A state file written before the month fields existed keeps its shape.
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "2026": {"low": 11, "high": 2001, "done_through": 1500}
    }


def test_state_round_trip_with_month_fields(tmp_path):
    path = tmp_path / "state.json"
    state = {2026: YearState(11, 2001, 1500, month="2026-12", month_start_high=1801)}
    save_state(path, state)
    assert load_state(path, tmp_path / "missing.json") == state


def test_years_to_extend_are_previous_and_current():
    assert years_to_extend(date(2026, 11, 1)) == [2025, 2026]
    assert years_to_extend(date(2026, 11, 1), (2020, 2021, 2026)) == [2025, 2026]


def test_all_years_adds_every_known_year():
    assert years_to_extend(date(2026, 11, 1), (2021, 2020, 2026), all_years=True) == [
        2020,
        2021,
        2025,
        2026,
    ]


def test_extend_known_year_only_grows_high():
    current = YearState(low=31, high=2001, done_through=2001)
    assert extend_year(
        _dense(31, 3051), current, max_tail=10_000, gap_tolerance=2
    ) == YearState(31, 3051, 2001)


def test_extend_known_year_without_new_ids_keeps_range():
    current = YearState(low=31, high=2001, done_through=2001)
    assert (
        extend_year(_dense(31, 2001), current, max_tail=10_000, gap_tolerance=2)
        == current
    )


def _blocks(*blocks):
    def probe(tail):
        return tail % 10 == 1 and any(low <= tail <= high for low, high in blocks)

    return probe


def test_extend_known_year_jumps_a_run_of_missing_ids():
    # 2011..2091 are missing: more than gap_tolerance in a row, but not the end.
    current = YearState(low=31, high=2001, done_through=2001)
    assert extend_year(
        _blocks((31, 2001), (2101, 3051)), current, max_tail=10_000, gap_tolerance=2
    ) == YearState(31, 3051, 2001)


def test_extend_known_year_jumps_several_runs_of_missing_ids():
    current = YearState(low=31, high=2001, done_through=2001)
    probe = _blocks((31, 2001), (2101, 2501), (2601, 3051))
    assert extend_year(
        probe, current, max_tail=10_000, gap_tolerance=2
    ) == YearState(31, 3051, 2001)


def test_extend_does_not_look_past_the_lookahead():
    current = YearState(low=31, high=2001, done_through=2001)
    probe = _blocks((31, 2001), (9001, 9501))
    assert (
        extend_year(probe, current, max_tail=20_000, gap_tolerance=2, lookahead=1_000)
        == current
    )


def test_new_year_with_a_run_of_missing_ids_is_discovered_whole():
    assert extend_year(
        _blocks((101, 2001), (2101, 5001)), None, max_tail=10_000, gap_tolerance=2
    ) == YearState(101, 5001, 100)


def test_lookahead_probes_few_windows_above_high():
    probed = []

    def probe(tail):
        probed.append(tail)
        return False

    assert (
        first_existing_ahead(
            probe, 224051, lookahead=50_000, gap_tolerance=5, max_tail=1_000_000
        )
        is None
    )
    assert probed[:6] == [224121, 224131, 224141, 224151, 224161, 224171]
    assert len(probed) == 60
    assert all(tail % 10 == 1 for tail in probed)
    assert max(probed) <= 224051 + 50_000


def test_lookahead_stops_at_max_tail():
    assert (
        first_existing_ahead(
            lambda tail: tail > 1_000, 901, lookahead=50_000, gap_tolerance=2, max_tail=1_000
        )
        is None
    )


def test_ambiguous_probe_while_looking_ahead_keeps_known_range():
    current = YearState(low=31, high=2001, done_through=2001)

    def flaky(tail):
        if tail > 2031:  # past the window find_range checks right above high
            return None
        return 31 <= tail <= 2001 and tail % 10 == 1

    assert extend_year(flaky, current, max_tail=1_000_000, gap_tolerance=2) == current


def test_month_start_high_is_kept_for_the_whole_month():
    known = YearState(11, 2001, 2001)
    first = mark_month(known, known, "2026-12")
    assert first == YearState(11, 2001, 2001, "2026-12", 2001)
    assert stalled(first)
    # A later run of the same month extends the range: the mark does not move.
    later = mark_month(replace(first, high=2501), first, "2026-12")
    assert later.month_start_high == 2001
    assert not stalled(later)
    # Next month starts from the high the month before reached.
    january = mark_month(later, later, "2027-01")
    assert january.month_start_high == 2501
    assert stalled(january)


def test_year_discovered_this_month_is_not_stalled():
    found = mark_month(YearState(11, 501, 10), None, "2027-01")
    assert found.month_start_high is None
    assert not stalled(found)
    # Still not stalled in the next run of the month, with nothing new above.
    assert not stalled(mark_month(found, found, "2027-01"))


def test_new_year_is_discovered_and_nothing_done():
    assert extend_year(
        _dense(101, 5001), None, max_tail=10_000, gap_tolerance=2
    ) == YearState(101, 5001, 100)


def test_new_year_without_ids_returns_none():
    assert (
        extend_year(lambda tail: False, None, max_tail=1_000, gap_tolerance=2) is None
    )


def _ids(*tails, prefix="PRJ2026"):
    return [f"{prefix}{tail:07d}" for tail in tails]


def test_done_through_reaches_last_existing_id():
    year = YearState(low=11, high=5001, done_through=2001)
    stats = RunStats(existing=_ids(2011, 4991, 5001))
    assert advance_done_through(year, stats, "PRJ2026").done_through == 5001


def test_not_found_at_the_top_stays_pending():
    """A `high` past the real end (or numbers not issued yet) is queried again next month."""
    year = YearState(low=11, high=5001, done_through=2001)
    stats = RunStats(existing=_ids(2011, 3001), not_found=200)
    assert advance_done_through(year, stats, "PRJ2026").done_through == 3001


def test_done_through_stops_before_first_failure_of_the_year():
    year = YearState(low=11, high=5001, done_through=2001)
    stats = RunStats(
        failed=_ids(4001, 3001) + _ids(11, prefix="PRJ2025"),
        existing=_ids(2501, 2991, 3011, 4501),
    )
    assert advance_done_through(year, stats, "PRJ2026").done_through == 2991


def test_done_through_stops_before_ids_left_by_the_time_budget():
    """Each stopped worker leaves its next ID pending; nothing past the lowest one counts."""
    year = YearState(low=11, high=5001, done_through=2001)
    stats = RunStats(pending=_ids(2601, 4801), existing=_ids(2501, 3511, 4791))
    assert advance_done_through(year, stats, "PRJ2026").done_through == 2501


def test_done_through_never_goes_back():
    year = YearState(low=11, high=5001, done_through=2001)
    stats = RunStats(failed=_ids(11), existing=_ids(1001))
    assert advance_done_through(year, stats, "PRJ2026").done_through == 2001


def test_ambiguous_probe_keeps_known_range():
    current = YearState(low=31, high=2001, done_through=2001)

    def flaky(tail):
        return None if tail > 2001 else tail % 10 == 1

    assert extend_year(flaky, current, max_tail=1_000_000, gap_tolerance=2) == current


def test_ambiguous_probe_on_new_year_discovers_nothing():
    assert extend_year(lambda tail: None, None, max_tail=1_000, gap_tolerance=2) is None


def test_later_revision_outside_window_drops_document(tmp_path):
    _write_workbook(tmp_path / "doc_data_2024.xlsx", [("PRJ20240000011", "20/11/2026")])
    _write_workbook(tmp_path / "doc_data_rev_2026_10.xlsx", [("PRJ20240000011", "20/11/2031")])
    assert select_revisions(tmp_path, date(2026, 10, 18), 60) == []


def test_select_revisions_window_order_limit_and_settled(tmp_path):
    _write_workbook(
        tmp_path / "doc_data_2024.xlsx",
        [
            ("PRJ20240000011", "20/11/2026"),  # in window
            ("PRJ20240000021", "17/10/2026"),  # already expired
            ("PRJ20240000031", "01/02/2027"),  # beyond window
            ("PRJ20240000041", datetime(2026, 10, 30)),  # in window, cell typed as date
        ],
    )
    _write_workbook(
        tmp_path / "doc_data_rev_2026_10.xlsx",
        [("PRJ20240000011", "20/11/2026")],
        errors=[("PRJ20250000051", "EXPIRED")],
    )
    _write_workbook(
        tmp_path / "doc_data_2025.xlsx",
        [
            ("PRJ20250000051", "05/11/2026"),  # settled by the revision file
            ("PRJ20250000061", "18/10/2026"),  # today is in the window
        ],
    )
    today = date(2026, 10, 18)
    assert select_revisions(tmp_path, today, 60) == [
        "PRJ20250000061",
        "PRJ20240000041",
        "PRJ20240000011",
    ]
    assert select_revisions(tmp_path, today, 60, limit=1) == ["PRJ20250000061"]


def test_exit_codes():
    assert exit_code(RunStats(records=3), health_ok=True) == EXIT_OK
    assert exit_code(RunStats(records=3, failed=["X"]), health_ok=True) == EXIT_PARTIAL
    assert exit_code(RunStats(failed=["X", "Y"]), health_ok=True) == EXIT_UNREACHABLE
    assert exit_code(RunStats(), health_ok=False) == EXIT_UNREACHABLE
    assert exit_code(RunStats(), health_ok=True) == EXIT_OK
    assert exit_code(RunStats(records=3, pending=["X"]), health_ok=True) == EXIT_TIME_BUDGET
    assert (
        exit_code(RunStats(failed=["Y"], pending=["X"]), health_ok=True) == EXIT_TIME_BUDGET
    )


def test_health_check_probes_low_of_latest_year():
    calls = []

    def factory(prefix):
        def probe(tail):
            calls.append((prefix, tail))
            return None

        return probe

    state = {2024: YearState(11, 99, 99), 2025: YearState(31, 99, 99)}
    assert health_check(factory, state) is False
    assert calls == [("PRJ2025", 31)]


def test_revisions_grouped_by_year_prefix_in_order():
    docs = ["PRJ20240000011", "PRJ20200000021", "PRJ20240000031"]
    assert group_by_prefix(docs) == {
        "PRJ2024": ["PRJ20240000011", "PRJ20240000031"],
        "PRJ2020": ["PRJ20200000021"],
    }
