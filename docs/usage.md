# Usage

## Installation

To use Geo-Track-Analyzer, first install it using pip:

```shell
pip install geo-track-analyzer
```

Installing the package with **cli** extra, I.e. using `pip install geo-track-analyzer[cli]`, add utility tools. See the [Command line interfaces](cli.md) page for details.

## Analyze geospacial tracks

The focus of this package lies on analyzing and visualizing tracks of cycling or similar activities. Depending on the usecase settings like `stopped_speed_threshold` or `max_speed_percentile` may not be appropriate.

### Initialize a track

Tracks my be initialized from `.gpx` and `.fit` files using the [`GPXFileTrack`][geo_track_analyzer.track.GPXFileTrack] and [`FITTrack`][geo_track_analyzer.track.FITTrack] object, respectively.

Track constructors accept an optional `timezone` argument as a Python `tzinfo` object.
It is attached to timestamps that do not include an offset. Timestamps with an offset
keep their original timezone. FIT timestamps are decoded as UTC and the argument is
ignored. For example, a web application can pass the activity's known timezone when
importing a GPX file:

```python
from geo_track_analyzer import GPXFileTrack
from zoneinfo import ZoneInfo

track = GPXFileTrack("activity.gpx", timezone=ZoneInfo("Europe/Berlin"))
```

Furhtermore the Track can be initialized programmatically from python objects inside your code using

```python
    PyTrack(
        points: list[tuple[float, float]] = ...,
        elevations: None | list[float] = ...,
        times: None | list[datetime] = ...,
        heartrate: None | list[int] = None,
        cadence: None | list[int] = None,
        power: None | list[int] = None,
    )
```

#### Zones

When intiliazing a track, zones for `heartrate`, `power`, and `cadence` can be set and are used for further analysis of a track. For this defined the zones via the [`Zones`][geo_track_analyzer.model.Zones] object:

```python
Zones(
    intervals=[
        ZoneInterval(start=None, end=135),
        ZoneInterval(start=135, end=146),
        ZoneInterval(start=146, end=155),
        ZoneInterval(start=155, end=165),
        ZoneInterval(start=165, end=169),
        ZoneInterval(start=169, end=174),
        ZoneInterval(start=174, end=None),
    ]
)
```

Each [`ZoneInterval`][geo_track_analyzer.model.ZoneInterval] can also be defined with a `name` and a `color` attribute for further customization. For the interval definition, it is enforced

- that the first (last) interval starts (ends) with a `None` value and
- that consecutive intervals end/start with the same value.

### Extracting track data

The data of the track can be extracted into a pandas DataFrame object with the columns:

- _latitude_: Track point latitude value
- _longitude_: Track point longitude value
- _elevation_: Track point elevation value
- _speed_ms_: Speed in m/s calculated relative to previous point. Requires time to be present in track.
- _distance_m_: Distance in m relative to previous point
- _heartrate_: Heartrate in bpm (if present in input)
- _cadence_: Cadence in cycles per minute (rpm), when recorded.
- _power_: Power in W (if present in input)
- _time_: Time in seconds relative to previous point. Time must be present in track.
- _cum_time_: Cummulated time of the track/segment in seconds. Requires time to be present in track.
- _cum_time_moving_: Cummulated moving time of the track/segment in seconds. Requires time to be present in track.
- _cum_distance_m_: Cummulated distance in track/segement in meters.
- _cum_distance_moving_m_: Cummulated moving distance in track/segement in meters.
- _cum_distance_stopped_m_: Cummulated stopped distance in track/segement in meters.
- _moving_: Bool flag specifing if the `stopped_speed_threshold` was exceeded for the point.

Because some values are relative to previous points, the first point in the segment is not represented in this dataframe.

---

Furthermore an summary of the segments and tracks can be generated in the form of a [`SegmentOverview`][geo_track_analyzer.model.SegmentOverview] containing:

- Time in seconds (moving and totoal)
- Distance in meters and km (moving and totoal)
- Maximum and average velocity in m/s and km/h
- Maximum and minimum elevation in meters
- Uphill and downhill elevation in meters

### Cadence

Cadence uses the device's cycles or strides per minute. Running values are kept
in the recorded units without doubling them to estimate steps per minute.

- GPX files can use a direct `<cadence>` extension or Garmin's nested
  `TrackPointExtension/cad` (v1 or v2, with any XML prefix). The direct
  extension takes precedence. Missing or invalid Garmin readings stay unavailable.
- FIT records combine the base cadence with the SDK-decoded fractional part.
  For example, 85 and 0.5 give 85.5 rpm. A missing fraction or one outside
  the range `[0, 1)` leaves the base unchanged. A fraction alone cannot supply
  a reading. Zero is a valid reading. The separate `fractional_cadence` field
  remains available and is already included in `cadence`.

Track and segment overviews now report maximum and average cadence as floats
instead of rounding to whole numbers. Missing readings are excluded from both.

### Visualizing the track

???+ warning "Warning"

    Starting from version 2.0.0, the visualizations requires the installation of the `visualization` extra (or you have plotly in your dependencies anyways).



Visualizations of a track can be generated via the [`Track.plot`][geo_track_analyzer.GPXFileTrack.plot] method via the `kind` parameter. Additionally the
track data can be extracted with the [`Track.get_track_data`][geo_track_analyzer.GPXFileTrack.get_track_data] or [`Track.get_segment_data`][geo_track_analyzer.GPXFileTrack.get_segment_data]
methods and using the functions described in the [Profiles and Maps](vis_profiles_and_maps.md) and [Summaries](vis_summaries.md).
