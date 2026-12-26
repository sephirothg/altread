"""Pure-Python stdlib WebSocket collector for Binance Futures forced liquidations.

Connects to ``wss://fstream.binance.com/ws/!forceOrder@arr`` in a background
daemon thread, aggregates long/short liquidation USD notional per symbol over a
rolling minute window, and tracks exact covered minutes so Layer 3 can report
partial coverage honestly.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import socket
import ssl
import struct
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass

logger = logging.getLogger(__name__)

BINANCE_WS_HOST = "fstream.binance.com"
BINANCE_WS_PORT = 443
BINANCE_WS_PATH = "/ws/!forceOrder@arr"


@dataclass(slots=True)
class LiquidationSummary:
    """Aggregated liquidation notional and stream coverage over a rolling window."""

    window_minutes: int
    covered_minutes: int
    long_liq_usd: float | None
    short_liq_usd: float | None


class LiquidationStream:
    """Lightweight stdlib RFC-6455 WebSocket listener for Binance forceOrder events."""

    def __init__(self, *, window_minutes: int = 5) -> None:
        self.window_minutes = max(1, window_minutes)
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        # symbol -> deque[(epoch_sec, side_str, notional_usd)]
        self._events: dict[str, deque[tuple[float, str, float]]] = defaultdict(deque)
        # minute_bucket (int(time.time() // 60)) when WS was actively connected
        self._covered_minutes: set[int] = set()
        self._connected = False

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            name="binance-force-order-ws",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)

    def record_event(self, binance_symbol: str, side: str, notional_usd: float, *, now_sec: float | None = None) -> None:
        """Record a forced liquidation event (also usable directly in unit tests)."""
        ts = now_sec if now_sec is not None else time.time()
        sym = binance_symbol.upper()
        with self._lock:
            self._covered_minutes.add(int(ts // 60))
            self._events[sym].append((ts, side.upper(), float(notional_usd)))
            self._prune_locked(ts)

    def mark_minute_covered(self, *, now_sec: float | None = None) -> None:
        ts = now_sec if now_sec is not None else time.time()
        with self._lock:
            self._covered_minutes.add(int(ts // 60))
            self._prune_locked(ts)

    def _prune_locked(self, now_sec: float) -> None:
        cutoff_sec = now_sec - self.window_minutes * 60
        cutoff_min = int(cutoff_sec // 60)
        self._covered_minutes = {m for m in self._covered_minutes if m >= cutoff_min}
        for sym in list(self._events.keys()):
            q = self._events[sym]
            while q and q[0][0] < cutoff_sec:
                q.popleft()
            if not q:
                del self._events[sym]

    def get_summary(self, binance_symbol: str, *, now_sec: float | None = None) -> LiquidationSummary:
        """Return long/short liquidation USD and covered minutes for ``binance_symbol``."""
        ts = now_sec if now_sec is not None else time.time()
        sym = binance_symbol.upper()
        with self._lock:
            if self._connected:
                self._covered_minutes.add(int(ts // 60))
            self._prune_locked(ts)
            covered = min(self.window_minutes, len(self._covered_minutes))
            if covered == 0:
                return LiquidationSummary(
                    window_minutes=self.window_minutes,
                    covered_minutes=0,
                    long_liq_usd=None,
                    short_liq_usd=None,
                )
            long_usd = 0.0
            short_usd = 0.0
            for _, side, notional in self._events.get(sym, ()):
                # In Binance forceOrder: SELL means a long position was liquidated;
                # BUY means a short position was liquidated.
                if side == "SELL":
                    long_usd += notional
                elif side == "BUY":
                    short_usd += notional
            return LiquidationSummary(
                window_minutes=self.window_minutes,
                covered_minutes=covered,
                long_liq_usd=round(long_usd, 2),
                short_liq_usd=round(short_usd, 2),
            )

    def _run_loop(self) -> None:
        backoff = 2.0
        while not self._stop_event.is_set():
            try:
                self._connect_and_read()
                backoff = 2.0
            except Exception as exc:
                logger.debug("Liquidation WS reconnecting after error: %s", exc)
            finally:
                with self._lock:
                    self._connected = False
            if not self._stop_event.is_set():
                self._stop_event.wait(backoff)
                backoff = min(30.0, backoff * 1.5)

    @staticmethod
    def _recv_exact(sock: ssl.SSLSocket, n: int) -> bytes:
        chunks = bytearray()
        while len(chunks) < n:
            part = sock.recv(n - len(chunks))
            if not part:
                raise ConnectionError("WebSocket closed by remote peer")
            chunks.extend(part)
        return bytes(chunks)

    @staticmethod
    def _send_pong(sock: ssl.SSLSocket, payload: bytes) -> None:
        mask = os.urandom(4)
        length = len(payload)
        header = bytearray([0x8A])  # FIN + Pong opcode
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        sock.sendall(bytes(header) + masked)

    def _connect_and_read(self) -> None:
        ctx = ssl.create_default_context()
        raw_sock = socket.create_connection((BINANCE_WS_HOST, BINANCE_WS_PORT), timeout=10.0)
        sock = ctx.wrap_socket(raw_sock, server_hostname=BINANCE_WS_HOST)
        try:
            key = base64.b64encode(os.urandom(16)).decode("ascii")
            handshake = (
                f"GET {BINANCE_WS_PATH} HTTP/1.1\r\n"
                f"Host: {BINANCE_WS_HOST}\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                "Sec-WebSocket-Version: 13\r\n"
                "User-Agent: altcoin-monitor/0.2\r\n\r\n"
            )
            sock.sendall(handshake.encode("ascii"))

            resp = b""
            while b"\r\n\r\n" not in resp and len(resp) < 4096:
                chunk = sock.recv(1024)
                if not chunk:
                    raise ConnectionError("Empty WS handshake response")
                resp += chunk
            if b"101 " not in resp.split(b"\r\n", 1)[0]:
                raise ConnectionError(f"WS handshake rejected: {resp[:120]!r}")

            sock.settimeout(15.0)
            with self._lock:
                self._connected = True
                self._covered_minutes.add(int(time.time() // 60))

            while not self._stop_event.is_set():
                try:
                    hdr = self._recv_exact(sock, 2)
                except socket.timeout:
                    self.mark_minute_covered()
                    continue

                opcode = hdr[0] & 0x0F
                masked = bool(hdr[1] & 0x80)
                length = hdr[1] & 0x7F
                if length == 126:
                    length = struct.unpack("!H", self._recv_exact(sock, 2))[0]
                elif length == 127:
                    length = struct.unpack("!Q", self._recv_exact(sock, 8))[0]
                mask_key = self._recv_exact(sock, 4) if masked else b""
                payload = self._recv_exact(sock, length) if length > 0 else b""
                if masked:
                    payload = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))

                if opcode == 0x8:  # Close
                    break
                if opcode == 0x9:  # Ping
                    self._send_pong(sock, payload)
                    self.mark_minute_covered()
                    continue
                if opcode == 0x1:  # Text frame
                    self._handle_message(payload.decode("utf-8", errors="replace"))
        finally:
            try:
                sock.close()
            except OSError:
                pass

    def _handle_message(self, text: str) -> None:
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            return
        order = data.get("o") if isinstance(data, dict) else None
        if not isinstance(order, dict):
            self.mark_minute_covered()
            return
        sym = str(order.get("s", "")).upper()
        side = str(order.get("S", "")).upper()
        try:
            price = float(order.get("ap") or order.get("p") or 0.0)
            qty = float(order.get("z") or order.get("l") or order.get("q") or 0.0)
        except (TypeError, ValueError):
            return
        if sym and side in {"BUY", "SELL"} and price > 0 and qty > 0:
            self.record_event(sym, side, price * qty)
        else:
            self.mark_minute_covered()
