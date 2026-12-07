"""Process supervisor for the Telegram gateway (`clams telegram`).

Builds the production wiring — :class:`TelegramSettings`, a
:class:`~clams.bus.RedisBus`, the Telethon transport and the routing
:class:`~clams.telegram.gateway.TelegramGateway` — then drives
``run_once()`` in a poll loop with connect/reconnect handling:

* disabled (``CLAMS_TELEGRAM_ENABLED=false``) -> exit 0, nothing touched;
* config error (boot guard) -> exit 2, operator must fix the env;
* auth failure (invalid/expired session) -> exit 3, parked on purpose:
  re-login is interactive and blind retry would hammer Telegram;
* transient transport errors -> the gateway degrades itself; the supervisor
  reconnects with exponential backoff.

All seams (bus, transport, sleep) are injectable for offline tests.
"""
from __future__ import annotations

import logging
import signal
import time
from typing import Callable, Optional

from .config import TelegramConfigError, TelegramSettings, get_telegram_settings
from .gateway import GatewayState, TelegramGateway
from .transport import TelegramAuthError, TelegramError, TelegramTransport

log = logging.getLogger("clams.telegram")

EXIT_OK = 0
EXIT_CONFIG = 2
EXIT_AUTH = 3

_MAX_RECONNECT_BACKOFF_S = 300


def build_gateway(settings: TelegramSettings,
                  bus: object = None,
                  transport: Optional[TelegramTransport] = None) -> TelegramGateway:
    """Assemble the production gateway (lazy imports keep tests light)."""
    if transport is None:
        from .telethon_transport import TelethonTransport
        transport = TelethonTransport(settings)
    if bus is None:
        from ..bus import RedisBus
        from ..config import Settings
        bus = RedisBus(Settings().redis_url)
    return TelegramGateway(settings=settings, transport=transport, bus=bus)


def run(settings: Optional[TelegramSettings] = None,
        bus: object = None,
        transport: Optional[TelegramTransport] = None,
        sleep: Callable[[float], None] = time.sleep,
        max_iterations: Optional[int] = None) -> int:
    """Main loop. Returns a process exit code (see module docstring)."""
    settings = settings or get_telegram_settings()
    if not settings.enabled:
        log.info("telegram gateway disabled (CLAMS_TELEGRAM_ENABLED=false); "
                 "nothing to do")
        return EXIT_OK

    stop = {"requested": False}

    def _handle(signum, frame):  # noqa: ARG001
        stop["requested"] = True

    for name in ("SIGTERM", "SIGINT"):
        sig = getattr(signal, name, None)
        if sig is not None:
            try:
                signal.signal(sig, _handle)
            except ValueError:  # not the main thread (tests)
                pass

    reconnect_backoff = max(settings.backoff_base_s, 1)
    iterations = 0
    gateway: Optional[TelegramGateway] = None
    while not stop["requested"]:
        if gateway is None:
            try:
                gateway = build_gateway(settings, bus=bus, transport=transport)
            except TelegramConfigError as exc:
                log.error("telegram gateway misconfigured: %s", exc)
                return EXIT_CONFIG
            except Exception as exc:  # bus unreachable etc. — transient
                log.warning("gateway build failed (%s); retry in %ds",
                            exc, reconnect_backoff)
                sleep(reconnect_backoff)
                reconnect_backoff = min(reconnect_backoff * 2,
                                        _MAX_RECONNECT_BACKOFF_S)
                continue
        if gateway.state in (GatewayState.DISCONNECTED, GatewayState.DEGRADED):
            try:
                gateway.connect()
                reconnect_backoff = max(settings.backoff_base_s, 1)
            except TelegramAuthError as exc:
                log.error("telegram gateway parked (unauthorized): %s", exc)
                return EXIT_AUTH
            except TelegramError as exc:
                log.warning("telegram connect failed (%s); retry in %ds",
                            exc, reconnect_backoff)
                sleep(reconnect_backoff)
                reconnect_backoff = min(reconnect_backoff * 2,
                                        _MAX_RECONNECT_BACKOFF_S)
                continue
        try:
            result = gateway.run_once()
            log.debug("telegram cycle: %s", result)
        except TelegramAuthError as exc:
            log.error("telegram gateway parked (unauthorized): %s", exc)
            gateway.disconnect()
            return EXIT_AUTH
        except TelegramError as exc:  # run_once degrades, never should raise
            log.warning("telegram cycle error (continuing): %s", exc)
        sleep(settings.poll_interval_s)
        iterations += 1
        if max_iterations is not None and iterations >= max_iterations:
            break

    if gateway is not None:
        gateway.disconnect()
    return EXIT_OK


def main() -> int:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    return run()
