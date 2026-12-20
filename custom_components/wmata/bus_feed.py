"""Bus arrivals from WMATA's GTFS-Realtime feed, read without a protobuf library.

WMATA stopped answering NextBusService jPredictions on December 9, 2026, when a
bus stop's GTFS stop_id became its 7-digit stop code. The TripUpdates feed lists
every predicted arrival on the network, so one download serves every stop.
"""

from __future__ import annotations

import csv
import io
import zipfile

# Field numbers from gtfs-realtime.proto.
FEED_ENTITY = 2  # FeedMessage.entity
ENTITY_TRIP_UPDATE = 3  # FeedEntity.trip_update
UPDATE_TRIP, UPDATE_STOP_TIME, UPDATE_VEHICLE = 1, 2, 3  # TripUpdate
TRIP_ID, TRIP_RELATIONSHIP, TRIP_ROUTE, TRIP_DIRECTION = 1, 4, 5, 6
VEHICLE_ID = 1
STOP_ARRIVAL, STOP_DEPARTURE, STOP_ID, STOP_RELATIONSHIP = 2, 3, 4, 5
EVENT_TIME = 2  # StopTimeEvent.time
TRIP_CANCELED = 3
STOP_SKIPPED, STOP_NO_DATA = 1, 2


def _varint(data: bytes, pos: int) -> tuple[int, int]:
    result = shift = 0
    while shift < 70:
        if pos >= len(data):
            raise ValueError("Truncated bus feed")
        byte = data[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, pos
        shift += 7
    raise ValueError("Malformed bus feed")


def _fields(data: bytes):
    """Yield (field number, value); nested messages and strings stay bytes."""
    pos = 0
    while pos < len(data):
        key, pos = _varint(data, pos)
        number, wire = key >> 3, key & 7
        if wire == 0:
            value, pos = _varint(data, pos)
        elif wire == 2:
            size, pos = _varint(data, pos)
            value, pos = data[pos : pos + size], pos + size
        elif wire in (1, 5):
            size = 8 if wire == 1 else 4
            value, pos = data[pos : pos + size], pos + size
        else:
            raise ValueError("Malformed bus feed")
        if pos > len(data):
            raise ValueError("Truncated bus feed")
        yield number, value


def _text(value: bytes) -> str:
    return value.decode("utf-8", "replace")


def _event_time(event: bytes) -> int | None:
    return next((v for n, v in _fields(event) if n == EVENT_TIME and v), None)


def _trip_update(update: bytes, stops: dict[str, list[dict]]):
    trip: dict = {"route": None, "direction": None, "trip": None, "vehicle": None}
    stop_times = []
    for number, value in _fields(update):
        if number == UPDATE_TRIP:
            for field, item in _fields(value):
                if field == TRIP_ID:
                    trip["trip"] = _text(item)
                elif field == TRIP_ROUTE:
                    trip["route"] = _text(item)
                elif field == TRIP_DIRECTION:
                    trip["direction"] = str(item)
                elif field == TRIP_RELATIONSHIP and item == TRIP_CANCELED:
                    return
        elif number == UPDATE_VEHICLE:
            trip["vehicle"] = next(
                (_text(v) for n, v in _fields(value) if n == VEHICLE_ID), None
            )
        elif number == UPDATE_STOP_TIME:
            stop_times.append(value)
    for value in stop_times:
        stop = arrival = departure = None
        for field, item in _fields(value):
            if field == STOP_ID:
                stop = _text(item)
            elif field == STOP_ARRIVAL:
                arrival = _event_time(item)
            elif field == STOP_DEPARTURE:
                departure = _event_time(item)
            elif field == STOP_RELATIONSHIP and item in (STOP_SKIPPED, STOP_NO_DATA):
                stop = None
                break
        when = arrival or departure
        if stop and when:
            stops.setdefault(stop, []).append({**trip, "time": when})


def arrivals_by_stop(feed: bytes) -> dict[str, list[dict]]:
    """Index a TripUpdates feed by stop_id; cancelled and skipped stops are left out."""
    stops: dict[str, list[dict]] = {}
    for number, entity in _fields(feed):
        if number == FEED_ENTITY:
            for field, update in _fields(entity):
                if field == ENTITY_TRIP_UPDATE:
                    _trip_update(update, stops)
    return stops


def predictions(arrivals: list[dict], headsigns: dict[str, str], now: float):
    """Rows in jPredictions' shape, so boards and journeys need no changes."""
    return [
        {
            "Minutes": int((a["time"] - now) // 60),
            "RouteID": a["route"],
            "DirectionText": headsigns.get(a["trip"]),
            "DirectionNum": a["direction"],
            "VehicleID": a["vehicle"],
            "TripID": a["trip"],
        }
        for a in sorted(arrivals, key=lambda a: a["time"])
        if a["time"] >= now
    ]


def bus_headsigns(content: bytes) -> dict[str, str]:
    """Trip headsigns from the static timetable's trips.txt."""
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        with archive.open("trips.txt") as raw:
            rows = csv.DictReader(io.TextIOWrapper(raw, encoding="utf-8-sig"))
            return {
                row["trip_id"]: row["trip_headsign"].strip()
                for row in rows
                if row.get("trip_id") and (row.get("trip_headsign") or "").strip()
            }
