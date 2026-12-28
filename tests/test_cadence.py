from pathlib import Path

import pytest

from geo_track_analyzer import ByteTrack, FITTrack, GPXFileTrack
from geo_track_analyzer.utils.base import interpolate_points
from geo_track_analyzer.utils.internal import get_extension_value

RESOURCES = Path(__file__).parent / "resources"


def test_discover_cadence_without_direct_extension() -> None:
    gpx = (RESOURCES / "garmin_cadence.gpx").read_bytes()
    track = ByteTrack(gpx.replace(b"<cadence>88</cadence>", b""))
    assert track.get_track_data()["cadence"].dropna().tolist() == [0, 77, 82]


def test_garmin_cadence_by_namespace_and_direct_precedence() -> None:
    track = GPXFileTrack(str(RESOURCES / "garmin_cadence.gpx"))
    points = track.track.segments[0].points
    assert get_extension_value(points[0], "cadence") == "85"
    assert get_extension_value(points[1], "cadence") == "0"

    # Data frames describe intervals, so the first row ends at point 1.
    cadence = track.get_track_data()["cadence"]
    assert cadence.isna().tolist() == [False, True, False, True, True, False]
    assert cadence.dropna().tolist() == [0, 88, 82]


def test_fit_fractional_cadence_and_gaps() -> None:
    track = FITTrack(str(RESOURCES / "fractional_cadence.fit"))
    data = track.get_track_data()
    # The SDK already scales the stored byte (64) to 0.5 rpm.
    assert data["fractional_cadence"].iloc[0] == 0.5
    assert data["cadence"].isna().tolist() == [
        False,
        False,
        False,
        True,
        True,
        False,
        False,
    ]
    assert data["cadence"].dropna().tolist() == [85.5, 80, 0, 70, 85.25]
    for overview in (track.get_segment_overview(), track.get_track_overview()):
        assert overview.cadence is not None
        assert overview.cadence.max == 85.5
        assert overview.cadence.avg == pytest.approx(64.15)


def test_interpolate_fractional_cadence() -> None:
    track = FITTrack(str(RESOURCES / "fractional_cadence.fit"))
    start, end = track.track.segments[0].points[1:3]
    points = interpolate_points(start, end, 5)
    assert points is not None
    assert float(get_extension_value(points[1], "cadence")) == 85.5
