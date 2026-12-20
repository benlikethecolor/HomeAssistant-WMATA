"""Bus arrivals from the GTFS-Realtime feed that replaced jPredictions."""

import asyncio
import io
import unittest
import zipfile
from unittest.mock import AsyncMock, MagicMock, patch

from custom_components.wmata.api import APIConnectionError, WmataApi
from custom_components.wmata.bus_feed import (
    arrivals_by_stop,
    bus_headsigns,
    predictions,
)
from tests import gtfs_rt

NOW = 1800000000


class FeedTest(unittest.TestCase):
    def test_arrivals_are_indexed_by_stop_with_their_trip(self):
        data = gtfs_rt.feed(
            gtfs_rt.trip(
                "t1",
                "D34",
                [
                    gtfs_rt.stop("1001195", arrival=NOW + 120),
                    gtfs_rt.stop("1001196", departure=NOW + 240),
                ],
                direction=1,
                vehicle="7034",
            )
        )
        trip = {"route": "D34", "direction": "1", "trip": "t1", "vehicle": "7034"}
        self.assertEqual(
            arrivals_by_stop(data),
            {
                "1001195": [{**trip, "time": NOW + 120}],
                "1001196": [{**trip, "time": NOW + 240}],
            },
        )

    def test_direction_zero_is_kept_and_a_missing_vehicle_is_none(self):
        data = gtfs_rt.feed(
            gtfs_rt.trip("t1", "D34", [gtfs_rt.stop("1", arrival=NOW)], direction=0)
        )
        (arrival,) = arrivals_by_stop(data)["1"]
        self.assertEqual((arrival["direction"], arrival["vehicle"]), ("0", None))

    def test_cancelled_trips_and_skipped_or_untimed_stops_are_dropped(self):
        data = gtfs_rt.feed(
            gtfs_rt.trip(
                "gone", "D34", [gtfs_rt.stop("1", arrival=NOW)], canceled=True
            ),
            gtfs_rt.trip(
                "t2",
                "D36",
                [
                    gtfs_rt.stop("2", arrival=NOW, relationship=1),
                    gtfs_rt.stop("3", arrival=NOW, relationship=2),
                    gtfs_rt.stop("4"),
                    gtfs_rt.stop("5", arrival=NOW),
                ],
            ),
        )
        self.assertEqual(list(arrivals_by_stop(data)), ["5"])

    def test_a_truncated_feed_is_an_error(self):
        data = gtfs_rt.feed(gtfs_rt.trip("t1", "D34", [gtfs_rt.stop("1", NOW)]))
        for cut in (data[:-1], data[:-3], b"\x12\xff"):
            with self.subTest(cut=cut[-4:]), self.assertRaises(ValueError):
                arrivals_by_stop(cut)

    def test_predictions_use_jpredictions_keys_and_drop_departed_buses(self):
        trip = {"route": "D34", "direction": "0", "vehicle": "7034"}
        rows = predictions(
            [
                {**trip, "trip": "later", "time": NOW + 659},
                {**trip, "trip": "gone", "time": NOW - 1},
                {**trip, "trip": "now", "time": NOW + 59},
            ],
            {"later": "Union Station"},
            NOW,
        )
        self.assertEqual(
            rows,
            [
                {
                    "Minutes": 0,
                    "RouteID": "D34",
                    "DirectionText": None,
                    "DirectionNum": "0",
                    "VehicleID": "7034",
                    "TripID": "now",
                },
                {
                    "Minutes": 10,
                    "RouteID": "D34",
                    "DirectionText": "Union Station",
                    "DirectionNum": "0",
                    "VehicleID": "7034",
                    "TripID": "later",
                },
            ],
        )

    def test_headsigns_come_from_trips_txt(self):
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as z:
            z.writestr(
                "trips.txt",
                "\ufeffroute_id,trip_id,trip_headsign\n"
                "D34,t1,Union Station \nD34,t2,\n",
            )
        self.assertEqual(bus_headsigns(archive.getvalue()), {"t1": "Union Station"})


class ApiTest(unittest.IsolatedAsyncioTestCase):
    def api(self, *feeds):
        api = WmataApi(MagicMock(), "private-key")
        api._download_bus_feed = AsyncMock(side_effect=feeds)
        api._download_bus_timetable = AsyncMock(
            side_effect=APIConnectionError("No timetable")
        )
        return api

    async def test_one_download_serves_every_stop_for_twenty_seconds(self):
        loop = asyncio.get_running_loop()
        data = gtfs_rt.feed(
            gtfs_rt.trip(
                "t1",
                "D34",
                [gtfs_rt.stop("1001195", NOW + 300), gtfs_rt.stop("1001196", NOW)],
            )
        )
        api = self.api(data, gtfs_rt.feed())
        with patch("custom_components.wmata.api.datetime") as clock:
            clock.now.return_value.timestamp.return_value = NOW
            self.assertEqual([b["Minutes"] for b in await api.buses("1001195")], [5])
            self.assertEqual(await api.buses("0000000"), [])
            api._download_bus_feed.assert_awaited_once()
            expires = api._state.bus_arrivals_expiry - loop.time()
            self.assertAlmostEqual(expires, 20, delta=1)
            api._state.bus_arrivals_expiry = 0
            self.assertEqual(await api.buses("1001195"), [])
        self.assertEqual(api._download_bus_feed.await_count, 2)

    async def test_an_unreadable_feed_is_a_connection_error(self):
        api = self.api(b"\x12\xff")
        with self.assertRaises(APIConnectionError):
            await api.buses("1001195")

    async def test_headsigns_load_in_the_background_and_retry_after_five_minutes(
        self,
    ):
        loop = asyncio.get_running_loop()
        api = self.api()
        self.assertEqual(api.bus_headsigns_nowait(), {})
        await api._state.headsigns_task
        api._download_bus_timetable.assert_awaited_once()
        # A failed download is not repeated on every poll.
        self.assertEqual(api.bus_headsigns_nowait(), {})
        api._download_bus_timetable.assert_awaited_once()
        expires = api._state.headsigns_expiry - loop.time()
        self.assertAlmostEqual(expires, 300, delta=1)
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as z:
            z.writestr("trips.txt", "trip_id,trip_headsign\nt1,Union Station\n")
        api._download_bus_timetable.side_effect = None
        api._download_bus_timetable.return_value = archive.getvalue()
        api._state.headsigns_expiry = 0
        api.bus_headsigns_nowait()
        await api._state.headsigns_task
        self.assertEqual(api.bus_headsigns_nowait(), {"t1": "Union Station"})
        expires = api._state.headsigns_expiry - loop.time()
        self.assertAlmostEqual(expires, 86400, delta=1)
        self.assertEqual(api._download_bus_timetable.await_count, 2)

    async def test_every_entry_on_a_key_shares_the_feed(self):
        hass = MagicMock()
        hass.data = {}
        hass.async_add_executor_job = lambda func, *args: asyncio.to_thread(func, *args)
        one = WmataApi(MagicMock(), "private-key", hass=hass)
        two = WmataApi(MagicMock(), "private-key", hass=hass)
        one._download_bus_feed = AsyncMock(return_value=gtfs_rt.feed())
        two._download_bus_feed = AsyncMock()
        self.assertEqual(await one.bus_arrivals(), {})
        self.assertEqual(await two.bus_arrivals(), {})
        two._download_bus_feed.assert_not_awaited()
