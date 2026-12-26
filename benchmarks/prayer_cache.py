"""Run from each checkout's root with python /path/to/benchmarks/prayer_cache.py.

Exercises actual handlers and aiohttp session construction. Only the upstream
request and Telegram reply are stubbed. Each case starts with a new city.
"""
import asyncio
from datetime import datetime
from pathlib import Path
import sys
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import patch

import aiohttp
import dotenv
import pytz

sys.path.insert(0, str(Path.cwd()))
with patch.object(dotenv, "load_dotenv"):
    import bot


class Response:
    status = 200

    def __init__(self, date):
        self.date = date

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        pass

    async def json(self):
        return {"code": 200, "data": {
            "date": {"readable": self.date, "gregorian": {"date": self.date}},
            "meta": {"timezone": "UTC"},
            "timings": {"Fajr": "05:00", "Dhuhr": "12:15", "Asr": "15:30",
                        "Maghrib": "18:00", "Isha": "19:00"},
        }}


async def measure(name, count, delay_ms, cities=1, late=False,
                  drop=False, burst=False, reply_ms=0):
    calls = replies = errors = 0

    async def request(session, method, url, *, params, **kwargs):
        nonlocal calls
        calls += 1
        fail = drop and calls == 1
        await asyncio.sleep(delay_ms / 1000)
        if fail:
            raise aiohttp.ServerDisconnectedError()
        return Response(params.get("date") or str(url).rsplit("/", 1)[-1])

    async def reply(text):
        nonlocal replies, errors
        if reply_ms:
            await asyncio.sleep(reply_ms / 1000)
        replies += 1
        errors += text.startswith("Error")

    async def command(i):
        uid = i + 1
        bot.save_user_location(uid, f"{name}{i % cities}", "RU")
        update = SimpleNamespace(effective_user=SimpleNamespace(id=uid),
                                 message=SimpleNamespace(reply_text=reply))
        handler = bot.next_prayer if late or i % 2 else bot.today
        try:
            await handler(update, None)
        except aiohttp.ServerDisconnectedError:
            if not drop:
                raise

    now = datetime.now(pytz.utc).replace(hour=21 if late else 10)
    with patch.object(aiohttp.ClientSession, "_request", request), \
            patch.object(bot, "get_current_time_in_timezone", return_value=now):
        start = perf_counter()
        if burst:
            await asyncio.gather(*(command(i) for i in range(count)))
        else:
            for i in range(count):
                await command(i)
        elapsed = (perf_counter() - start) * 1000
    print(f"{name:12} {count:5} commands @ {delay_ms:3} ms  {calls:5} requests"
          f"  {replies:5} replies ({errors} errors)  {elapsed:8.2f} ms", flush=True)


async def main():
    await measure("same", 32, 50)
    await measure("slow", 16, 300)
    await measure("after Isha", 16, 50, late=True)
    await measure("distinct", 32, 50, cities=32)
    await measure("disconnect", 3, 100, drop=True)
    await measure("burst", 1000, 50, burst=True)
    await measure("slow reply", 16, 100, reply_ms=100)
    await measure("shared city", 10000, 0)
    await measure("10k cities", 10000, 0, cities=10000)
    print("Final cached schedules:", len(getattr(bot.api, "_prayer_cache", {})))


if __name__ == "__main__":
    asyncio.run(main())
