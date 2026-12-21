"""Asynchronous WMATA API client. Credentials only travel in HTTPS headers."""

from __future__ import annotations

import asyncio
import csv
import math
import re
import zipfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any

import aiohttp

from .alerts import bus_alert, rail_alert, unit_outage
from .bus_feed import arrivals_by_stop, bus_headsigns, predictions
from .const import URL
from .schedules import ZONE, RailSchedule


class APIAuthError(Exception):
    """The API key is invalid or no longer authorized."""


class APIConnectionError(Exception):
    """The API cannot currently provide valid data."""


class InvalidLocation(Exception):
    """The station or stop does not exist."""


@dataclass
class RequestState:
    """Coordinate startup bursts and rate-limit cooldown across locations."""

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    next_request: float = 0
    blocked_until: float = 0
    stations: list[dict[str, Any]] | None = None
    stations_expiry: float = 0
    rail_times: dict[tuple[str, str], float] | None = None
    rail_times_expiry: float = 0
    rail_times_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    schedule: RailSchedule | None = None
    schedule_expiry: float = 0
    schedule_date: str = ""
    schedule_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    schedule_task: asyncio.Task | None = None
    # kind -> (expires, rows); alerts are shared by every entry on the key.
    alerts: dict[str, tuple[float, list]] = field(default_factory=dict)
    alerts_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    alert_checks: dict[str, dict[str, Any]] = field(default_factory=dict)
    bus_arrivals: dict[str, list[dict]] | None = None
    bus_arrivals_expiry: float = 0
    bus_arrivals_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    headsigns: dict[str, str] = field(default_factory=dict)
    headsigns_expiry: float = 0
    headsigns_task: asyncio.Task | None = None


class WmataApi:
    """Small client sharing Home Assistant's managed HTTP session."""

    def __init__(
        self, session: aiohttp.ClientSession, api_key: str, *, hass=None
    ) -> None:
        self.session = session
        self._hass = hass
        self.headers = {"api_key": api_key}
        if hass is None:
            self._state = RequestState()
        else:
            clients = hass.data.setdefault("wmata_request_state", {})
            digest = sha256(api_key.encode()).hexdigest()
            self._state = clients.setdefault(digest, RequestState())

    async def get(self, path: str, **params: str) -> dict[str, Any]:
        """Request JSON without exposing credentials or response bodies in errors."""
        async with self._state.lock:
            await self._pace()
            return await self._request(path, params)

    async def _pace(self):
        loop = asyncio.get_running_loop()
        if self._state.blocked_until > loop.time():
            raise APIConnectionError("WMATA API rate limit cooldown is active")
        delay = self._state.next_request - loop.time()
        if delay > 0:
            await asyncio.sleep(delay)
        self._state.next_request = loop.time() + 0.6

    def _check_status(self, response):
        if response.status in (401, 403):
            raise APIAuthError("WMATA rejected the API key")
        if response.status == 429:
            try:
                retry_after = float(response.headers.get("Retry-After", "60"))
            except (ValueError, TypeError):
                retry_after = 60
            self._state.blocked_until = asyncio.get_running_loop().time() + max(
                1, min(retry_after, 300)
            )
            raise APIConnectionError("WMATA API rate limit exceeded; retrying later")
        if response.status != 200:
            raise APIConnectionError(f"WMATA returned HTTP {response.status}")

    async def _request(self, path: str, params: dict[str, str]) -> dict[str, Any]:
        try:
            async with self.session.get(
                f"{URL}/{path}",
                headers=self.headers,
                params=params,
                timeout=aiohttp.ClientTimeout(total=20),
            ) as response:
                self._check_status(response)
                data = await response.json()
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            raise APIConnectionError("Unable to read WMATA API response") from err
        if not isinstance(data, dict):
            raise APIConnectionError("WMATA returned an invalid response")
        return data

    async def standard_routes(self) -> list[dict[str, Any]]:
        return self._items(
            await self.get("TrainPositions/StandardRoutes", contentType="json"),
            "StandardRoutes",
        )

    async def track_circuits(self) -> list[dict[str, Any]]:
        return self._items(
            await self.get("TrainPositions/TrackCircuits", contentType="json"),
            "TrackCircuits",
        )

    async def train_positions(self) -> list[dict[str, Any]]:
        return self._items(
            await self.get("TrainPositions/TrainPositions", contentType="json"),
            "TrainPositions",
        )

    async def validate_service(self, service: str) -> None:
        """Check access to every endpoint required for the selected service."""
        if service in ("train", "commute"):
            await self.stations()
        elif service == "bus":
            self._items(await self.get("Bus.svc/json/jRoutes"), "Routes")
        elif service == "map":
            routes = await self.standard_routes()
            circuits = await self.track_circuits()
            if not routes or not circuits:
                raise APIConnectionError(
                    "WMATA network metadata is temporarily unavailable"
                )
            await self.train_positions()
        else:
            raise InvalidLocation("Unknown WMATA service")

    async def stations(self) -> list[dict[str, Any]]:
        now = asyncio.get_running_loop().time()
        if self._state.stations is None or now >= self._state.stations_expiry:
            stations = self._items(
                await self.get("Rail.svc/json/jStations"), "Stations"
            )
            if any(
                not isinstance(s.get("Code"), str) or not isinstance(s.get("Name"), str)
                for s in stations
            ):
                raise APIConnectionError("WMATA returned an invalid station catalog")
            self._state.stations = stations
            self._state.stations_expiry = now + 3600
        return self._state.stations

    async def trains(self, codes: list[str]) -> list[dict[str, Any]]:
        return self._items(
            await self.get(
                "StationPrediction.svc/json/GetPrediction/" + ",".join(codes)
            ),
            "Trains",
        )

    async def rail_times(self) -> dict[tuple[str, str], float] | None:
        """Share WMATA's scheduled travel times; retry failures after five minutes."""
        async with self._state.rail_times_lock:
            now = asyncio.get_running_loop().time()
            if now < self._state.rail_times_expiry:
                return self._state.rail_times
            self._state.rail_times_expiry = now + 300
            rows = self._items(
                await self.get("Rail.svc/json/jSrcStationToDstStationInfo"),
                "StationToStationInfos",
            )
            times = {
                (row["SourceStation"], row["DestinationStation"]): row["RailTime"]
                for row in rows
                if isinstance(row.get("SourceStation"), str)
                and isinstance(row.get("DestinationStation"), str)
                and type(row.get("RailTime")) in (int, float)
                and math.isfinite(row["RailTime"])
                and 0 < row["RailTime"] <= 240
            }
            if not times:
                raise APIConnectionError("WMATA travel times are unavailable")
            self._state.rail_times = times
            self._state.rail_times_expiry = now + 86400
            return times

    async def _download(self, path: str, what: str, limit: int, timeout: int):
        # Take a turn in the request queue, then let go of it. The download can
        # run for many seconds and must not hold up every station's polling.
        async with self._state.lock:
            await self._pace()
        try:
            async with self.session.get(
                f"{URL}/{path}",
                headers=self.headers,
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as response:
                self._check_status(response)
                data = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    data.extend(chunk)
                    if len(data) > limit:
                        raise APIConnectionError(f"{what} exceeds size limit")
                return bytes(data)
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            raise APIConnectionError(f"Unable to download {what.lower()}") from err

    async def _download_rail_schedule(self):
        return await self._download(
            "gtfs/rail-gtfs-static.zip", "Rail timetable", 20000000, 40
        )

    async def _download_bus_feed(self):
        return await self._download(
            "gtfs/bus-gtfsrt-tripupdates.pb", "Bus arrivals", 10000000, 20
        )

    async def _download_bus_timetable(self):
        return await self._download(
            "gtfs/bus-gtfs-static.zip", "Bus timetable", 100000000, 120
        )

    async def _in_executor(self, func, *args):
        if self._hass is not None:
            return await self._hass.async_add_executor_job(func, *args)
        return await asyncio.to_thread(func, *args)

    def rail_schedule_ready(self) -> bool:
        """Whether today's timetable is already in memory."""
        day = datetime.now(UTC).astimezone(ZONE).date().isoformat()
        return (
            self._state.schedule is not None
            and self._state.schedule_date == day
            and asyncio.get_running_loop().time() < self._state.schedule_expiry
        )

    @property
    def rail_schedule_pending(self) -> bool:
        """A timetable download is already running for this API key."""
        task = self._state.schedule_task
        return self._state.schedule_lock.locked() or (
            task is not None and not task.done()
        )

    def rail_schedule_nowait(self):
        """Return a cached timetable and load a missing one in the background."""
        if self.rail_schedule_pending:
            return None
        if self.rail_schedule_ready():
            return self._state.schedule
        day = datetime.now(UTC).astimezone(ZONE).date().isoformat()
        # rail_schedule records a five-minute retry delay even on failure.
        if (
            self._state.schedule_date == day
            and asyncio.get_running_loop().time() < self._state.schedule_expiry
        ):
            return None
        if self._hass is not None:
            self._state.schedule_task = self._hass.async_create_background_task(
                self._load_schedule_background(), "wmata rail timetable cache"
            )
        else:
            self._state.schedule_task = asyncio.create_task(
                self._load_schedule_background()
            )
        return None

    async def _load_schedule_background(self):
        try:
            await self.rail_schedule()
        except (APIAuthError, APIConnectionError):
            # Live predictions remain usable; the next request honours backoff.
            pass

    async def rail_schedule(self):
        """Cache official schedules per subscription; parsing never blocks HA."""
        async with self._state.schedule_lock:
            now = asyncio.get_running_loop().time()
            day = datetime.now(UTC).astimezone(ZONE).date().isoformat()
            if now < self._state.schedule_expiry and self._state.schedule_date == day:
                return self._state.schedule
            self._state.schedule_date = day
            self._state.schedule_expiry = now + 300
            content = await self._download_rail_schedule()
            try:
                if self._hass is not None:
                    schedule = await self._hass.async_add_executor_job(
                        RailSchedule, content
                    )
                else:
                    schedule = await asyncio.to_thread(RailSchedule, content)
            except (
                ValueError,
                KeyError,
                OSError,
                UnicodeError,
                zipfile.BadZipFile,
                csv.Error,
            ) as err:
                raise APIConnectionError("Unable to read rail timetable") from err
            self._state.schedule = schedule
            self._state.schedule_expiry = now + 21600
            return schedule

    def alert_status(self, kind) -> dict[str, Any]:
        """Last successful check and whether the latest attempt failed."""
        return dict(
            self._state.alert_checks.get(kind, {"updated_at": None, "stale": True})
        )

    async def _alerts(self, kind, path, key, parse, ttl) -> list[dict[str, Any]]:
        """Advisory data: never raises, and keeps the last answer on failure."""
        async with self._state.alerts_lock:
            now = asyncio.get_running_loop().time()
            expires, rows = self._state.alerts.get(kind, (0, []))
            if now < expires:
                return rows
            try:
                fresh = [
                    alert
                    for alert in map(parse, self._items(await self.get(path), key))
                    if alert
                ]
            except APIConnectionError:
                # Try again in a minute, showing what was last known.
                self._state.alert_checks[kind] = {
                    **self.alert_status(kind),
                    "stale": True,
                }
                self._state.alerts[kind] = (now + 60, rows)
                return rows
            except APIAuthError:
                # A key without the Incidents product still gets its arrivals.
                self._state.alert_checks[kind] = {
                    **self.alert_status(kind),
                    "stale": True,
                }
                self._state.alerts[kind] = (now + 900, rows)
                return rows
            self._state.alert_checks[kind] = {
                "updated_at": datetime.now(UTC).isoformat(),
                "stale": False,
            }
            self._state.alerts[kind] = (now + ttl, fresh)
            return fresh

    async def rail_alerts(self) -> list[dict[str, Any]]:
        return await self._alerts(
            "rail", "Incidents.svc/json/Incidents", "Incidents", rail_alert, 60
        )

    async def bus_alerts(self) -> list[dict[str, Any]]:
        return await self._alerts(
            "bus", "Incidents.svc/json/BusIncidents", "BusIncidents", bus_alert, 60
        )

    async def unit_outages(self) -> list[dict[str, Any]]:
        """Elevators and escalators out of service, for every station at once."""
        return await self._alerts(
            "units",
            "Incidents.svc/json/ElevatorIncidents",
            "ElevatorIncidents",
            unit_outage,
            300,
        )

    async def buses(self, stop: str) -> list[dict[str, Any]]:
        """Arrivals at a stop, in jPredictions' shape, from the GTFS-Realtime feed."""
        arrivals = await self.bus_arrivals()
        return predictions(
            arrivals.get(stop, []),
            self.bus_headsigns_nowait(),
            datetime.now(UTC).timestamp(),
        )

    async def bus_arrivals(self) -> dict[str, list[dict]]:
        """Every stop's arrivals; one download serves all stops for 20 seconds."""
        async with self._state.bus_arrivals_lock:
            now = asyncio.get_running_loop().time()
            if self._state.bus_arrivals is not None and now < (
                self._state.bus_arrivals_expiry
            ):
                return self._state.bus_arrivals
            content = await self._download_bus_feed()
            try:
                arrivals = await self._in_executor(arrivals_by_stop, content)
            except ValueError as err:
                raise APIConnectionError("Unable to read bus arrivals") from err
            self._state.bus_arrivals = arrivals
            self._state.bus_arrivals_expiry = now + 20
            return arrivals

    def bus_headsigns_nowait(self) -> dict[str, str]:
        """Trip headsigns, refreshed daily in the background; empty until loaded."""
        state = self._state
        loop = asyncio.get_running_loop()
        idle = state.headsigns_task is None or state.headsigns_task.done()
        if idle and loop.time() >= state.headsigns_expiry:
            # Retry a failed download after five minutes, not on every poll.
            state.headsigns_expiry = loop.time() + 300
            if self._hass is not None:
                state.headsigns_task = self._hass.async_create_background_task(
                    self._load_headsigns(), "wmata bus timetable cache"
                )
            else:
                state.headsigns_task = asyncio.create_task(self._load_headsigns())
        return state.headsigns

    async def _load_headsigns(self):
        try:
            content = await self._download_bus_timetable()
            headsigns = await self._in_executor(bus_headsigns, content)
        except (
            APIAuthError,
            APIConnectionError,
            ValueError,
            KeyError,
            OSError,
            UnicodeError,
            zipfile.BadZipFile,
            csv.Error,
        ):
            # Arrivals still show; the destination fills in on a later try.
            return
        self._state.headsigns = headsigns
        self._state.headsigns_expiry = asyncio.get_running_loop().time() + 86400

    async def nearby_stops(
        self, latitude: float, longitude: float, radius: int
    ) -> list[dict[str, Any]]:
        """List bus stops within a radius in metres, dropping unusable rows."""
        stops = self._items(
            await self.get(
                "Bus.svc/json/jStops",
                Lat=f"{latitude:.4f}",
                Lon=f"{longitude:.4f}",
                Radius=str(radius),
            ),
            "Stops",
        )
        return [
            stop
            for stop in stops
            if isinstance(stop.get("StopID"), str)
            and re.fullmatch(r"\d{7}", stop["StopID"])
            and isinstance(stop.get("Name"), str)
            and all(
                type(stop.get(key)) in (int, float) and math.isfinite(stop[key])
                for key in ("Lat", "Lon")
            )
        ]

    async def stop_info(self, stop: str) -> dict[str, Any]:
        """Stop metadata includes served routes even without live predictions."""
        data = await self.get("Bus.svc/json/jStopSchedule", StopID=stop)
        info = data.get("Stop")
        if not isinstance(info, dict) or not info.get("Name"):
            raise InvalidLocation("Unknown bus stop")
        routes = info.get("Routes")
        return {
            "Name": str(info["Name"]),
            "Routes": [r for r in routes if isinstance(r, str)]
            if isinstance(routes, list)
            else [],
        }

    async def stop_name(self, stop: str) -> str:
        return (await self.stop_info(stop))["Name"]

    @staticmethod
    def _items(data: dict[str, Any], key: str) -> list[dict[str, Any]]:
        items = data.get(key)
        if not isinstance(items, list) or any(not isinstance(i, dict) for i in items):
            raise APIConnectionError("WMATA returned an invalid prediction list")
        return items
