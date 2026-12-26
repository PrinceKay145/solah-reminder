import asyncio
import inspect
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import dotenv
from aiohttp import ServerDisconnectedError
from telegram import Bot
from telegram.ext import Application

with patch.object(dotenv, "load_dotenv"), patch.dict(os.environ, {"TOKEN": "999:test"}):
    import bot


def update(uid):
    msg = SimpleNamespace(reply_text=AsyncMock(), location=SimpleNamespace(latitude=1, longitude=2))
    return SimpleNamespace(effective_user=SimpleNamespace(id=uid, first_name="Test"), message=msg)


class DispatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancellation_while_waiting_for_user_closes_handler(self):
        processor = bot.UserUpdateProcessor()
        request = update(1)
        release = asyncio.Event()
        first = asyncio.create_task(processor.process_update(request, release.wait()))
        await asyncio.sleep(0)
        handler = bot.start(request, None)
        second = asyncio.create_task(processor.process_update(request, handler))
        await asyncio.sleep(0)
        self.assertEqual(processor.current_concurrent_updates, 2)
        second.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await second
        release.set()
        await first
        self.assertEqual(inspect.getcoroutinestate(handler), inspect.CORO_CLOSED)
        request.message.reply_text.assert_not_awaited()
        self.assertEqual(processor.current_concurrent_updates, 0)

    async def test_queue_cancellation_and_shutdown(self):
        with patch.dict(os.environ, {"RENDER": ""}), patch.object(
            Application, "run_polling", autospec=True
        ) as capture:
            bot.main()
            app = capture.call_args.args[0]

        self.assertEqual(app.concurrent_updates, 16)
        queue = app.update_queue
        for i in range(bot.MAX_UPDATES + 1):
            queue.put_nowait(i)
        for _ in range(bot.MAX_UPDATES):
            await queue.get()
        blocked = asyncio.create_task(queue.get())
        await asyncio.sleep(0)
        self.assertFalse(blocked.done())
        blocked.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await blocked
        queue.task_done()
        self.assertEqual(await asyncio.wait_for(queue.get(), timeout=1), bot.MAX_UPDATES)
        for _ in range(bot.MAX_UPDATES):
            queue.task_done()

        full, release = asyncio.Event(), asyncio.Event()
        processed = []

        async def process(self, request):
            processed.append(request.effective_user.id)
            if len(processed) == bot.MAX_UPDATES:
                full.set()
            await release.wait()

        user = dict(id=123, username="testbot", first_name="Test", is_bot=True)
        with patch.object(Bot, "_do_post", return_value=user), patch.object(
            Application, "process_update", process
        ):
            async with app:
                await app.start()
                for i in range(bot.MAX_UPDATES):
                    queue.put_nowait(update(i))
                await asyncio.wait_for(full.wait(), timeout=1)
                stop = asyncio.create_task(app.stop())
                await asyncio.sleep(0)
                self.assertFalse(stop.done())
                release.set()
                await asyncio.wait_for(stop, timeout=2)
        self.assertEqual(sorted(processed), list(range(bot.MAX_UPDATES)))
        self.assertTrue(queue.empty())

    async def test_location_then_command_order_with_independent_user(self):
        processor = bot.UserUpdateProcessor()
        location, command, other = update(1), update(1), update(2)
        started, release = asyncio.Event(), asyncio.Event()

        async def geocode(**kwargs):
            started.set()
            await release.wait()
            return dict(success=True, city="Kano", country="ng")

        with patch.dict(bot.user_locations, clear=True), patch.object(
            bot.api, "get_location_info", geocode
        ), patch.object(bot, "_geocoder_starts", asyncio.Semaphore(1)):
            first = asyncio.create_task(processor.process_update(
                location, bot.handle_location(location, None)))
            await asyncio.wait_for(started.wait(), timeout=1)
            second = asyncio.create_task(processor.process_update(
                command, bot.start(command, None)))
            await asyncio.wait_for(processor.process_update(other, bot.start(other, None)), timeout=1)
            command.message.reply_text.assert_not_awaited()
            other.message.reply_text.assert_awaited_once()
            release.set()
            await asyncio.gather(first, second)
            self.assertIn("Kano, ng", command.message.reply_text.await_args.args[0])
            self.assertEqual(len(processor._locks), 0)

    async def assert_burst_limit(self, send, callback, limit):
        # Drive the scheduled release ourselves. The limiter, semaphore and
        # blocked coroutine all run normally, without waiting a real second.
        with patch.object(asyncio.get_running_loop(), "call_later") as timer:
            tasks = [asyncio.create_task(send(i)) for i in range(limit + 1)]
            await asyncio.sleep(0)
            self.assertEqual(callback.await_count, limit)
            self.assertEqual(timer.call_count, limit)
            delay, release = timer.call_args.args
            self.assertEqual(delay, 1)
            release()
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=1)
        self.assertEqual(callback.await_count, limit + 1)

    async def test_geocoder_pacing(self):
        async def locate(uid):
            await bot.handle_location(update(uid), None)

        geocode = AsyncMock(return_value={"success": False})
        with patch.object(bot.api, "get_location_info", geocode), patch.object(
            bot, "_geocoder_starts", asyncio.Semaphore(1)
        ):
            await self.assert_burst_limit(locate, geocode, 1)

    async def test_telegram_reply_burst(self):
        limiter = bot.ReplyLimiter()
        callback = AsyncMock()

        async def send(uid):
            await limiter.process_request(callback, (), {}, "sendMessage", {"chat_id": uid}, None)

        await self.assert_burst_limit(send, callback, 25)

    async def test_group_limits_are_independent(self):
        limiter = bot.ReplyLimiter()
        callback = AsyncMock()

        async def send(uid):
            await limiter.process_request(callback, (), {}, "sendMessage", {"chat_id": uid}, None)

        for _ in range(20):
            await send(-1)
        waiting = asyncio.create_task(send(-1))
        await asyncio.sleep(0)
        self.assertFalse(waiting.done())
        await send(-2)
        self.assertEqual(callback.await_count, 21)
        waiting.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiting

    async def test_disconnect_returns_error_for_both_commands(self):
        for handler in (bot.next_prayer, bot.today):
            request = update(1)
            with patch.object(bot.api, "get_prayer_times", side_effect=ServerDisconnectedError()):
                await handler(request, None)
            self.assertIn("try again", request.message.reply_text.await_args.args[0])
