import datetime as dt
from pathlib import Path

import peewee as pw
import pytest
from pandas.api import types as pdt

from ppg_log import db, metrics, parser
from tests import checks

SAMPLE_DATA_DIR = Path(__file__).parent / "sample_data"
BATCH_LOG_STEMS = {
    "21-04-20",
    "21-05-20",
}

DERIVED_COLS = {
    "time": pdt.is_datetime64_any_dtype,
    "elapsed_time": pdt.is_float_dtype,
    "groundspeed": pdt.is_float_dtype,
}


SAMPLE_FILEPATHS = [
    (
        Path("./21-12-13/12-17-30.CSV"),
        dt.datetime(year=2021, month=12, day=13, hour=12, minute=17, second=30),
    ),
]


@pytest.mark.parametrize(("filepath, truth_datetime"), SAMPLE_FILEPATHS)
def test_logpath2datetime(filepath: Path, truth_datetime: dt.datetime) -> None:
    assert parser.logpath2datetime(filepath) == truth_datetime


def test_log_parse() -> None:
    sample_flight_log = SAMPLE_DATA_DIR / "21-04-20.CSV"
    flight_data = parser.load_flysight(sample_flight_log)

    # Check that derived columns are calculated and with correct dtype
    for col_name, pd_type_check in DERIVED_COLS.items():
        checks.is_col(flight_data, col_name)
        checks.is_dtype(flight_data, col_name, pd_type_check)


@pytest.fixture
def v2_day(tmp_path: Path) -> Path:
    day = tmp_path / "24-04-20"
    for start in ("04-20-00", "10-10-00"):
        folder = day / start
        folder.mkdir(parents=True)
        (folder / "SENSOR.CSV").write_text("not a GPS track")
        (folder / "TRACK.CSV").write_text(
            "$FLYS,1\n"
            "$VAR,FIRMWARE_VER,v2024.05.25\n"
            "$VAR,DEVICE_ID,test-device\n"
            "$VAR,SESSION_ID,test-session\n"
            "$COL,GNSS,time,lat,lon,hMSL,velN,velE,velD,hAcc,vAcc,sAcc,numSV\n"
            "$UNIT,GNSS,,deg,deg,m,m/s,m/s,m/s,m,m,m/s,\n"
            "$DATA\n"
            f"$GNSS,2024-04-20T{start.replace('-', ':')}.000Z,0,0,100,3,4,0,1,1,1,8\n"
            f"$GNSS,2024-04-20T{start.replace('-', ':')}.500Z,0,0,101,0,0,0,1,1,1,8\n"
        )

    return day


def test_v2_tracks(v2_day: Path) -> None:
    logs = parser.batch_load_flysight(v2_day, pattern="**/*.CSV")
    assert set(logs["24-04-20"]) == {"04-20-00", "10-10-00"}
    track = logs["24-04-20"]["04-20-00"]
    assert track["elapsed_time"].tolist() == [0.0, 0.5]
    assert track["groundspeed"].tolist() == [5.0, 0.0]
    assert pdt.is_datetime64_any_dtype(track["time"])

    flights = metrics.batch_process(v2_day, log_pattern="**/*.CSV")
    assert sorted(log.log_datetime for log in flights) == [
        dt.datetime(2024, 4, 20, 4, 20),
        dt.datetime(2024, 4, 20, 10, 10),
    ]
    track_path = v2_day / "10-10-00" / "TRACK.CSV"
    assert parser.logpath2datetime(track_path) == dt.datetime(2024, 4, 20, 10, 10)


def test_v2_batch_ignores_events_and_processed_exports(v2_day: Path) -> None:
    session = v2_day / "10-10-00"
    (session / "EVENT.CSV").write_text(
        "$FLYS,1\n$VAR,DEVICE_ID,test-device\n$COL,EVNT,time,description\n$UNIT,EVNT,s,\n$DATA\n"
    )
    (session / "archive.CSV").mkdir()
    export = session / "device" / "session"
    export.mkdir(parents=True)
    (export / "device_info.json").write_text("{}")
    (export / "IMU.CSV").write_text("accelerometer data")
    (export / "TRACK.CSV").write_text("processed track")

    logs = parser.batch_load_flysight(v2_day, pattern="**/*.CSV")
    assert set(logs["24-04-20"]) == {"04-20-00", "10-10-00"}
    assert len(metrics.batch_process(v2_day, log_pattern="**/*.CSV")) == 2


def test_v2_relative_paths_preserve_session_dates(
    v2_day: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(v2_day)
    flights = metrics.batch_process(Path("."), log_pattern="*/TRACK.CSV")
    database = pw.SqliteDatabase(":memory:")
    with database.bind_ctx([db.FlightLogEntry]), database:
        database.create_tables([db.FlightLogEntry])
        db.bulk_insert(flights)
        assert sorted(row.flight_datetime for row in db.FlightLogEntry.select()) == [
            dt.datetime(2024, 4, 20, 4, 20),
            dt.datetime(2024, 4, 20, 10, 10),
        ]

    monkeypatch.chdir(v2_day / "04-20-00")
    assert parser.logpath2datetime(Path("TRACK.CSV")) == dt.datetime(2024, 4, 20, 4, 20)


@pytest.mark.parametrize("empty", ["", "$DATA\n", "$DATA\n\n"])
def test_v2_batch_skips_empty_tracks(
    v2_day: Path, empty: str, capsys: pytest.CaptureFixture
) -> None:
    track = v2_day / "04-20-00" / "TRACK.CSV"
    header = track.read_text().split("$DATA")[0]
    track.write_text(header + empty if empty else "")

    logs = parser.batch_load_flysight(v2_day, pattern="**/*.CSV")
    assert set(logs["24-04-20"]) == {"10-10-00"}
    flights = metrics.batch_process(v2_day, log_pattern="*/TRACK.CSV")
    assert [log.log_datetime for log in flights] == [dt.datetime(2024, 4, 20, 10, 10)]
    assert f"Skipping empty track: {track}" in capsys.readouterr().out

    track.write_text("")
    (v2_day / "10-10-00" / "TRACK.CSV").write_text("")
    assert metrics.batch_process(v2_day, log_pattern="**/*.CSV", verbose=False) == []
    assert capsys.readouterr().out == ""


def test_v2_batch_keeps_malformed_tracks_for_validation(v2_day: Path) -> None:
    track = v2_day / "04-20-00" / "TRACK.CSV"
    track.write_text("invalid header\n")
    assert track in parser.iter_log_files(v2_day, "**/*.CSV")
    track.write_text("$DATA\ninvalid sample\n")
    assert track in parser.iter_log_files(v2_day, "**/*.CSV")


def test_gpx_keeps_directory_date_and_metadata_time(tmp_path: Path) -> None:
    day = tmp_path / "24-04-20"
    day.mkdir()
    log = day / "local.GPX"
    log.write_text(
        "<gpx><metadata><time>2024-04-20T10:10:00Z</time></metadata><trk><trkseg>"
        '<trkpt lat="1" lon="2"><time>2024-04-20T10:10:00Z</time><ele>100</ele>'
        "<extensions><speed>0</speed></extensions></trkpt></trkseg></trk></gpx>"
    )
    flight = metrics.process_log(log, classify_segments=False)
    assert flight.log_datetime == dt.datetime(2024, 4, 20, 10, 10)


def test_batch_log_parse() -> None:
    sample_log_pattern = "21*.CSV"  # Limit to a subset of the sample data
    flight_logs = parser.batch_load_flysight(SAMPLE_DATA_DIR, pattern=sample_log_pattern)

    # Check top level dir name
    assert "sample_data" in flight_logs

    # Check that the log files are loaded & keyed correctly
    assert set(flight_logs["sample_data"]) == BATCH_LOG_STEMS
