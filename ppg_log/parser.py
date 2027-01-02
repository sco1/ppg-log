from __future__ import annotations

import datetime as dt
import os
import typing as t
import xml.etree.ElementTree as ETree
from collections import defaultdict
from pathlib import Path

import pandas as pd
from pyflysight.flysight_proc import parse_v2_track_data

N_HEADER_LINES = 2


def _calc_derived_vals(flight_log: pd.DataFrame, skip_gs: bool = False) -> pd.DataFrame:
    """
    Calculate derived columns from the provided flight log data.

    The following derived columns are added to the output `DataFrame`:
        * `elapsed_time`
        * `groundspeed` (m/s)

    If the `skip_gs` flag is `True`, groundspeed is assumed to already be present (e.g. Gaggle logs)
    and is not recalculated.
    """
    flight_log["time"] = pd.to_datetime(flight_log["time"])
    flight_log["elapsed_time"] = (flight_log["time"] - flight_log["time"][0]).dt.total_seconds()

    if not skip_gs:
        flight_log["groundspeed"] = (flight_log["velN"] ** 2 + flight_log["velE"] ** 2).pow(1 / 2)

    return flight_log


def log_date_time(filepath: Path) -> tuple[str, str]:
    """Return the date and time from a V1 filename or a V2 session directory."""
    # Preserve the session folders even when running from inside one of them.
    filepath = Path(os.path.abspath(filepath))
    if filepath.name.upper() == "TRACK.CSV":
        return filepath.parent.parent.name, filepath.parent.name
    return filepath.parent.stem, filepath.stem


def _empty_v2_track(path: Path) -> bool:
    """Check for an empty data section without loading the full track."""
    if path.stat().st_size == 0:
        return True

    with path.open("rb") as stream:
        for line in stream:
            if line.startswith(b"$DATA"):
                return not any(row.strip() for row in stream)

    # Let pyflysight report a missing data marker.
    return False


def iter_log_files(top_dir: Path, pattern: str, *, verbose: bool = False) -> t.Iterator[Path]:
    """Exclude FlySight V2 companion streams, empty tracks and exports from batch input."""
    for path in top_dir.glob(pattern):
        if path.name.upper() in {"EVENT.CSV", "SENSOR.CSV"}:
            continue
        # pyflysight also writes a processed TRACK.CSV alongside device_info.json.
        if path.suffix.upper() == ".CSV" and (path.parent / "device_info.json").is_file():
            continue
        if not path.is_file():
            continue
        if path.name.upper() == "TRACK.CSV" and _empty_v2_track(path):
            if verbose:
                print(f"Skipping empty track: {path}")
            continue
        yield path


def load_flysight(filepath: Path, n_header_lines: int = N_HEADER_LINES) -> pd.DataFrame:
    """
    Parse the provided FlySight log into a `DataFrame`.

    V2 TRACK.CSV files are parsed by pyflysight, including the two derived columns below.
    V1 logs are assumed to contain 2 header rows, one for labels and the other for units. By
    default, the units row is discarded.

    The following derived columns are added to the output `DataFrame`:
        * `elapsed_time`
        * `groundspeed` (m/s)
    """
    if filepath.name.upper() == "TRACK.CSV":
        track, _ = parse_v2_track_data(filepath)
        # Converting via Python columns keeps PyArrow optional.
        return pd.DataFrame(track.to_dict(as_series=False))

    flight_log = pd.read_csv(filepath, header=0, skiprows=range(1, n_header_lines))
    flight_log = _calc_derived_vals(flight_log)

    return flight_log


def batch_load_flysight(
    top_dir: Path, pattern: str = r"*.CSV"
) -> dict[str, dict[str, pd.DataFrame]]:
    """
    Batch parse a directory of FlySight logs into a dictionary of `DataFrame`s.

    The result is keyed by date, then time. V1 logs use YY-MM-DD/HH-MM-SS.CSV, while V2
    sessions use YY-MM-DD/HH-MM-SS/TRACK.CSV alongside a separate SENSOR.CSV.

    Log file discovery is not recursive by default, the `pattern` kwarg can be adjusted to support
    a recursive glob.

    NOTE: File case sensitivity is deferred to the OS; `pattern` is passed to glob as-is so matches
    may or may not be case-sensitive.
    """
    parsed_logs: dict[str, dict[str, pd.DataFrame]] = defaultdict(dict)
    for log_file in iter_log_files(top_dir, pattern):
        log_date, log_time = log_date_time(log_file)
        parsed_logs[log_date][log_time] = load_flysight(log_file)

    return parsed_logs


class GaggleTrack(t.TypedDict):  # noqa: D101
    time: list[str]
    lat: list[float]
    lon: list[float]
    hMSL: list[float]
    groundspeed: list[float]


def _validated_get(point: ETree.Element, attribute: str) -> str:
    """Attempt to get the specified attribute from a GPX trackpoint and raise if not found."""
    val = point.get(attribute)
    if not val:
        raise ValueError(f"Could not locate attribute '{attribute}' for the current trackpoint.")

    return val


def _validated_find_text(point: ETree.Element, element: str) -> str:
    """Attempt to get the specified element text from a GPX trackpoint and raise if not found."""
    subelement = point.find(element)
    if subelement is None:
        raise ValueError(f"Could not locate element '{element}' for the current trackpoint.")

    if not subelement.text:
        raise ValueError(f"Subelement '{element}' has no text data.")

    return subelement.text


def load_gaggle(filepath: Path) -> tuple[pd.DataFrame, dt.datetime]:
    """
    Parse the provided Gaggle GPX log into a `DataFrame`.

    The log's UTC timestamp is also parsed from the GPX file and returned. By default, Gaggle uses
    local time in its file naming convention, so the UTC timestamp needs to be extracted from the
    log itself.

    Gaggle's GPX files contain a subset of the information that a Flysight provides, but still
    contains enough information to conduct the downstream metrics calculations.
    """
    tree = ETree.parse(filepath)
    root = tree.getroot()

    log_datetime = dt.datetime.fromisoformat(_validated_find_text(root, "metadata/time"))

    flight_log = GaggleTrack(time=[], lat=[], lon=[], hMSL=[], groundspeed=[])
    points = root.findall(".*//trkseg/trkpt")
    for point in points:
        flight_log["lat"].append(float(_validated_get(point, "lat")))
        flight_log["lon"].append(float(_validated_get(point, "lon")))
        flight_log["time"].append(_validated_find_text(point, "time"))
        flight_log["hMSL"].append(float(_validated_find_text(point, "ele")))
        flight_log["groundspeed"].append(float(_validated_find_text(point, "extensions/speed")))

    flight_df = pd.DataFrame(flight_log)
    flight_df = _calc_derived_vals(flight_df, skip_gs=True)

    return flight_df, log_datetime


def logpath2datetime(log_filepath: Path) -> dt.datetime:
    """
    Generate a `datetime` instance from the provided FlySight log filepath.

    Accept both the V1 file layout and the V2 session directory layout.
    """
    datestr = "_".join(log_date_time(log_filepath))
    return dt.datetime.strptime(datestr, r"%y-%m-%d_%H-%M-%S")
