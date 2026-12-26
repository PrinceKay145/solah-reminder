import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

import aiohttp

import api


class Response:
    status = 200

    def __init__(self):
        self.payload = {"code": 200, "data": {
            "date": {"readable": "01 Jan 2026"},
            "timings": {"Fajr": "05:00", "Dhuhr": "12:15", "Asr": "15:30",
                        "Maghrib": "18:00", "Isha": "19:00"},
            "meta": {"timezone": "UTC"},
        }}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        pass

    async def json(self):
        return self.payload


class PrayerCacheTests(IsolatedAsyncioTestCase):
    def setUp(self):
        api._prayer_cache.clear()
        self.addCleanup(api._prayer_cache.clear)
        client = patch.object(aiohttp.ClientSession, "_request", return_value=Response())
        self.request = client.start()
        self.addCleanup(client.stop)

    async def test_independent_results_and_full_key(self):
        first = await api.get_prayer_times("A", "RU")
        first["timings"]["Fajr"] = "11:00"
        first["location"] = "changed"
        second = await api.get_prayer_times("A", "RU")
        self.assertEqual(second["timings"]["Fajr"], "05:00")
        self.assertEqual(second["location"], "A, RU")
        self.assertEqual(self.request.await_count, 1)
        await api.get_prayer_times("B", "RU")
        await api.get_prayer_times("A", "DE")
        await api.get_prayer_times("A", "RU", method=3)
        await api.get_prayer_times("A", "RU", date="02-01-2099")
        self.assertEqual(self.request.await_count, 5)

    async def test_cached_schedule_still_recalculates_next_prayer(self):
        with patch("dotenv.load_dotenv"):
            import bot

        reply = AsyncMock()
        update = SimpleNamespace(effective_user=SimpleNamespace(id=876),
                                 message=SimpleNamespace(reply_text=reply))
        times = [datetime(2026, 1, 1, hour, tzinfo=timezone.utc) for hour in (11, 13)]
        with patch.object(bot, "get_current_time_in_timezone", side_effect=times):
            await bot.next_prayer(update, None)
            await bot.next_prayer(update, None)
        self.assertIn("Dhuhr at 12:15 Today (in 1h 15m)", reply.await_args_list[0].args[0])
        self.assertIn("Asr at 15:30 Today (in 2h 30m)", reply.await_args_list[1].args[0])
        self.assertEqual(self.request.await_count, 1)

    async def test_default_date_changes_at_midnight(self):
        with patch.object(api, "local_date") as clock:
            clock.today.side_effect = [datetime(2026, 1, 1).date(), datetime(2026, 1, 2).date()]
            await api.get_prayer_times("A", "RU")
            await api.get_prayer_times("A", "RU", date="01-01-2026")
            await api.get_prayer_times("A", "RU")
        urls = [call.args[1] for call in self.request.await_args_list]
        endpoint = "https://api.aladhan.com/v1/timingsByCity/"
        self.assertEqual(urls, [endpoint + "01-01-2026", endpoint + "02-01-2026"])

    async def test_rejects_wrong_day_and_retries(self):
        wrong, right = Response(), Response()
        wrong.payload["data"]["date"]["gregorian"] = {"date": "31-12-2025"}
        right.payload["data"]["date"]["gregorian"] = {"date": "01-01-2026"}
        self.request.side_effect = [wrong, right]
        self.assertIn("error", await api.get_prayer_times("A", "RU", date="01-01-2026"))
        for _ in range(2):
            result = await api.get_prayer_times("A", "RU", date="01-01-2026")
            self.assertEqual(result["date"], "01 Jan 2026")
        self.assertEqual(self.request.await_count, 2)

    async def test_lru_and_expiry(self):
        with patch.object(api, "_CACHE_SIZE", 2), patch.object(api, "monotonic") as now:
            now.return_value = 0
            for city in "ABACAB":
                await api.get_prayer_times(city, "RU")
            self.assertEqual(len(api._prayer_cache), 2)
            cities = [call.kwargs["params"]["city"] for call in self.request.await_args_list]
            self.assertEqual(cities, list("ABCB"))
            now.return_value = api._CACHE_TTL
            await api.get_prayer_times("A", "RU")
            self.assertEqual(self.request.await_count, 5)

    async def test_bad_responses_do_not_poison_subsequent_requests(self):
        unavailable, invalid, missing, malformed, zone = [Response() for _ in range(5)]
        unavailable.status = 503
        invalid.payload["code"] = 400
        del missing.payload["data"]["timings"]["Isha"]
        malformed.payload["data"]["timings"]["Fajr"] = "25:00"
        zone.payload["data"]["meta"]["timezone"] = "No/Such_Zone"
        failures = [unavailable, invalid, missing, malformed, zone, ValueError(),
                    aiohttp.ServerDisconnectedError(), asyncio.TimeoutError()]
        self.request.side_effect = failures + [Response()]
        for _ in failures:
            self.assertIn("error", await api.get_prayer_times("A", "RU"))
        for _ in range(2):
            self.assertIn("timings", await api.get_prayer_times("A", "RU"))
        self.assertEqual(self.request.await_count, len(failures) + 1)

    async def test_cancelling_one_caller_does_not_cancel_shared_fetch(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def delayed(*args, **kwargs):
            started.set()
            await release.wait()
            return Response()

        self.request.side_effect = delayed
        first = asyncio.create_task(api.get_prayer_times("A", "RU"))
        await asyncio.wait_for(started.wait(), timeout=2)
        second = asyncio.create_task(api.get_prayer_times("A", "RU"))
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        release.set()
        self.assertIn("timings", await second)
        self.assertEqual(self.request.await_count, 1)
        self.assertFalse(api._inflight)
