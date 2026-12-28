from datetime import datetime
from math import isfinite
from typing import Any, Callable, ClassVar, Dict, Generic, Hashable, TypeVar, Union
from xml.etree.ElementTree import Element

from gpxpy.gpx import GPXTrackPoint
from pydantic import GetCoreSchemaHandler
from pydantic_core import CoreSchema, core_schema

from geo_track_analyzer.exceptions import GPXPointExtensionError

_KT = TypeVar("_KT", bound=Hashable)
_VT = TypeVar("_VT")


class BackFillExtensionDict(dict[_KT, list[_VT | None]], Generic[_KT, _VT]):
    _rows = 0

    def __missing__(self, key: _KT) -> list[_VT | None]:
        value: list[_VT | None] = []
        if self and key not in self:
            value = [None] * min(len(v) for v in self.values())
        self[key] = value
        return value

    def fill(self, data: dict[_KT, _VT | None]) -> None:
        # Count even the records before the first extension appears.
        for key in data:
            if key not in self:
                self[key] = [None] * self._rows
        for key, values in self.items():
            values.append(data.get(key))
        self._rows += 1


class ExtensionFieldElement(Element):
    def __init__(self, name: str, text: str | None) -> None:
        super().__init__(name)
        self.text = text


def get_extended_track_point(
    lat: float,
    lng: float,
    ele: None | float,
    timestamp: None | datetime,
    extensions: Dict[str, Union[str, float, int]],
) -> GPXTrackPoint:
    """
    Create a GPXTrackPoint with extended data fields.

    :param lat: Latitude of the track point.
    :param lng: Longitude of the track point.
    :param ele: Elevation of the track point (None if not available).
    :param timestamp: Timestamp of the track point (None if not available).
    :param extensions: Dictionary of extended data fields (key-value pairs).

    :return: GPXTrackPoint with specified attributes and extended data fields.
    """
    this_point = GPXTrackPoint(lat, lng, elevation=ele, time=timestamp)
    for key, value in extensions.items():
        this_point.extensions.append(
            ExtensionFieldElement(name=key, text=None if value is None else str(value))
        )

    return this_point


_GARMIN_CADENCE_TAGS = {
    f"{{{ns}}}TrackPointExtension": f"{{{ns}}}cad"
    for ns in (
        "http://www.garmin.com/xmlschemas/TrackPointExtension/v1",
        "http://www.garmin.com/xmlschemas/TrackPointExtension/v2",
    )
}


def _garmin_cadence(point: GPXTrackPoint) -> str | None:
    for ext in point.extensions:
        tag = _GARMIN_CADENCE_TAGS.get(ext.tag)
        if tag is None or not (text := ext.findtext(tag)):
            continue
        try:
            value = float(text)
        except ValueError:
            continue
        if isfinite(value) and value >= 0:
            return text.strip()
    return None


def get_extension_value(point: GPXTrackPoint, key: str) -> str:
    for ext in point.extensions:
        if ext.tag == key:
            if ext.text is None:
                raise GPXPointExtensionError(
                    "Key %s was not initilized with a value" % key
                )
            return ext.text  # type: ignore

    if key == "cadence" and (cadence := _garmin_cadence(point)) is not None:
        return cadence
    raise GPXPointExtensionError("Key %s could not be found" % key)


def get_extensions_in_points(points: list[GPXTrackPoint]) -> set[str]:
    found_extensions: set[str] = set()
    for point in points:
        found_extensions.update({str(ext.tag) for ext in point.extensions})
        if "cadence" not in found_extensions and _garmin_cadence(point) is not None:
            found_extensions.add("cadence")
    return found_extensions


def _points_eq(p1: GPXTrackPoint, p2: GPXTrackPoint) -> bool:
    base_values = (
        (p1.latitude == p2.latitude)
        and (p1.longitude == p2.longitude)
        and (p1.elevation == p2.elevation)
        and (p1.time == p2.time)
    )
    if not base_values:
        return False

    if len(p1.extensions) == 0 and len(p1.extensions) == len(p2.extensions):
        return True

    if len(p1.extensions) != len(p2.extensions):
        return False

    d1 = {e.tag: e.text for e in p1.extensions if isinstance(e, ExtensionFieldElement)}
    d2 = {e.tag: e.text for e in p2.extensions if isinstance(e, ExtensionFieldElement)}

    return d1 == d2


class GPXTrackPointAfterValidator:
    valid_float_params: ClassVar[list[str]] = [
        "latitude",
        "longitude",
        "elevation",
        "horizontal_dilution",
        "vertical_dilution",
        "position_dilution",
        "speed",
        "heartrate",
        "cadence",
        "power",
    ]
    valid_str_params: ClassVar[list[str]] = [
        "symbol",
        "comment",
        "name",
    ]
    valid_dt_params: ClassVar[list[str]] = ["time"]

    extensions: ClassVar[list[str]] = [
        "heartrate",
        "cadence",
        "power",
    ]
    extensions_type_map: ClassVar[dict[str, Callable[[str], Any]]] = {
        "heartrate": float,
        "cadence": float,
        "power": float,
    }

    @classmethod
    def __get_pydantic_core_schema__(
        cls,
        source_type: Any,
        handler: GetCoreSchemaHandler,
    ) -> CoreSchema:
        def validate_from_dict(value: dict[str, Any]) -> GPXTrackPoint:
            conv_dict: dict[str, Any] = {}
            for key, val in value.items():
                if key in cls.valid_float_params:
                    conv_dict[key] = float(val)
                elif key in cls.valid_str_params:
                    conv_dict[key] = str(val)
                elif key in cls.valid_dt_params:
                    try:
                        conv_dict[key] = datetime.fromisoformat(val)
                    except TypeError:
                        raise ValueError(
                            f"Value for {key} must valid isoformatted string"
                        )
                else:
                    raise ValueError(f"{key} is no valid parameter for GPXTrackPoint")

            pnt = GPXTrackPoint(
                **{k: v for k, v in conv_dict.items() if k not in cls.extensions}
            )
            for key, val in {
                k: v for k, v in conv_dict.items() if k in cls.extensions
            }.items():
                pnt.extensions.append(ExtensionFieldElement(name=key, text=str(val)))

            return pnt

        def dump_to_dict(
            point: GPXTrackPoint,
            supported_keys: list[str],
            extensions: list[str],
            extensions_type_map: dict[str, Callable[[str], Any]],
        ) -> dict[str, Any]:
            dump_dict = {}
            for key in supported_keys:
                if key in extensions:
                    continue
                val = getattr(point, key)
                if val:  # Ignore None and empty lists
                    dump_dict[key] = val

            if point.extensions:
                for ext in extensions:
                    try:
                        val = get_extension_value(point, ext)
                    except GPXPointExtensionError:
                        pass
                    else:
                        dump_dict[ext] = extensions_type_map[ext](val)

            return dump_dict

        from_dict_schema = core_schema.chain_schema(
            [
                core_schema.dict_schema(),
                core_schema.no_info_plain_validator_function(validate_from_dict),
            ]
        )

        keys_supported = (
            cls.valid_dt_params + cls.valid_str_params + cls.valid_float_params
        )

        return core_schema.json_or_python_schema(
            json_schema=from_dict_schema,
            python_schema=core_schema.union_schema(
                [core_schema.is_instance_schema(GPXTrackPoint), from_dict_schema]
            ),
            serialization=core_schema.plain_serializer_function_ser_schema(
                lambda instance: dump_to_dict(
                    instance, keys_supported, cls.extensions, cls.extensions_type_map
                )
            ),
        )
