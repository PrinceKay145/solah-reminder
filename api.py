import asyncio
from collections import OrderedDict
from copy import deepcopy
from datetime import datetime
from time import monotonic

import aiohttp
import pytz


_CACHE_TTL = 3600
_CACHE_SIZE = 512
_prayer_cache = OrderedDict()
_inflight = {}


def _today(zone):
    today = datetime.now(zone)
    return f"{today.day:02d}-{today.month:02d}-{today.year:04d}"


async def get_prayer_times(city: str, country: str, method: int = 2, date: str = None) -> dict:
    # The provider supplies the city's timezone. Use the UTC day to discover it
    # and recheck the local day even on cache hits or after a slow request.
    day = date or _today(pytz.utc)
    schedule = await _schedule_for((city, country, method, day))
    if date or "error" in schedule:
        return schedule
    local_day = _today(pytz.timezone(schedule["timezone"]))
    if local_day != day:
        return await _schedule_for((city, country, method, local_day))
    return schedule


async def _schedule_for(key):
    cached = _prayer_cache.get(key)
    if cached:
        expiry, schedule = cached
        if monotonic() < expiry:
            _prayer_cache.move_to_end(key)
            return deepcopy(schedule)
        del _prayer_cache[key]

    # Share one fetch per key. A cancelled handler must not cancel other waiters.
    loop = asyncio.get_running_loop()
    pending_key = (loop, key)
    task = _inflight.get(pending_key)
    if task is None:
        task = loop.create_task(_fetch_prayer_times(key))
        _inflight[pending_key] = task
        task.add_done_callback(lambda _: _inflight.pop(pending_key, None))
    return deepcopy(await asyncio.shield(task))


async def _fetch_prayer_times(key):
    city, country, method, date = key
    params = {"city": city, "country": country, "method": method}
    try:
        datetime.strptime(date, "%d-%m-%Y")
    except (TypeError, ValueError):
        return {"error": "Invalid date. Use DD-MM-YYYY."}

    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
            async with session.get(
                f"https://api.aladhan.com/v1/timingsByCity/{date}", params=params
            ) as response:
                if response.status != 200:
                    return {"error": "API request failed: " + str(response.status)}
                payload = await response.json()
        if payload["code"] != 200:
            return {"error": "API returned invalid data."}
        data = payload["data"]
        calendar = data["date"]
        readable = calendar["readable"]
        if "gregorian" in calendar and calendar["gregorian"]["date"] != date:
            return {"error": "API returned a schedule for the wrong date."}
        timezone = data["meta"]["timezone"]
        timings = data["timings"]
        if not isinstance(readable, str) or not readable.strip() or not isinstance(timezone, str):
            return {"error": "API returned invalid data."}
        pytz.timezone(timezone)
        for prayer in ("Fajr", "Dhuhr", "Asr", "Maghrib", "Isha"):
            datetime.strptime(timings[prayer], "%H:%M")
    except (aiohttp.ClientError, asyncio.TimeoutError):
        return {"error": "Could not retrieve prayer times. Please try again."}
    except (KeyError, TypeError, ValueError):
        return {"error": "API returned invalid data."}

    schedule = {"date": readable, "timings": timings,
                "location": f"{city}, {country}", "timezone": timezone}
    _prayer_cache[key] = (monotonic() + _CACHE_TTL, schedule)
    if len(_prayer_cache) > _CACHE_SIZE:
        _prayer_cache.popitem(last=False)
    return schedule


async def get_location_info(latitude: float, longitude: float) -> dict:
    """
    Convert latitutde/longitude to city, countri info
    Uses OpenStreetMap Nominatim (free service)
    """

    url = "https://nominatim.openstreetmap.org/reverse"

    params = { 
        "lat": latitude,
        "lon": longitude,
        "format": "json",
        "addressdetails": 1,
        "accept-language": "en"
    }

    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, params=params) as response:
                if response.status ==200:
                    data = await response.json()

                    #Extract city and country from the response
                    address = data.get("address",{})

                    city = (address.get("city") or address.get("town") or address.get("village") or "Unknown City")
                    country = address.get("country_code", "Unknown Country")
                    
                    return {
                        "city": city,
                        "country": country,
                        "success": True
                    }
                else:
                    return {"success": False, "error": "API request failed: " + str(response.status)}
    except Exception as e:
        return {"success": False, "error": str(e)}
    
                    
    