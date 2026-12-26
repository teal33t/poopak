"""
Live Tor pool statistics through the Tor control port.

The torpool container exposes its control port on the internal Docker network
with a hashed password generated at container start from a shared secret (see
``torpool/entrypoint.sh``). This service speaks the small subset of the Tor
control protocol needed for read-only stats: ``AUTHENTICATE`` plus ``GETINFO``
for version, uptime, traffic counters, circuits and streams.

Failures never raise to callers: the settings page shows the reason and the
crawl engine is not affected.
"""

import logging
import socket
import time
from collections import Counter
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

INFO_KEYS = (
    "version",
    "uptime",
    "traffic/read",
    "traffic/written",
    "circuit-status",
    "stream-status",
)
CACHE_SECONDS = 10.0
ERROR_CACHE_SECONDS = 5.0


class TorControlError(Exception):
    """Raised when the Tor control port cannot be queried."""


def _quote_argument(value: str) -> str:
    """Quote a string for the Tor control protocol."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _read_reply(reader) -> Tuple[int, List[str]]:
    """Read one (possibly multi-line) Tor control reply."""
    lines: List[str] = []
    while True:
        raw = reader.readline()
        if not raw:
            raise TorControlError("Tor closed the control connection")
        line = raw.decode("utf-8", "replace").rstrip("\r\n")
        if len(line) < 4 or not line[:3].isdigit() or line[3] not in " -+":
            raise TorControlError(f"Unexpected reply from Tor control port: {line[:80]}")
        lines.append(line[4:])
        # "250-" means more lines follow; "250 " is the final line; "+" is a
        # data reply block terminated by a "." line.
        if line[3] == "+":
            while True:
                data = reader.readline()
                if not data:
                    raise TorControlError("Tor closed the control connection mid-reply")
                text = data.decode("utf-8", "replace").rstrip("\r\n")
                if text == ".":
                    break
                # Dot-stuffing: data lines starting with ".." carry one literal ".".
                lines.append(text[1:] if text.startswith("..") else text)
            continue
        if line[3] == " ":
            return int(line[:3]), lines


class TorControlClient:
    """Minimal Tor control protocol client (password authentication only)."""

    def __init__(self, host: str, port: int, password: str, timeout: float = 3.0):
        self.host = host
        self.port = int(port)
        self.password = password or ""
        self.timeout = timeout

    def getinfos(self, keys: List[str]) -> Dict[str, str]:
        """
        Authenticate and run one ``GETINFO`` per key.

        Args:
            keys: Tor GETINFO keys (e.g. ``version``, ``circuit-status``)

        Returns:
            Mapping of key to its value (empty when Tor has no value)

        Raises:
            TorControlError: On connection, authentication or protocol failure
        """
        if not self.password:
            raise TorControlError("TOR_CONTROL_PASSWORD is not configured")
        try:
            with socket.create_connection((self.host, self.port), timeout=self.timeout) as sock:
                sock.settimeout(self.timeout)
                reader = sock.makefile("rb")
                try:
                    sock.sendall(f"AUTHENTICATE {_quote_argument(self.password)}\r\n".encode("utf-8"))
                    code, lines = _read_reply(reader)
                    if code != 250:
                        raise TorControlError(f"Tor authentication failed ({code} {lines[0] if lines else ''})".strip())
                    values: Dict[str, str] = {}
                    for key in keys:
                        sock.sendall(f"GETINFO {key}\r\n".encode("utf-8"))
                        code, lines = _read_reply(reader)
                        if code != 250:
                            raise TorControlError(f"GETINFO {key} failed ({code} {lines[0] if lines else ''})".strip())
                        payload: List[str] = []
                        for line in lines:
                            if line == "OK":
                                continue
                            if line.startswith(key + "="):
                                # A "250+key=" header carries no value itself; the
                                # data lines follow it. "250-key=value" has the value.
                                rest = line[len(key) + 1 :]
                                if rest:
                                    payload.append(rest)
                            else:
                                # Data lines of a multi-line (250+) reply.
                                payload.append(line)
                        values[key] = "\n".join(payload)
                    return values
                finally:
                    reader.close()
        except TorControlError:
            raise
        except OSError as exc:
            raise TorControlError(f"Could not reach Tor control port {self.host}:{self.port} ({exc})") from exc


def _as_int(value: Any) -> Optional[int]:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _parse_circuits(text: str) -> Dict[str, Any]:
    statuses: Counter = Counter()
    purposes: Counter = Counter()
    total = 0
    for line in (text or "").splitlines():
        parts = line.strip().split()
        if len(parts) < 2:
            continue
        total += 1
        statuses[parts[1]] += 1
        for token in parts[2:]:
            if token.startswith("PURPOSE="):
                purposes[token.split("=", 1)[1]] += 1
    return {
        "total": total,
        "built": statuses.get("BUILT", 0),
        "statuses": dict(statuses),
        "purposes": dict(purposes),
    }


def _parse_streams(text: str) -> Dict[str, Any]:
    statuses: Counter = Counter()
    total = 0
    for line in (text or "").splitlines():
        parts = line.strip().split()
        if len(parts) < 2:
            continue
        total += 1
        statuses[parts[1]] += 1
    return {
        "total": total,
        "succeeded": statuses.get("SUCCEEDED", 0),
        "statuses": dict(statuses),
    }


def parse_stats(values: Dict[str, str]) -> Dict[str, Any]:
    """
    Turn raw GETINFO values into the snapshot shown in the admin panel.

    Pure function so the parsing is unit-testable without a Tor process.
    """
    circuits = _parse_circuits(values.get("circuit-status", ""))
    streams = _parse_streams(values.get("stream-status", ""))
    return {
        "version": (values.get("version") or "").strip() or None,
        "uptime": _as_int(values.get("uptime")),
        "traffic_read": _as_int(values.get("traffic/read")),
        "traffic_written": _as_int(values.get("traffic/written")),
        "circuits": circuits,
        "streams": streams,
    }


class TorStatsService:
    """Cached, failure-tolerant snapshot of the Tor pool's live state."""

    _cache: Dict[str, Any] = {"monotonic": 0.0, "data": None, "key": None}

    def __init__(self, settings):
        self.settings = settings

    def _cache_key(self) -> Tuple[str, int, str]:
        return (
            str(getattr(self.settings, "TOR_CONTROL_HOST", "torpool")),
            int(getattr(self.settings, "TOR_CONTROL_PORT", 9051)),
            str(getattr(self.settings, "TOR_CONTROL_PASSWORD", "")),
        )

    def snapshot(self, force: bool = False) -> Dict[str, Any]:
        """
        Return the current Tor pool snapshot.

        The result is cached for a few seconds; connection failures are cached
        only briefly and returned as ``available: False`` with a short error.
        """
        host, port, password = self._cache_key()
        key = (host, port, password)
        now = time.monotonic()
        cached = self._cache
        if (
            not force
            and cached["data"] is not None
            and cached["key"] == key
            and now - cached["monotonic"] < (CACHE_SECONDS if cached["data"].get("available") else ERROR_CACHE_SECONDS)
        ):
            return cached["data"]

        client = TorControlClient(host, port, password)
        try:
            values = client.getinfos(list(INFO_KEYS))
            data: Dict[str, Any] = {"available": True, "host": host, "port": port, **parse_stats(values)}
        except TorControlError as exc:
            logger.debug(f"Tor stats unavailable: {exc}")
            data = {"available": False, "host": host, "port": port, "error": str(exc)[:200]}
        except Exception as exc:
            logger.warning(f"Unexpected Tor stats failure: {exc}")
            data = {"available": False, "host": host, "port": port, "error": f"{type(exc).__name__}: {exc}"[:200]}
        self._cache = {"monotonic": now, "data": data, "key": key}
        return data
