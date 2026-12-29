"""Entry point running the Pyrofork userbot forwarder and control bot with auto-reconnect."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import sys
import time
import urllib.request
from pathlib import Path

from pyrogram import Client, raw
from pyrogram.errors import AuthKeyDuplicated, AuthKeyUnregistered, SessionRevoked

from config import Config, load_config
from control_bot import ControlBot
from database import Database
from forwarder import ForwarderService

logger = logging.getLogger(__name__)

_HEALTH_INTERVAL_SECONDS = 25.0
_HEALTH_RETRY_DELAY_SECONDS = 5.0
_HEALTH_TIMEOUT_SECONDS = 12.0
_STOP_TIMEOUT_SECONDS = 10.0


def _setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    logging.getLogger("pyrogram.session.session").setLevel(logging.WARNING)
    logging.getLogger("pyrogram.connection.connection").setLevel(logging.WARNING)
    logging.getLogger("pyrogram.connection.transport.tcp.tcp").setLevel(logging.WARNING)


async def _start_health_server() -> asyncio.AbstractServer | None:
    """Optional minimal HTTP health check server when PORT is set (for Koyeb/Render)."""
    raw_port = os.environ.get("PORT", "").strip()
    if not raw_port:
        return None
    try:
        port = int(raw_port)
    except ValueError:
        logger.warning("Ignoring invalid PORT value: %r", raw_port)
        return None

    async def _handle_client(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            await asyncio.wait_for(reader.read(1024), timeout=5.0)
            response = (
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: text/plain\r\n"
                b"Content-Length: 2\r\n"
                b"Connection: close\r\n\r\n"
                b"ok"
            )
            writer.write(response)
            await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    server = await asyncio.start_server(_handle_client, "0.0.0.0", port)
    logger.info("Health server listening on 0.0.0.0:%d", port)
    return server


async def _keepalive_loop(stop_event: asyncio.Event) -> None:
    """Optionally ping a public health URL periodically to prevent idle sleep."""
    url = os.environ.get("KEEPALIVE_URL", "").strip()
    if not url:
        return
    try:
        interval = max(60.0, float(os.environ.get("KEEPALIVE_INTERVAL_SECONDS", "1200")))
    except ValueError:
        interval = 1200.0
    logger.info("Keep-alive enabled: pinging public health URL every %.0fs", interval)
    while not stop_event.is_set():
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval)
            return
        except asyncio.TimeoutError:
            pass

        def _ping() -> int:
            req = urllib.request.Request(url, headers={"User-Agent": "tg-forwarder-keepalive/1.0"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                return int(resp.status)

        try:
            status = await asyncio.to_thread(_ping)
            logger.info("Keep-alive ping -> HTTP %d", status)
        except Exception as exc:
            logger.warning("Keep-alive ping failed: %s: %s", type(exc).__name__, exc)


def _seed_initial_routes(db: Database) -> None:
    """Optional bootstrap from INITIAL_ROUTES_JSON when running on ephemeral storage."""
    raw_json = os.environ.get("INITIAL_ROUTES_JSON", "").strip()
    if not raw_json:
        return
    try:
        payload = json.loads(raw_json)
        if not isinstance(payload, list):
            logger.warning("INITIAL_ROUTES_JSON must be a JSON list; skipping seed.")
            return
        seeded = db.seed_routes_if_empty(payload)
        if seeded:
            logger.info("Seeded %d route(s) from INITIAL_ROUTES_JSON.", seeded)
    except Exception as exc:
        logger.warning("Failed to apply INITIAL_ROUTES_JSON: %s", exc)


async def _warmup_user_dialogs(user_client: Client) -> None:
    """Populate Pyrogram's peer cache so private channels/groups resolve reliably."""
    count = 0
    async for _ in user_client.get_dialogs():
        count += 1
    logger.info("Cached %d dialogs on user account.", count)


async def _ping_client(client: Client, label: str) -> bool:
    try:
        await asyncio.wait_for(
            client.invoke(raw.functions.Ping(ping_id=0)),
            timeout=_HEALTH_TIMEOUT_SECONDS,
        )
        return True
    except Exception as exc:
        logger.warning(
            "Health check failed for %s: %s: %s",
            label,
            type(exc).__name__,
            exc,
        )
        return False


async def _safe_stop_client(client: Client, label: str) -> bool:
    try:
        if client.is_connected:
            await asyncio.wait_for(client.stop(), timeout=_STOP_TIMEOUT_SECONDS)
        return True
    except Exception as exc:
        logger.warning("Forced stop cleanup for %s (%s: %s)", label, type(exc).__name__, exc)
        return False


async def _watchdog(
    user_client: Client,
    bot_client: Client,
    stop_event: asyncio.Event,
    reconnect_event: asyncio.Event,
) -> None:
    """Trigger a clean client rebuild if either connection stalls or drops."""
    consecutive_failures = 0
    while not stop_event.is_set() and not reconnect_event.is_set():
        wait_for = _HEALTH_RETRY_DELAY_SECONDS if consecutive_failures else _HEALTH_INTERVAL_SECONDS
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=wait_for)
            return
        except asyncio.TimeoutError:
            pass

        if reconnect_event.is_set():
            return

        user_ok = await _ping_client(user_client, "userbot")
        bot_ok = await _ping_client(bot_client, "control-bot")
        if user_ok and bot_ok:
            consecutive_failures = 0
            continue

        consecutive_failures += 1
        logger.warning("Connection unhealthy (%d/2).", consecutive_failures)
        if consecutive_failures >= 2:
            logger.warning("Triggering clean reconnect after repeated health-check failures.")
            reconnect_event.set()
            return


async def _run_session(
    config: Config,
    db: Database,
    stop_event: asyncio.Event,
    reconnect_event: asyncio.Event,
) -> bool:
    """Run one session lifecycle. Returns True if a full process exec-restart is recommended."""
    user_client = Client(
        name="forwarder_user",
        api_id=config.api_id,
        api_hash=config.api_hash,
        session_string=config.user_string_session,
        in_memory=True,
    )
    bot_client = Client(
        name="forwarder_control_bot",
        api_id=config.api_id,
        api_hash=config.api_hash,
        bot_token=config.bot_token,
        in_memory=True,
    )

    forwarder = ForwarderService(
        user_client=user_client,
        db=db,
        max_retries=config.max_retries,
    )
    control_bot = ControlBot(
        bot_client=bot_client,
        user_client=user_client,
        db=db,
        forwarder=forwarder,
        admin_ids=config.admin_ids,
        bot_token=config.bot_token,
    )

    forwarder.register_handlers()
    control_bot.register_handlers()

    watchdog_task: asyncio.Task[None] | None = None
    bot_clean = True
    user_clean = True
    try:
        await user_client.start()
        me = await user_client.get_me()
        logger.info("User account connected: %s (%s)", me.first_name, me.id)
        await _warmup_user_dialogs(user_client)

        await forwarder.start()

        await bot_client.start()
        bot_me = await bot_client.get_me()
        logger.info("Control bot connected: @%s (%s)", bot_me.username, bot_me.id)
        logger.info("Ready! Open @%s in Telegram and send /start.", bot_me.username)

        watchdog_task = asyncio.create_task(
            _watchdog(user_client, bot_client, stop_event, reconnect_event),
            name="connection-watchdog",
        )
        stop_wait = asyncio.create_task(stop_event.wait(), name="stop-wait")
        reconn_wait = asyncio.create_task(reconnect_event.wait(), name="reconnect-wait")
        done, pending = await asyncio.wait(
            {stop_wait, reconn_wait},
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
        for task in done:
            task.result()
    finally:
        if watchdog_task is not None and not watchdog_task.done():
            watchdog_task.cancel()
            try:
                await watchdog_task
            except asyncio.CancelledError:
                pass
        await forwarder.stop()
        bot_clean = await _safe_stop_client(bot_client, "control-bot")
        user_clean = await _safe_stop_client(user_client, "userbot")
    return not (bot_clean and user_clean)


async def async_main() -> None:
    config = load_config(".env")
    _setup_logging(config.log_level)

    db = Database(config.db_path, default_delay_seconds=config.default_delay_seconds)
    _seed_initial_routes(db)
    health_server = await _start_health_server()
    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()
    reconnect_event = asyncio.Event()
    keepalive_task = asyncio.create_task(_keepalive_loop(stop_event), name="keepalive-loop")

    def _request_stop() -> None:
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _request_stop)
        except NotImplementedError:
            pass

    def _loop_exception_handler(
        _loop: asyncio.AbstractEventLoop, context: dict[str, object]
    ) -> None:
        exc = context.get("exception")
        message = str(context.get("message", ""))
        if isinstance(exc, RuntimeError) and "already waiting for incoming data" in str(exc):
            if not reconnect_event.is_set():
                logger.warning(
                    "Detected Pyrofork socket-restart race (%s); scheduling clean reconnect.",
                    exc,
                )
                reconnect_event.set()
            return
        if isinstance(exc, (ConnectionAbortedError, ConnectionResetError)):
            if not reconnect_event.is_set():
                logger.warning(
                    "Detected network drop (%s); scheduling clean reconnect.",
                    exc,
                )
                reconnect_event.set()
            return
        if exc is not None:
            logger.error("Unhandled asyncio exception: %s (%s)", message, exc)
        else:
            logger.error("Unhandled asyncio error: %s", message)

    loop.set_exception_handler(_loop_exception_handler)

    backoff = 5.0
    try:
        while not stop_event.is_set():
            reconnect_event.clear()
            started_at = time.monotonic()
            needs_exec_restart = False
            try:
                needs_exec_restart = await _run_session(config, db, stop_event, reconnect_event)
            except asyncio.CancelledError:
                break
            except (AuthKeyDuplicated, AuthKeyUnregistered, SessionRevoked) as exc:
                logger.critical(
                    "Fatal Telegram session error (%s: %s). "
                    "USER_STRING_SESSION has been invalidated — generate a new one "
                    "with generate_session.py and update your environment variables. "
                    "Stopping reconnect loop.",
                    type(exc).__name__,
                    exc,
                )
                await stop_event.wait()
                break
            except Exception as exc:
                logger.exception("Session crashed: %s", exc)
                needs_exec_restart = True

            if stop_event.is_set():
                break

            uptime = time.monotonic() - started_at
            if uptime >= 60.0:
                backoff = 5.0
            else:
                backoff = min(30.0, backoff + 5.0)

            logger.info("Reconnecting fresh Telegram clients in %.0fs...", backoff)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=backoff)
                break
            except asyncio.TimeoutError:
                pass

            if needs_exec_restart:
                logger.warning("Corrupted Pyrofork session detected; performing clean process restart.")
                if health_server is not None:
                    health_server.close()
                db.close()
                os.execv(sys.executable, [sys.executable, "-u", str(Path(__file__).resolve())])
    finally:
        logger.info("Shutting down...")
        stop_event.set()
        if not keepalive_task.done():
            keepalive_task.cancel()
            try:
                await keepalive_task
            except asyncio.CancelledError:
                pass
        if health_server is not None:
            health_server.close()
            try:
                await health_server.wait_closed()
            except Exception:
                pass
        db.close()


def main() -> None:
    try:
        asyncio.run(async_main())
    except KeyboardInterrupt:
        pass
    except ValueError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
