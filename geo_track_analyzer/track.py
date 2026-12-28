from __future__ import annotations

import json
import logging
from abc import ABC, abstractmethod
from copy import copy, deepcopy
from datetime import datetime, tzinfo
from io import StringIO
from itertools import pairwise
from typing import TYPE_CHECKING, Dict, Literal, Sequence, TypeVar, final

import gpxpy
import numpy as np
import pandas as pd
from garmin_fit_sdk import Decoder, Profile, Stream
from gpxpy.gpx import GPX, GPXTrack, GPXTrackSegment

if TYPE_CHECKING:
    from plotly.graph_objs.graph_objs import Figure

from geo_track_analyzer.compare import get_segment_overlap
from geo_track_analyzer.exceptions import (
    TrackInitializationError,
    TrackTransformationError,
    VisualizationSetupError,
)
from geo_track_analyzer.model import (
    PointDistance,
    Position3D,
    SegmentOverview,
    SegmentOverviewMetric,
    Zones,
)
from geo_track_analyzer.processing import (
    get_processed_segment_data,
    get_processed_track_data,
)
from geo_track_analyzer.utils.base import (
    calc_elevation_metrics,
    fill_list,
    get_point_distance,
    interpolate_segment,
    semicircles_to_degrees,
)
from geo_track_analyzer.utils.internal import (
    BackFillExtensionDict,
    _points_eq,
    get_extended_track_point,
    get_extensions_in_points,
)
from geo_track_analyzer.visualize import (
    plot_metrics,
    plot_segment_box_summary,
    plot_segment_summary,
    plot_segment_zones,
    plot_segments_on_map,
    plot_track_2d,
    plot_track_enriched_on_map,
    plot_track_line_on_map,
    plot_track_with_slope,
    plot_track_zones,
)

N = TypeVar("N", int, float)

logger = logging.getLogger(__name__)

process_data_tuple_type = tuple[float, float, float, float, pd.DataFrame]


class Track(ABC):
    """
    Abstract base container for geospacial Tracks that defines all methods common to
    all Track types.
    """

    def __init__(
        self,
        stopped_speed_threshold: float,
        max_speed_percentile: int,
        extensions: set[str] | None = None,
        require_data_extensions: set[str] | None = None,
        heartrate_zones: Zones | None = None,
        power_zones: Zones | None = None,
        cadence_zones: Zones | None = None,
        timezone: tzinfo | None = None,
    ) -> None:
        logger.debug(
            "Using threshold for stopped speed: %s km/h", stopped_speed_threshold
        )
        logger.debug("Using %s percentile to calculate overview", max_speed_percentile)

        self.stopped_speed_threshold = stopped_speed_threshold
        self.max_speed_percentile = max_speed_percentile

        self._processed_segment_data: dict[int, process_data_tuple_type] = {}
        self._processed_track_data: dict[str, tuple[int, process_data_tuple_type]] = {}

        self.session_data: Dict[str, str | int | float] = {}

        self.require_data_extensions = require_data_extensions
        self.extensions: set[str] = set() if extensions is None else extensions
        self.heartrate_zones = heartrate_zones
        self.power_zones = power_zones
        self.cadence_zones = cadence_zones
        self.timezone = timezone

    @property
    @abstractmethod
    def track(self) -> GPXTrack: ...

    @property
    def n_segments(self) -> int:
        return len(self.track.segments)

    def add_segmeent(self, segment: GPXTrackSegment) -> None:
        """Add a new segment ot the track

        :param segment: GPXTracksegment to be added
        """
        self._apply_timezone_to_segment(segment)
        self.track.segments.append(segment)
        logger.info("Added segment with postition: %s", len(self.track.segments))

    def _apply_timezone_to_segment(self, segment: GPXTrackSegment) -> None:
        if self.timezone is None:
            return
        for point in segment.points:
            if point.time is not None and point.time.utcoffset() is None:
                point.time = point.time.replace(tzinfo=self.timezone)

    def _apply_timezone_to_track(self) -> None:
        for segment in self.track.segments:
            self._apply_timezone_to_segment(segment)

    def strip_segements(self) -> bool:
        """
        Strip all segments from the track. Duplicate points at the segmentment boardes
        will be dropped.
        """
        while len(self.track.segments) != 1:
            if not self.remove_segement(len(self.track.segments) - 1, "before"):
                return False

        return True

    def remove_segement(
        self, n_segment: int, merge: Literal["before", "after"] = "before"
    ) -> bool:
        """
        Remove a given segment from the track and merge it with the previous or next
        segment. Will return False, of the passed parameters lead to not possible
        operation.

        :param n_segment: Index of the segment the overview should be generated for,
        :param merge: Direction of the merge. Possible values of "before" and "after".

        :return: Boolean value reflecting if a segment was removed
        """
        assert merge in ["before", "after"]
        if n_segment == 0 and merge != "after":
            logger.error("First segement can only be merged with the after method")
            return False
        if merge == "after" and n_segment == len(self.track.segments) - 1:
            logger.error("Last segment can only be merged with the before method")
            return False
        try:
            self.track.segments[n_segment]
        except IndexError:
            logger.error(
                "Cannot remove segment %s. No valid key in segments", n_segment
            )
            return False

        if merge == "after":
            idx_end = None
            if _points_eq(
                self.track.segments[n_segment].points[-1],
                self.track.segments[n_segment + 1].points[0],
            ):
                idx_end = -1
            self.track.segments[n_segment + 1].points = (
                self.track.segments[n_segment].points[0:idx_end]
                + self.track.segments[n_segment + 1].points
            )
            self.track.segments.pop(n_segment)
            return True
        else:
            idx_start = 0
            if _points_eq(
                self.track.segments[n_segment].points[0],
                self.track.segments[n_segment - 1].points[-1],
            ):
                idx_start = 1
            self.track.segments[n_segment - 1].points = (
                self.track.segments[n_segment - 1].points
                + self.track.segments[n_segment].points[idx_start:]
            )
            self.track.segments.pop(n_segment)
            return True

    def get_xml(self, name: str | None = None, email: str | None = None) -> str:
        """Get track as .gpx file data

        :param name: Optional author name to be added to gpx file, defaults to None
        :param email: Optional auther e-mail address to be added to the gpx file,
            defaults to None

        :return: Content of a gpx file
        """
        gpx = GPX()

        gpx.tracks = [self.track]
        gpx.author_name = name
        gpx.author_email = email

        return gpx.to_xml()

    def _update_extensions(self) -> None:
        for segment in self.track.segments:
            self.extensions.update(get_extensions_in_points(segment.points))

    def get_track_overview(
        self, connect_segments: Literal["full", "forward"] = "forward"
    ) -> SegmentOverview:
        """
        Get overall metrics for the track. Equivalent to the sum of all segments

        :return: A SegmentOverview object containing the metrics
        """
        (
            track_time,
            track_distance,
            track_stopped_time,
            track_stopped_distance,
            track_data,
        ) = self._get_processed_track_data(connect_segments=connect_segments)

        track_max_speed = None
        track_avg_speed = None

        if (
            all(seg.has_times() for seg in self.track.segments)
            and not track_data.speed_ms.isna().all()
        ):
            track_max_speed = track_data.speed_ms[track_data.in_speed_percentile].max()
            track_avg_speed = track_data.speed_ms[track_data.in_speed_percentile].mean()

        return self._create_segment_overview(
            time=track_time,
            distance=track_distance,
            stopped_time=track_stopped_time,
            stopped_distance=track_stopped_distance,
            max_speed=track_max_speed,
            avg_speed=track_avg_speed,
            data=track_data,  # type: ignore
        )

    def get_segment_overview(self, n_segment: int = 0) -> SegmentOverview:
        """
        Get overall metrics for a segment

        :param n_segment: Index of the segment the overview should be generated for,
            default to 0

        :returns: A SegmentOverview object containing the metrics moving time and
            distance, total time and distance, maximum and average speed and elevation
            and cummulated uphill, downholl elevation
        """
        (
            time,
            distance,
            stopped_time,
            stopped_distance,
            data,
        ) = self._get_processed_segment_data(n_segment)

        max_speed = None
        avg_speed = None

        if self.track.segments[n_segment].has_times():
            max_speed = data.speed_ms[data.in_speed_percentile].max()
            avg_speed = data.speed_ms[data.in_speed_percentile].mean()

        return self._create_segment_overview(
            time=time,
            distance=distance,
            stopped_time=stopped_time,
            stopped_distance=stopped_distance,
            max_speed=max_speed,
            avg_speed=avg_speed,
            data=data,
        )

    def _create_segment_overview(
        self,
        time: float,
        distance: float,
        stopped_time: float,
        stopped_distance: float,
        max_speed: float | None,
        avg_speed: float | None,
        data: pd.DataFrame,
    ) -> SegmentOverview:
        """Derive overview metrics for a segmeent"""
        total_time = time + stopped_time
        total_distance = distance + stopped_distance

        max_elevation = None
        min_elevation = None

        uphill = None
        downhill = None

        if (max_speed is None and avg_speed is not None) or (
            max_speed is not None and avg_speed is None
        ):
            raise RuntimeError("You need to passed max and avg speed or none")
        if not data.elevation.isna().all():
            max_elevation = data.elevation.max()
            min_elevation = data.elevation.min()
            position_3d = [
                Position3D(
                    latitude=rec["latitude"],
                    longitude=rec["longitude"],
                    elevation=rec["elevation"],
                )
                for rec in data.to_dict("records")
                if not np.isnan(rec["elevation"])
            ]
            elevation_metrics = calc_elevation_metrics(position_3d)

            uphill = elevation_metrics.uphill
            downhill = elevation_metrics.downhill
        overview_metrics = {}
        for metric in ["heartrate", "power"]:
            overview_metrics[metric] = None
            if metric in data.columns and not data[metric].isna().all():
                overview_metrics[metric] = SegmentOverviewMetric[int](
                    max=int(round(data[metric].max(), 0)),
                    avg=int(round(data[metric].mean(), 0)),
                )

        cadence = None
        if "cadence" in data and not data.cadence.isna().all():
            cadence = SegmentOverviewMetric[float](
                max=data.cadence.max(), avg=data.cadence.mean()
            )

        return SegmentOverview(
            moving_time_seconds=time,
            total_time_seconds=total_time,
            moving_distance=distance,
            total_distance=total_distance,
            velocity=SegmentOverviewMetric[float](
                max=max_speed,
                avg=avg_speed,  # type: ignore
            )
            if max_speed is not None
            else None,
            max_elevation=max_elevation,
            min_elevation=min_elevation,
            uphill_elevation=uphill,
            downhill_elevation=downhill,
            cadence=cadence,
            power=overview_metrics["power"],
            heartrate=overview_metrics["heartrate"],
        )

    def get_closest_point(
        self, n_segment: int | None, latitude: float, longitude: float
    ) -> PointDistance:
        """
        Get closest point in a segment or track to the passed latitude and longitude
        corrdinate

        :param n_segment: Index of the segment. If None is passed the whole track is
            considered
        :param latitude: Latitude to check
        :param longitude: Longitude to check

        :return: Tuple containg the point as GPXTrackPoint, the distance from
            the passed coordinates and the index in the segment
        """
        return get_point_distance(self.track, n_segment, latitude, longitude)

    def _get_aggregated_pp_distance(self, agg: str, threshold: float) -> float:
        data = self.get_track_data()

        return data[data.distance_m >= threshold].distance_m.agg(agg)

    def _get_aggregated_pp_distance_in_segment(
        self, agg: str, n_segment: int, threshold: float
    ) -> float:
        data = self.get_segment_data(n_segment=n_segment)

        return data[data.distance_m >= threshold].distance_m.agg(agg)

    def get_avg_pp_distance(self, threshold: float = 10) -> float:
        """
        Get average distance between points in the track.

        :param threshold: Minimum distance between points required to  be used for the
            average, defaults to 10

        :return: Average distance
        """
        return self._get_aggregated_pp_distance("average", threshold)

    def get_avg_pp_distance_in_segment(
        self, n_segment: int = 0, threshold: float = 10
    ) -> float:
        """
        Get average distance between points in the segment with index n_segment.

        :param n_segment: Index of the segement to process, defaults to 0
        :param threshold: Minimum distance between points required to  be used for the
            average, defaults to 10

        :return: Average distance
        """
        return self._get_aggregated_pp_distance_in_segment(
            "average", n_segment, threshold
        )

    def get_max_pp_distance(self, threshold: float = 10) -> float:
        """
        Get maximum distance between points in the track.

        :param threshold: Minimum distance between points required to  be used for the
            maximum, defaults to 10

        :return: Maximum distance
        """
        return self._get_aggregated_pp_distance("max", threshold)

    def get_max_pp_distance_in_segment(
        self, n_segment: int = 0, threshold: float = 10
    ) -> float:
        """
        Get maximum distance between points in the segment with index n_segment.

        :param n_segment: Index of the segement to process, defaults to 0
        :param threshold: Minimum distance between points required to  be used for the
            maximum, defaults to 10

        :return: Maximum distance
        """
        return self._get_aggregated_pp_distance_in_segment("max", n_segment, threshold)

    def _get_processed_segment_data(
        self, n_segment: int = 0
    ) -> tuple[float, float, float, float, pd.DataFrame]:
        if n_segment not in self._processed_segment_data:
            (
                time,
                distance,
                stopped_time,
                stopped_distance,
                data,
            ) = get_processed_segment_data(
                self.track.segments[n_segment],
                self.stopped_speed_threshold,
                heartrate_zones=self.heartrate_zones,
                power_zones=self.power_zones,
                cadence_zones=self.cadence_zones,
                extensions=self.extensions,
                require_extensions=self.require_data_extensions,
            )

            data = self._apply_outlier_cleaning(data)

            self._processed_segment_data[n_segment] = (
                time,
                distance,
                stopped_time,
                stopped_distance,
                data,
            )

        return self._processed_segment_data[n_segment]

    def _get_processed_track_data(
        self, connect_segments: Literal["full", "forward"]
    ) -> process_data_tuple_type:
        if connect_segments in self._processed_track_data:
            segments_in_data, data = self._processed_track_data[connect_segments]
            if segments_in_data == self.n_segments:
                return data

        (
            time,
            distance,
            stopped_time,
            stopped_distance,
            processed_data,
        ) = get_processed_track_data(
            self.track,
            self.stopped_speed_threshold,
            connect_segments=connect_segments,
            heartrate_zones=self.heartrate_zones,
            power_zones=self.power_zones,
            cadence_zones=self.cadence_zones,
            extensions=self.extensions,
            require_extensions=self.require_data_extensions,
        )

        processed_data = self._apply_outlier_cleaning(processed_data)

        return self._set_processed_track_data(
            (
                time,
                distance,
                stopped_time,
                stopped_distance,
                processed_data,
            ),
            connect_segments,
        )

    def _set_processed_track_data(
        self,
        data: process_data_tuple_type,
        connect_segments: Literal["full", "forward"],
    ) -> process_data_tuple_type:
        """Save processed data internally to reduce compute.
        Mainly separated for testing"""
        self._processed_track_data[connect_segments] = (self.n_segments, data)
        return data

    def get_segment_data(self, n_segment: int = 0) -> pd.DataFrame:
        """Get processed data for the segmeent with passed index as DataFrame

        :param n_segment: Index of the segement, defaults to 0

        :return: DataFrame with segmenet data
        """
        _, _, _, _, data = self._get_processed_segment_data(n_segment)

        return data

    def get_track_data(
        self, connect_segments: Literal["full", "forward"] = "forward"
    ) -> pd.DataFrame:
        """
        Get processed data for the track as DataFrame. Segment are indicated
        via the segment column.

        :return: DataFrame with track data
        """
        track_data: pd.DataFrame | None = None

        _, _, _, _, track_data = self._get_processed_track_data(
            connect_segments=connect_segments
        )

        return track_data

    def interpolate_points_in_segment(
        self,
        spacing: float,
        n_segment: int = 0,
        copy_extensions: Literal[
            "copy-forward", "meet-center", "linear"
        ] = "copy-forward",
    ) -> None:
        """
        Add additdion points to a segment by interpolating along the direct line
        between each point pair according to the passed spacing parameter. If present,
        elevation and time will be linearly interpolated. Extensions (Heartrate,
        Cadence, Power) will be interpolated according to value of copy_extensions.
        Optionas are:

        - copy the value from the start point of the interpolation (copy-forward)
        - Use value of start point for first half and last point for second half
          (meet-center)
        - Linear interpolation (linear)


        :param spacing: Minimum distance between points added by the interpolation
        :param n_segment: segment in the track to use, defaults to 0
        :param copy_extensions: How should the extenstion (if present) be defined in the
            interpolated points.
        """
        self.track.segments[n_segment] = interpolate_segment(
            self.track.segments[n_segment], spacing, copy_extensions=copy_extensions
        )

        # Reset saved processed data
        for key in self._processed_track_data:
            self._processed_track_data.pop(key)
        if n_segment in self._processed_segment_data:
            logger.debug(
                "Deleting saved processed segment data for segment %s", n_segment
            )
            self._processed_segment_data.pop(n_segment)

    def get_point_data_in_segmnet(
        self, n_segment: int = 0
    ) -> tuple[list[tuple[float, float]], list[float] | None, list[datetime] | None]:
        """Get raw coordinates (latitude, longitude), times and elevations for the
        segement with the passed index.

        :param n_segment: Index of the segement, defaults to 0

        :return: tuple with coordinates (latitude, longitude), times and elevations
        """
        coords = []
        elevations = []
        times = []

        for point in self.track.segments[n_segment].points:
            coords.append((point.latitude, point.longitude))
            if point.elevation is not None:
                elevations.append(point.elevation)
            if point.time is not None:
                times.append(point.time)

        if not elevations:
            elevations = None  # type: ignore
        elif len(coords) != len(elevations):
            raise TrackTransformationError(
                "Elevation is not set for all points. This is not supported"
            )
        if not times:
            times = None  # type: ignore
        elif len(coords) != len(times):
            raise TrackTransformationError(
                "Elevation is not set for all points. This is not supported"
            )

        return coords, elevations, times

    def _apply_outlier_cleaning(self, data: pd.DataFrame) -> pd.DataFrame:
        speeds = data.speed_ms[data.speed_ms.notna()].to_list()
        data_ = data.copy()
        if not speeds:
            if data.time.notna().any():
                logger.warning(
                    "Trying to apply outlier cleaning to track w/o speed information"
                )
            data_["in_speed_percentile"] = False
            return data_
        speed_percentile = np.percentile(
            data.speed_ms[data.speed_ms.notna()].to_list(),
            self.max_speed_percentile,
        )

        data_["in_speed_percentile"] = data_.apply(
            lambda c: c.speed_ms <= speed_percentile, axis=1
        )

        return data_

    def find_overlap_with_segment(
        self,
        n_segment: int,
        match_track: Track,
        match_track_segment: int = 0,
        width: float = 50,
        overlap_threshold: float = 0.75,
        max_queue_normalize: int = 5,
        merge_subsegments: int = 5,
        extensions_interpolation: Literal[
            "copy-forward", "meet-center", "linear"
        ] = "copy-forward",
    ) -> Sequence[tuple[Track, float, bool]]:
        """Find overlap of a segment of the track with a segment in another track.

        :param n_segment: Segment in the track that sould be used as base for the
            comparison
        :param match_track: Track object containing the segment to be matched
        :param match_track_segment: Segment on the passed track that should be matched
            to the segment in this track, defaults to 0
        :param width: Width (in meters) of the grid that will be filled to estimate
            the overalp , defaults to 50
        :param overlap_threshold: Minimum overlap (as fracrtion) required to return the
            overlap data, defaults to 0.75
        :param max_queue_normalize: Minimum number of successive points in the segment
            between two points falling into same plate bin, defaults to 5
        :param merge_subsegments: Number of points between sub segments allowed
            for merging the segments, defaults to 5
        :param extensions_interpolation: How should the extenstion (if present) be
            defined in the interpolated points, defaults to copy-forward

        :return: Tuple containing a Track with the overlapping points, the overlap in
            percent, and the direction of the overlap
        """
        max_distance_self = self.get_max_pp_distance_in_segment(n_segment)

        segment_self = self.track.segments[n_segment]
        if max_distance_self > width:
            segment_self = interpolate_segment(
                segment_self, width / 2, copy_extensions=extensions_interpolation
            )

        max_distance_match = match_track.get_max_pp_distance_in_segment(
            match_track_segment
        )
        segment_match = match_track.track.segments[match_track_segment]
        if max_distance_match > width:
            segment_match = interpolate_segment(
                segment_match, width / 2, copy_extensions=extensions_interpolation
            )

        logger.info("Looking for overlapping segments")
        segment_overlaps = get_segment_overlap(
            segment_self,
            segment_match,
            width,
            max_queue_normalize,
            merge_subsegments,
            overlap_threshold,
        )

        matched_tracks: list[tuple[Track, float, bool]] = []
        for overlap in segment_overlaps:
            logger.info("Found: %s", overlap)
            matched_segment = GPXTrackSegment()
            # TODO: Might need to go up to overlap.end_idx + 1?
            matched_segment.points = self.track.segments[n_segment].points[
                overlap.start_idx : overlap.end_idx
            ]
            matched_tracks.append(
                (
                    SegmentTrack(
                        matched_segment,
                        stopped_speed_threshold=self.stopped_speed_threshold,
                        max_speed_percentile=self.max_speed_percentile,
                    ),
                    overlap.overlap,
                    overlap.inverse,
                )
            )
        return matched_tracks

    def plot(
        self,
        kind: Literal[
            "profile",
            "profile-slope",
            "map-line",
            "map-line-enhanced",
            "map-segments",
            "zone-summary",
            "segment-zone-summary",
            "segment-box",
            "segment-summary",
            "metrics",
        ],
        *,
        segment: int | list[int] | None = None,
        reduce_pp_intervals: int | None = None,
        use_distance_segments: float | None = None,
        **kwargs,
    ) -> Figure:
        """
        Visualize the full track or a single segment.

        :param kind: Kind of plot to be generated

            - profile: Elevation profile of the track. May be enhanced with additional
              information like Velocity, Heartrate, Cadence, and Power. Pass keyword
              args for [`plot_track_2d`][geo_track_analyzer.visualize.plot_track_2d]
            - profile-slope: Elevation profile with slopes between points. Use the
              reduce_pp_intervals argument to reduce the number of slope intervals.
              Pass keyword args for
              [`plot_track_with_slope`][geo_track_analyzer.visualize.plot_track_with_slope]
            - map-line: Visualize coordinates on the map. Pass keyword args for
              [`plot_track_line_on_map`][geo_track_analyzer.visualize.plot_track_line_on_map]
            - map-line-enhanced: Visualize coordinates on the map. Enhance with
              additional information like Elevation, Velocity, Heartrate, Cadence, and
              Power. Pass keyword args for [`plot_track_enriched_on_map`][geo_track_analyzer.visualize.plot_track_enriched_on_map]
            - map-segments: Visualize coordinates on the map split into segments.
              Pass keyword args for
              [`plot_segments_on_map`][geo_track_analyzer.visualize.plot_segments_on_map]
            - zone-summary : Visualize an aggregate (time, distance, speed) value for a
                metric (heartrate, power, cadence) with defined zones. Pass keyword args
                for [`plot_track_zones`][geo_track_analyzer.visualize.plot_track_zones],
                `aggregate` and `metric` are required.
            - segment-zone-summary : Same as "zone-summary" but split aggregate per
                segment [`plot_segment_zones`][geo_track_analyzer.visualize.plot_segment_zones]
            - segment-box : Box plot of a metric (heartrate, power, cadence, speed,
                elevation) per segment. Pass keyword args for [`plot_segments_on_map`][geo_track_analyzer.visualize.plot_segments_on_map]
                `metric` is required.
            - segment-summary : Visualize a aggregate (total_time, total_distance,
                avg_speed, max_speed) per segment. Pass keyword args for [`plot_segment_summary`][geo_track_analyzer.visualize.plot_segment_summary]
                `aggregate` is required.
            - metrics: Visualize the progression of of a metric (elevation, heartrate,
                power, cadence, power) over the course of a track. Can be plotted over distance
                and duration.
        :param segment: Select a specific segment, multiple segments or all segmenets,
            defaults to None
        :param reduce_pp_intervals: Optionally pass a distance in m which is used to
            reduce the points in a track, defaults to None
        :param use_distance_segments: Ignore all segments in data and split full track
            into segments with passed cummulated distance in meters. If passed, segment
            arg must be None. Defaults to None.
        :raises VisualizationSetupError: If the plot prequisites are not met

        :return: Figure (plotly)
        """
        from geo_track_analyzer.utils.track import generate_distance_segments

        if use_distance_segments is not None and segment is not None:
            raise VisualizationSetupError(
                f"use_distance_segments {use_distance_segments} cannot be passed with "
                f"segment {segment}."
            )

        valid_kinds = [
            "profile",
            "profile-slope",
            "map-line",
            "map-line-enhanced",
            "map-segments",
            "zone-summary",
            "segment-zone-summary",
            "segment-box",
            "segment-summary",
            "metrics",
        ]

        require_elevation = ["profile", "profile-slope"]
        connect_segment_full = ["map-segments"]
        if kind not in valid_kinds:
            raise VisualizationSetupError(
                f"Kind {kind} is not valid. Pass on of {','.join(valid_kinds)}"
            )

        if kind in ["zone-summary", "segment-zone-summary"] and not all(
            key in kwargs for key in ["metric", "aggregate"]
        ):
            raise VisualizationSetupError(
                f"If {kind} is passed, **metric** and **aggregate** need to be passed"
            )
        if kind in ["segment-box"] and not all(key in kwargs for key in ["metric"]):
            raise VisualizationSetupError(
                f"If {kind} is passed, **metric** needs to be passed"
            )
        if kind in ["segment-summary"] and not all(
            key in kwargs for key in ["aggregate"]
        ):
            raise VisualizationSetupError(
                f"If {kind} is passed, **metric** needs to be passed"
            )

        require_extensions = (
            set()
            if self.require_data_extensions is None
            else copy(self.require_data_extensions)
        )
        require_extensions.update({"heartrate", "power", "cadence"})

        if segment is None:
            from geo_track_analyzer.utils.track import extract_track_data_for_plot

            data = extract_track_data_for_plot(
                track=self,
                kind=kind,
                require_elevation=require_elevation,
                intervals=reduce_pp_intervals,
                connect_segments="full" if kind in connect_segment_full else "forward",
                extensions=self.extensions,
            )
        elif isinstance(segment, int):
            from geo_track_analyzer.utils.track import extract_segment_data_for_plot

            data = extract_segment_data_for_plot(
                track=self,
                segment=segment,
                kind=kind,
                require_elevation=require_elevation,
                intervals=reduce_pp_intervals,
                extensions=self.extensions,
            )
        else:
            from geo_track_analyzer.utils.track import (
                extract_multiple_segment_data_for_plot,
            )

            data = extract_multiple_segment_data_for_plot(
                track=self,
                segments=segment,
                kind=kind,
                require_elevation=require_elevation,
                intervals=reduce_pp_intervals,
                extensions=self.extensions,
            )

        # Special case if all points are stopped. Since we still want
        # a plot, we interpret it as all moving. This is expected behaviour
        # for tracks that all have the same lat/lon coordinates
        if (data.moving == False).all():  # noqa: E712
            data.moving = True
            data.cum_time_moving = data.cum_time_stopped

        if use_distance_segments is not None:
            data = generate_distance_segments(data, use_distance_segments)

        fig: Figure
        if kind == "profile":
            fig = plot_track_2d(data=data, **kwargs)
        elif kind == "profile-slope":
            fig = plot_track_with_slope(data=data, **kwargs)
        elif kind == "map-line":
            fig = plot_track_line_on_map(data=data, **kwargs)
        elif kind == "map-line-enhanced":
            fig = plot_track_enriched_on_map(data=data, **kwargs)
        elif kind == "map-segments":
            fig = plot_segments_on_map(data=data, **kwargs)
        elif kind == "zone-summary":
            fig = plot_track_zones(data=data, **kwargs)
        elif kind == "segment-zone-summary":
            fig = plot_segment_zones(data=data, **kwargs)
        elif kind == "segment-summary":
            fig = plot_segment_summary(data=data, **kwargs)
        elif kind == "segment-box":
            fig = plot_segment_box_summary(data=data, **kwargs)
        elif kind == "metrics":
            fig = plot_metrics(data=data, **kwargs)

        return fig

    def split(
        self, coords: tuple[float, float], distance_threshold: float = 20
    ) -> None:
        """
        Split the track at the passed coordinates. The distance_threshold parameter
        defines the maximum distance between the passed coordingates and the closest
        point in the track.

        :param coords: Latitude, Longitude point at which the split should be made
        :param distance_threshold: Maximum distance between coords and closest point,
            defaults to 20

        :raises TrackTransformationError: If distance exceeds threshold
        """
        lat, long = coords
        point_distance = get_point_distance(
            self.track, None, latitude=lat, longitude=long
        )

        if point_distance.distance > distance_threshold:
            raise TrackTransformationError(
                f"Closes point in track has distance {point_distance.distance:.2f}m "
                "from passed coordingates"
            )
        # Split the segment. The closest point should be the first
        # point of the second segment
        pre_segment, post_segment = self.track.segments[
            point_distance.segment_idx
        ].split(point_distance.segment_point_idx - 1)

        self.track.segments[point_distance.segment_idx] = pre_segment
        self.track.segments.insert(point_distance.segment_idx + 1, post_segment)

        self._processed_segment_data = {}
        self._processed_track_data = {}


@final
class GPXFileTrack(Track):
    """Track that should be initialized by loading a .gpx file"""

    def __init__(
        self,
        gpx_file: str,
        n_track: int = 0,
        stopped_speed_threshold: float = 1,
        max_speed_percentile: int = 95,
        require_data_extensions: set[str] | None = None,
        heartrate_zones: Zones | None = None,
        power_zones: Zones | None = None,
        cadence_zones: Zones | None = None,
        timezone: tzinfo | None = None,
    ) -> None:
        """Initialize a Track object from a gpx file

        :param gpx_file: Path to the gpx file.
        :param n_track: Index of track in the gpx file, defaults to 0
        :param stopped_speed_threshold: Minium speed required for a point to be count
            as moving, defaults to 1
        :param max_speed_percentile: Points with speed outside of the percentile are not
            counted when analyzing the track, defaults to 95
        :param heartrate_zones: Optional heartrate Zones, defaults to None
        :param power_zones: Optional power Zones, defaults to None
        :param cadence_zones: Optional cadence Zones, defaults to None
        :param timezone: Timezone to attach to timestamps without an offset
        """

        super().__init__(
            stopped_speed_threshold=stopped_speed_threshold,
            max_speed_percentile=max_speed_percentile,
            heartrate_zones=heartrate_zones,
            require_data_extensions=require_data_extensions,
            power_zones=power_zones,
            cadence_zones=cadence_zones,
            timezone=timezone,
        )

        logger.info("Loading gpx track from file %s", gpx_file)

        gpx = self._get_gpx(gpx_file)

        self._track = gpx.tracks[n_track]
        self._apply_timezone_to_track()
        self._update_extensions()

    @staticmethod
    def _get_gpx(gpx_file: str) -> GPX:
        with open(gpx_file, "r") as f:
            return gpxpy.parse(f)

    @property
    def track(self) -> GPXTrack:
        return self._track


@final
class ByteTrack(Track):
    """Track that should be initialized from a byte stream"""

    def __init__(
        self,
        bytefile: bytes,
        n_track: int = 0,
        stopped_speed_threshold: float = 1,
        max_speed_percentile: int = 95,
        require_data_extensions: set[str] | None = None,
        heartrate_zones: Zones | None = None,
        power_zones: Zones | None = None,
        cadence_zones: Zones | None = None,
        timezone: tzinfo | None = None,
    ) -> None:
        """Initialize a Track object from a gpx file

        :param bytefile: Bytestring of a gpx file
        :param n_track: Index of track in the gpx file, defaults to 0
        :param stopped_speed_threshold: Minium speed required for a point to be count
            as moving, defaults to 1
        :param max_speed_percentile: Points with speed outside of the percentile are not
            counted when analyzing the track, defaults to 95
        :param heartrate_zones: Optional heartrate Zones, defaults to None
        :param power_zones: Optional power Zones, defaults to None
        :param cadence_zones: Optional cadence Zones, defaults to None
        :param timezone: Timezone to attach to timestamps without an offset
        """
        super().__init__(
            stopped_speed_threshold=stopped_speed_threshold,
            max_speed_percentile=max_speed_percentile,
            require_data_extensions=require_data_extensions,
            heartrate_zones=heartrate_zones,
            power_zones=power_zones,
            cadence_zones=cadence_zones,
            timezone=timezone,
        )

        gpx = gpxpy.parse(bytefile)

        self._track = gpx.tracks[n_track]
        self._apply_timezone_to_track()
        self._update_extensions()

    @property
    def track(self) -> GPXTrack:
        return self._track


@final
class PyTrack(Track):
    """Track that should be initialized from python objects"""

    def __init__(
        self,
        points: list[tuple[float, float]],
        elevations: list[float] | None,
        times: list[datetime] | None,
        extensions: dict[str, list[N | None] | None] | None = None,
        stopped_speed_threshold: float = 1,
        max_speed_percentile: int = 95,
        require_data_extensions: set[str] | None = None,
        heartrate_zones: Zones | None = None,
        power_zones: Zones | None = None,
        cadence_zones: Zones | None = None,
        timezone: tzinfo | None = None,
    ) -> None:
        """A geospacial data track initialized from python objects

        :param points: List of Latitude/Longitude tuples
        :param elevations: Optional list of elevation for each point
        :param times: Optional list of times for each point
        :param heartrate: Optional list of heartrate values for each point
        :param cadence: Optional list of cadence values for each point
        :param power: Optional list of power values for each point
        :param stopped_speed_threshold: Minium speed required for a point to be count
            as moving, defaults to 1
        :param max_speed_percentile: Points with speed outside of the percentile are not
            counted when analyzing the track, defaults to 95
        :param heartrate_zones: Optional heartrate Zones, defaults to None
        :param power_zones: Optional power Zones, defaults to None
        :param cadence_zones: Optional cadence Zones, defaults to None
        :param timezone: Timezone to attach to timestamps without an offset
        :raises TrackInitializationError: Raised if number of elevation, time, heatrate,
            or cadence values do not match passed points
        """
        if extensions is None:
            extensions = dict()

        super().__init__(
            stopped_speed_threshold=stopped_speed_threshold,
            max_speed_percentile=max_speed_percentile,
            require_data_extensions=require_data_extensions,
            heartrate_zones=heartrate_zones,
            power_zones=power_zones,
            cadence_zones=cadence_zones,
            timezone=timezone,
            extensions=set(extensions.keys()),
        )

        gpx = GPX()

        gpx_track = GPXTrack()
        gpx.tracks.append(gpx_track)

        gpx_segment = self._create_segmeent(
            points=points,
            elevations=elevations,
            times=times,
            extensions=extensions,
        )

        gpx_track.segments.append(gpx_segment)

        self._track = gpx.tracks[0]
        self._apply_timezone_to_track()

    @property
    def track(self) -> GPXTrack:
        return self._track

    def _create_segmeent(
        self,
        points: list[tuple[float, float]],
        elevations: list[float] | None,
        times: list[datetime] | None,
        extensions: dict[str, list[N | None] | None],
    ) -> GPXTrackSegment:
        elevations_: list[None] | list[float]
        times_: list[None] | list[datetime]

        if elevations is not None:
            if len(points) != len(elevations):
                raise TrackInitializationError(
                    "Different number of points and elevations was passed"
                )
            elevations_ = elevations
        else:
            elevations_ = len(points) * [None]

        if times is not None:
            if len(points) != len(times):
                raise TrackInitializationError(
                    "Different number of points and times was passed"
                )
            times_ = times
        else:
            times_ = len(points) * [None]

        for key, values in extensions.items():
            if values is None:
                continue
            if len(points) != len(values):
                raise TrackInitializationError(
                    f"Different number of points and {key} was passed"
                )

        gpx_segment = GPXTrackSegment()

        for idx_point in range(len(points)):
            lat, lng = points[idx_point]
            ele = elevations_[idx_point]
            time = times_[idx_point]

            this_extensions = {}
            for key in extensions:
                if extensions[key] is None:
                    this_extensions[key] = None
                else:
                    this_extensions[key] = extensions[key][idx_point]

            this_point = get_extended_track_point(lat, lng, ele, time, this_extensions)

            gpx_segment.points.append(this_point)

        return gpx_segment

    def add_segmeent(  # type: ignore
        self,
        points: list[tuple[float, float]],
        elevations: list[float] | None,
        times: list[datetime] | None,
        extensions: dict[str, list[N | None] | None] | None = None,
    ) -> None:
        if extensions is None:
            extensions = dict()
        gpx_segment = self._create_segmeent(
            points=points, elevations=elevations, times=times, extensions=extensions
        )
        super().add_segmeent(gpx_segment)


@final
class SegmentTrack(Track):
    """
    Track that should be initialized by loading a PGXTrackSegment object
    """

    def __init__(
        self,
        segment: GPXTrackSegment,
        stopped_speed_threshold: float = 1,
        max_speed_percentile: int = 95,
        require_data_extensions: set[str] | None = None,
        heartrate_zones: Zones | None = None,
        power_zones: Zones | None = None,
        cadence_zones: Zones | None = None,
        timezone: tzinfo | None = None,
    ) -> None:
        """Wrap a GPXTrackSegment into a Track object

        :param segment: GPXTrackSegment
        :param stopped_speed_threshold: Minium speed required for a point to be count
            as moving, defaults to 1
        :param max_speed_percentile: Points with speed outside of the percentile are not
            counted when analyzing the track, defaults to 95
        :param heartrate_zones: Optional heartrate Zones, defaults to None
        :param power_zones: Optional power Zones, defaults to None
        :param cadence_zones: Optional cadence Zones, defaults to None
        :param timezone: Timezone to attach to timestamps without an offset
        """
        if timezone is not None:
            segment = deepcopy(segment)

        gpx = GPX()

        gpx_track = GPXTrack()
        gpx.tracks.append(gpx_track)

        gpx_track.segments.append(segment)

        super().__init__(
            stopped_speed_threshold=stopped_speed_threshold,
            max_speed_percentile=max_speed_percentile,
            require_data_extensions=require_data_extensions,
            heartrate_zones=heartrate_zones,
            power_zones=power_zones,
            cadence_zones=cadence_zones,
            timezone=timezone,
            extensions=get_extensions_in_points(segment.points),
        )
        self._track = gpx.tracks[0]
        self._apply_timezone_to_track()

    @property
    def track(self) -> GPXTrack:
        return self._track


@final
class FITTrack(Track):
    """Track initialized from a FIT file.

    FIT record speed and distance extensions are exposed as ``enhanced_speed_ms``
    (m/s) and ``raw_distance_m`` (m). Session values use ``avg_velocity_ms``,
    ``max_velocity_ms``, and ``distance_m`` for the corresponding SI values.
    Calculated dataframe columns use ``speed_ms``, ``distance_m``, ``cum_distance_m``,
    ``cum_distance_moving_m``, and ``cum_distance_stopped_m`` for SI values.
    """

    def __init__(
        self,
        source: str | bytes,
        stopped_speed_threshold: float = 1,
        max_speed_percentile: int = 95,
        strict_elevation_loading: bool = False,
        require_data_extensions: set[str] | None = None,
        heartrate_zones: Zones | None = None,
        power_zones: Zones | None = None,
        cadence_zones: Zones | None = None,
        timezone: tzinfo | None = None,
    ) -> None:
        """Load a .fit file and extract the data into a Track object.
        NOTE: Tested with Wahoo devices only

        :param source: Path to fit file or byte representation of fit file
        :param stopped_speed_threshold: Minium speed required for a point to be count
            as moving, defaults to 1
        :param max_speed_percentile: Points with speed outside of the percentile are not
            counted when analyzing the track, defaults to 95
        :param strict_elevation_loading: If set, only points are added to the track that
            have a valid elevation,defaults to False
        :param heartrate_zones: Optional heartrate Zones, defaults to None
        :param power_zones: Optional power Zones, defaults to None
        :param cadence_zones: Optional cadence Zones, defaults to None
        :param timezone: Accepted for a common track API; ignored for FIT timestamps
        """
        super().__init__(
            stopped_speed_threshold=stopped_speed_threshold,
            max_speed_percentile=max_speed_percentile,
            require_data_extensions=require_data_extensions,
            heartrate_zones=heartrate_zones,
            power_zones=power_zones,
            cadence_zones=cadence_zones,
        )

        if isinstance(source, str):
            logger.info("Loading fit track from file %s", source)
            stream = Stream.from_file(source)

        else:
            logger.info("Using passed bytes data as fit track")
            stream = Stream.from_byte_array(bytearray(source))

        decoder = Decoder(stream)

        points, elevations, times = [], [], []

        rename_keys = {
            "heart_rate": "heartrate",
            "distance": "raw_distance_m",
            "enhanced_speed": "enhanced_speed_ms",
            "calories": "cum_calories",
        }
        alias_keys = {"enhanced_speed": ["speed"]}
        alias_values = set()
        for value in alias_keys.values():
            alias_values.update(value)

        extensions = BackFillExtensionDict()

        splits = []
        sessions = []

        def on_message(mesg_num: int, message: dict) -> None:
            if mesg_num == Profile["mesg_num"]["LAP"]:
                splits.append(message)

            elif mesg_num == Profile["mesg_num"]["SESSION"]:
                sessions.append(message)

            elif mesg_num == Profile["mesg_num"]["RECORD"]:
                lat = semicircles_to_degrees(message.get("position_lat"))
                long = semicircles_to_degrees(message.get("position_long"))
                ele = message.get("enhanced_altitude")
                if ele is None and (alt := message.get("altitude")) is not None:
                    ele = alt
                ts = message.get("timestamp")
                check_vals = [lat, long, ts]
                if strict_elevation_loading:
                    check_vals.append(ele)
                if all([v is not None for v in check_vals]):
                    logger.debug(
                        "Found messages with None value in lat/long/elevation/timestamp "
                        " - %s/%s/%s/%s",
                        lat,
                        long,
                        ele,
                        ts,
                    )

                    message_extensions = {}
                    extension_names = []
                    for field in message:
                        if field in [
                            "position_long",
                            "position_lat",
                            "enhanced_altitude",
                            "altitude",
                            "timestamp",
                        ]:
                            continue
                        extension_names.append(field)

                    for name in extension_names:
                        if name in alias_values:
                            continue
                        value = message.get(name)
                        if name in alias_keys and value is None:
                            for alias in alias_keys[name]:
                                value = message.get(alias)
                                if value is not None:
                                    break
                        message_extensions[rename_keys.get(name, name)] = value

                    # The FIT SDK has already scaled the fraction to rpm.
                    cadence = message_extensions.get("cadence")
                    fraction = message_extensions.get("fractional_cadence")
                    if (
                        cadence is not None
                        and fraction is not None
                        and 0 <= fraction < 1
                    ):
                        message_extensions["cadence"] = cadence + fraction
                    extensions.fill(message_extensions)

                    points.append((lat, long))
                    elevations.append(ele)
                    times.append(ts)

        _, errors = decoder.read(
            mesg_listener=on_message,
        )
        # TODO: Errors?

        if not strict_elevation_loading and set(elevations) != {None}:
            elevations = fill_list(elevations)

        session = sessions[-1] if sessions else None
        if session:
            self.session_data = {  # type: ignore
                "start_time": session.get("start_time"),
                "ride_time": session.get("total_timer_time"),
                "total_time": session.get("total_elapsed_time"),
                "distance_m": session.get("total_distance"),
                "ascent": session.get("total_ascent"),
                "descent": session.get("total_descent"),
                "avg_velocity_ms": session.get("avg_speed"),
                "max_velocity_ms": session.get("max_speed"),
            }
        else:
            logger.debug("Could not load session data from fit file")

        if len(splits) == 1:
            split_at = [0, len(points)]
        else:
            ts_splits = sorted(
                [
                    split.get("timestamp")
                    for split in splits
                    if split.get("event_type") == "stop"
                ]
            )
            split_at = [0]
            for i, time in enumerate(times):
                if not ts_splits:
                    break
                if time > ts_splits[0]:
                    split_at.append(i)
                    ts_splits.pop(0)
            split_at.append(len(points))

        gpx = GPX()

        gpx_track = GPXTrack()
        gpx.tracks.append(gpx_track)

        for start_idx, end_idx in pairwise(split_at):
            gpx_segment = GPXTrackSegment()

            _points = points[start_idx:end_idx]
            _elevations = elevations[start_idx:end_idx]
            _times = times[start_idx:end_idx]
            _extensions = {
                key: value[start_idx:end_idx] for key, value in extensions.items()
            }

            for i in range(len(_points)):
                this_extensions = {key: _extensions[key][i] for key in _extensions}
                lat, lng = _points[i]
                this_point = get_extended_track_point(
                    lat, lng, _elevations[i], _times[i], this_extensions
                )
                gpx_segment.points.append(this_point)

            gpx_track.segments.append(gpx_segment)

        self._track = gpx.tracks[0]
        self._update_extensions()

    @property
    def track(self) -> GPXTrack:
        return self._track


@final
class GeoJsonTrack(Track):
    """Track that should be initialized by loading a .json file"""

    def __init__(
        self,
        source: str | bytes | dict,
        stopped_speed_threshold: float = 1,
        max_speed_percentile: int = 95,
        allow_empty_spatial: bool = False,
        fallback_coordinates: tuple[float, float] = (0.0, 0.0),
        require_data_extensions: set[str] | None = None,
        heartrate_zones: Zones | None = None,
        power_zones: Zones | None = None,
        cadence_zones: Zones | None = None,
        timezone: tzinfo | None = None,
    ) -> None:
        """Load a .json file that conforms to a supported geojson format. Currently
        the GeoJsonTrack supports:
        1. LineString + Arrays
        2. Collection of Points

        :param source: Path or byte representation of the json file
        :param stopped_speed_threshold: Minium speed required for a point to be count
            as moving, defaults to 1
        :param max_speed_percentile: Points with speed outside of the percentile are not
            counted when analyzing the track, defaults to 95
        :param allow_empty_spatial: Allow geojson files without spatial values. If true,
            will generate the track with a fixed location (see. fallback_coordinates)
        :param fallback_coordinates: Coordinates to be used if the geojson file
            does not contain spatial data, defaults to (0.0, 0.0)
        :param heartrate_zones: Optional heartrate Zones, defaults to None
        :param power_zones: Optional power Zones, defaults to None
        :param cadence_zones: Optional cadence Zones, defaults to None
        :param timezone: Timezone to attach to timestamps without an offset
        """
        from geo_track_analyzer.utils.geojson import read_raw_data

        super().__init__(
            stopped_speed_threshold=stopped_speed_threshold,
            max_speed_percentile=max_speed_percentile,
            require_data_extensions=require_data_extensions,
            heartrate_zones=heartrate_zones,
            power_zones=power_zones,
            cadence_zones=cadence_zones,
            timezone=timezone,
        )

        if isinstance(source, dict):
            raw_data = source
        elif isinstance(source, str):
            with open(source, "r") as f:
                raw_data = json.load(f)
        else:
            with StringIO(source.decode("utf-8")) as f:
                raw_data = json.load(f)

        _track = read_raw_data(
            data=raw_data,
            allow_empty_spatial=allow_empty_spatial,
            fallback_coordinates=fallback_coordinates,
        )

        self._track = _track.track
        self._apply_timezone_to_track()
        self._update_extensions()

    @property
    def track(self) -> GPXTrack:
        return self._track
