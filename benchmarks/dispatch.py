"""Offline benchmark. Run from the desired checkout with python /path/to/dispatch.py."""
import asyncio
import logging
import os
import sys
import time
from datetime import datetime
from unittest.mock import patch

import dotenv
from telegram import Bot, Update
from telegram.ext import Application

sys.path.insert(0, os.getcwd())
logging.disable(logging.CRITICAL)
with patch.object(dotenv, "load_dotenv"), patch.dict(os.environ, {"TOKEN": "123:test"}, clear=True):
    import bot


async def run_case(profiles, count, delay, block=0, drop=False, same_user=False, cmd="/next"):
    """Enqueue a burst after setup. Only the external calls and clock are faked."""
    bot.user_locations.clear()
    for i in range(1, profiles + 1):
        bot.save_user_location(i, f"City{i}", "Russia")

    active = peak = 0
    replies = {}
    errors = []

    async def prayer(city, country):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            if block:
                time.sleep(block)  # Emulate synchronous work on a slow host.
            await asyncio.sleep(delay)
            if drop and city == "City1":
                raise ConnectionResetError("simulated disconnect")
            return dict(timezone="Europe/Moscow", timings=dict(
                Fajr="04:00", Dhuhr="12:10", Asr="15:15", Maghrib="18:30", Isha="20:30"))
        finally:
            active -= 1

    async def telegram_post(self, endpoint, data, **kwargs):
        if endpoint == "getMe":
            return dict(id=555, first_name="Test", is_bot=True, username="testbot")
        assert endpoint == "sendMessage"
        await asyncio.sleep(0.05)
        uid = data["chat_id"]
        replies.setdefault(uid, []).append(data["text"])
        return dict(message_id=1, date=1, chat=dict(id=uid, type="private"), text=data["text"])

    async def on_error(update, context):
        errors.append(context.error)

    with patch.dict(os.environ, {"RENDER": ""}), patch.object(
        Application, "run_polling", autospec=True
    ) as capture:
        bot.main()
        app = capture.call_args.args[0]
    app.add_error_handler(on_error)

    updates = []
    for i in range(1, count + 1):
        uid = 1 if same_user else i
        message = dict(message_id=i, date=1, chat=dict(id=uid, type="private"), text=cmd,
                       entities=[dict(type="bot_command", offset=0, length=len(cmd))])
        message["from"] = dict(id=uid, is_bot=False, first_name="Test")
        updates.append(Update.de_json(dict(update_id=i, message=message), app.bot))

    now = bot.pytz.timezone("Europe/Moscow").localize(datetime(2026, 3, 1, 14))
    with patch.object(Bot, "_do_post", telegram_post), patch.object(
        bot.api, "get_prayer_times", prayer
    ), patch.object(bot, "get_current_time_in_timezone", return_value=now):
        async with app:
            await app.start()
            try:
                start = time.perf_counter()
                for update in updates:
                    app.update_queue.put_nowait(update)
                await app.update_queue.join()
                elapsed = time.perf_counter() - start
            finally:
                await app.stop()

    expected = count - int(drop)
    assert sum(map(len, replies.values())) + len(errors) == count, (errors, replies)
    if cmd == "/hello":
        assert len(replies) == count and all(text == ["Hello Test"] for text in replies.values())
    else:
        assert sum("Asr at 15:15 Today (in 1h 15m)" in text and f"City{uid}," in text
                   for uid, texts in replies.items() for text in texts) == expected
    if drop:
        if errors:  # Baseline logs a disconnect without replying.
            assert len(errors) == 1 and isinstance(errors[0], ConnectionResetError)
        else:
            assert "Error" in replies[1][0]
    print(f"{cmd} {profiles=:,} {count=} {delay=} {block=} {drop=} {same_user=} "
          f"{elapsed=:.3f}s {peak=} replies={sum(map(len, replies.values()))} errors={len(errors)}")


async def main():
    await run_case(100, 16, 0.5)
    await run_case(1_000_000, 16, 0.5, block=0.002)
    await run_case(100, 16, 0.5, drop=True)
    await run_case(100, 4, 0.05, same_user=True)
    await run_case(100, 32, 0.05)
    await run_case(100, 16, 0, cmd="/hello")
    await run_case(100, 32, 0, cmd="/hello")


if __name__ == "__main__":
    asyncio.run(main())
