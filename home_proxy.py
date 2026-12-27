"""Lightweight native Windows/Linux IPv4-only HTTP CONNECT proxy for GizIndirimBot.

Replaces Docker Desktop + GOST with a single ~15-20 MB RAM Python asyncio process
bound to 127.0.0.1:18888 (exposed exclusively to the tailnet via Tailscale Serve).
"""

import argparse
import asyncio
import base64
import hmac
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import signal
import socket
from urllib.parse import urlsplit

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CONFIG_PATH = os.path.join(SCRIPT_DIR, "proxy_native", "proxy_config.json")
DEFAULT_LOG_PATH = os.path.join(SCRIPT_DIR, "proxy_native", "proxy.log")

HEADER_READ_TIMEOUT = 30.0
CONNECT_TIMEOUT = 25.0
RELAY_IDLE_TIMEOUT = 120.0
RELAY_CHUNK_SIZE = 65536
MAX_HEADER_BYTES = 65536


def _setup_logger(log_path: str | None) -> logging.Logger:
    """Configure a bounded rotating file + console logger (never logs credentials)."""
    logger = logging.getLogger("giz_home_proxy")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")

    if log_path:
        try:
            os.makedirs(os.path.dirname(log_path), exist_ok=True)
            fh = RotatingFileHandler(
                log_path, maxBytes=2 * 1024 * 1024, backupCount=2, encoding="utf-8"
            )
            fh.setFormatter(fmt)
            logger.addHandler(fh)
        except OSError:
            pass

    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    logger.addHandler(sh)
    return logger


def load_proxy_settings(config_path: str | None = None) -> dict:
    """Load proxy host/port/auth from JSON config file with env var overrides."""
    settings = {
        "host": "127.0.0.1",
        "port": 18888,
        "username": "",
        "password": "",
    }
    path = config_path or os.getenv("HOME_PROXY_CONFIG", DEFAULT_CONFIG_PATH)
    if path and os.path.isfile(path):
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            for key in ("host", "port", "username", "password"):
                if key in data and data[key] is not None:
                    settings[key] = data[key]

    if os.getenv("HOME_PROXY_HOST"):
        settings["host"] = os.environ["HOME_PROXY_HOST"].strip()
    if os.getenv("HOME_PROXY_PORT"):
        settings["port"] = int(os.environ["HOME_PROXY_PORT"].strip())
    if os.getenv("HOME_PROXY_USER"):
        settings["username"] = os.environ["HOME_PROXY_USER"].strip()
    if os.getenv("HOME_PROXY_PASS"):
        settings["password"] = os.environ["HOME_PROXY_PASS"].strip()

    settings["port"] = int(settings["port"])
    return settings


def verify_proxy_auth(
    headers: dict[str, str], expected_user: str, expected_pass: str
) -> bool:
    """Constant-time validation for HTTP Basic Proxy-Authorization."""
    if not expected_user and not expected_pass:
        return True
    raw = headers.get("proxy-authorization", "").strip()
    parts = raw.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "basic":
        return False
    try:
        decoded = base64.b64decode(parts[1].strip(), validate=True).decode("utf-8")
    except Exception:
        return False
    if ":" not in decoded:
        return False
    user, password = decoded.split(":", 1)
    return hmac.compare_digest(user, expected_user) and hmac.compare_digest(
        password, expected_pass
    )


def _configure_socket(writer: asyncio.StreamWriter) -> None:
    """Enable TCP_NODELAY and SO_KEEPALIVE on accepted or upstream sockets."""
    sock = writer.get_extra_info("socket")
    if sock is None:
        return
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        pass
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    except OSError:
        pass


async def _close_writer(writer: asyncio.StreamWriter | None) -> None:
    """Close an asyncio StreamWriter cleanly without propagating socket errors."""
    if writer is None:
        return
    try:
        if not writer.is_closing():
            writer.close()
        await asyncio.wait_for(writer.wait_closed(), timeout=2.0)
    except Exception:
        pass


async def _pipe_stream(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    idle_timeout: float = RELAY_IDLE_TIMEOUT,
) -> None:
    """Forward bytes from reader to writer until EOF or idle timeout."""
    try:
        while True:
            chunk = await asyncio.wait_for(
                reader.read(RELAY_CHUNK_SIZE), timeout=idle_timeout
            )
            if not chunk:
                break
            writer.write(chunk)
            await writer.drain()
    except (asyncio.TimeoutError, ConnectionError, OSError, asyncio.CancelledError):
        pass
    finally:
        try:
            if writer.can_write_eof() and not writer.is_closing():
                writer.write_eof()
        except Exception:
            pass


async def _relay_bidirectional(
    client_reader: asyncio.StreamReader,
    client_writer: asyncio.StreamWriter,
    remote_reader: asyncio.StreamReader,
    remote_writer: asyncio.StreamWriter,
) -> None:
    """Pump traffic concurrently in both directions until either side finishes."""
    t1 = asyncio.create_task(_pipe_stream(client_reader, remote_writer))
    t2 = asyncio.create_task(_pipe_stream(remote_reader, client_writer))
    try:
        done, pending = await asyncio.wait(
            {t1, t2}, return_when=asyncio.FIRST_COMPLETED
        )
        # Allow a brief grace period for the remaining direction to flush EOF.
        if pending:
            _, still_pending = await asyncio.wait(pending, timeout=5.0)
            for task in still_pending:
                task.cancel()
            if still_pending:
                await asyncio.gather(*still_pending, return_exceptions=True)
        for task in done:
            _ = task.exception() if not task.cancelled() else None
    finally:
        for task in (t1, t2):
            if not task.done():
                task.cancel()


def _parse_connect_target(target: str) -> tuple[str, int] | None:
    """Parse 'host:port' for HTTP CONNECT requests."""
    raw = (target or "").strip()
    if not raw:
        return None
    if raw.startswith("["):
        # IPv6 literal requested; disallow since proxy is IPv4-only.
        return None
    if ":" in raw:
        host, port_str = raw.rsplit(":", 1)
        try:
            port = int(port_str)
        except ValueError:
            return None
    else:
        host, port = raw, 443
    if not host or not (1 <= port <= 65535):
        return None
    return host, port


async def _send_error(
    writer: asyncio.StreamWriter,
    status: str,
    body: str = "",
    extra_headers: list[str] | None = None,
) -> None:
    """Send a minimal HTTP error response to the proxy client."""
    payload = body.encode("utf-8")
    lines = [f"HTTP/1.1 {status}"]
    if extra_headers:
        lines.extend(extra_headers)
    lines.append(f"Content-Length: {len(payload)}")
    lines.append("Connection: close")
    lines.append("")
    lines.append("")
    try:
        writer.write("\r\n".join(lines).encode("ascii") + payload)
        await writer.drain()
    except Exception:
        pass


async def _read_http_head(reader: asyncio.StreamReader) -> bytes | None:
    """Read HTTP request line + headers up to CRLFCRLF with bounded size/timeout."""
    buf = bytearray()
    while True:
        chunk = await asyncio.wait_for(
            reader.readuntil(b"\r\n"), timeout=HEADER_READ_TIMEOUT
        )
        buf.extend(chunk)
        if len(buf) > MAX_HEADER_BYTES:
            return None
        if buf.endswith(b"\r\n\r\n"):
            return bytes(buf)
        if len(buf) == 2 and buf == b"\r\n":
            return None


class IPv4HTTPProxyServer:
    """Asyncio IPv4-only HTTP/HTTPS CONNECT proxy server."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 18888,
        username: str = "",
        password: str = "",
        logger: logging.Logger | None = None,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.username = username
        self.password = password
        self.logger = logger or logging.getLogger("giz_home_proxy")
        self._server: asyncio.AbstractServer | None = None

    async def start(self) -> None:
        """Bind and start accepting proxy connections."""
        self._server = await asyncio.start_server(
            self._handle_client,
            host=self.host,
            port=self.port,
            family=socket.AF_INET,
            reuse_address=True,
            backlog=256,
        )
        sock = self._server.sockets[0]
        actual_host, actual_port = sock.getsockname()[:2]
        self.port = actual_port
        auth_label = "kimlik doğrulamalı" if (self.username or self.password) else "kimliksiz"
        self.logger.info(
            "Native IPv4 HTTP proxy aktif: %s:%d (%s)",
            actual_host,
            actual_port,
            auth_label,
        )

    async def close(self) -> None:
        """Stop accepting new connections and close the listening socket."""
        if self._server is not None:
            self._server.close()
            try:
                await asyncio.wait_for(self._server.wait_closed(), timeout=5.0)
            except Exception:
                pass
            self._server = None

    async def serve_forever(self) -> None:
        """Run server until cancelled."""
        if self._server is None:
            await self.start()
        assert self._server is not None
        async with self._server:
            await self._server.serve_forever()

    async def _handle_client(
        self,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
    ) -> None:
        _configure_socket(client_writer)
        remote_writer: asyncio.StreamWriter | None = None
        try:
            try:
                raw_head = await _read_http_head(client_reader)
            except (asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, OSError):
                return
            if not raw_head:
                return

            lines = raw_head.decode("latin-1", errors="replace").split("\r\n")
            if not lines or not lines[0].strip():
                return

            req_parts = lines[0].split()
            if len(req_parts) != 3:
                await _send_error(client_writer, "400 Bad Request", "Malformed request line")
                return

            method, target, version = req_parts
            raw_headers: list[tuple[str, str]] = []
            headers_lower: dict[str, str] = {}
            for line in lines[1:]:
                if not line:
                    continue
                if ":" not in line:
                    continue
                k, v = line.split(":", 1)
                k_clean = k.strip()
                v_clean = v.strip()
                raw_headers.append((k_clean, v_clean))
                headers_lower[k_clean.lower()] = v_clean

            if not verify_proxy_auth(headers_lower, self.username, self.password):
                await _send_error(
                    client_writer,
                    "407 Proxy Authentication Required",
                    "Proxy authentication required",
                    extra_headers=['Proxy-Authenticate: Basic realm="GizHomeProxy"'],
                )
                return

            if method.upper() == "CONNECT":
                parsed = _parse_connect_target(target)
                if not parsed:
                    await _send_error(client_writer, "400 Bad Request", "Invalid CONNECT target")
                    return
                dst_host, dst_port = parsed
                try:
                    remote_reader, remote_writer = await asyncio.wait_for(
                        asyncio.open_connection(dst_host, dst_port, family=socket.AF_INET),
                        timeout=CONNECT_TIMEOUT,
                    )
                except Exception as exc:
                    await _send_error(client_writer, "502 Bad Gateway", f"Upstream failed: {exc}")
                    return

                _configure_socket(remote_writer)
                client_writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await client_writer.drain()
                await _relay_bidirectional(
                    client_reader, client_writer, remote_reader, remote_writer
                )
                return

            # Plain HTTP proxy request (e.g. GET http://api.ipify.org/ HTTP/1.1)
            parts = urlsplit(target)
            if parts.scheme.lower() not in ("http",) or not parts.hostname:
                await _send_error(client_writer, "400 Bad Request", "Unsupported proxy URL")
                return
            dst_host = parts.hostname
            dst_port = parts.port or 80
            path = parts.path or "/"
            if parts.query:
                path = f"{path}?{parts.query}"

            try:
                remote_reader, remote_writer = await asyncio.wait_for(
                    asyncio.open_connection(dst_host, dst_port, family=socket.AF_INET),
                    timeout=CONNECT_TIMEOUT,
                )
            except Exception as exc:
                await _send_error(client_writer, "502 Bad Gateway", f"Upstream failed: {exc}")
                return

            _configure_socket(remote_writer)
            out_lines = [f"{method} {path} {version}"]
            has_host = False
            for k, v in raw_headers:
                kl = k.lower()
                if kl in ("proxy-authorization", "proxy-connection", "connection"):
                    continue
                if kl == "host":
                    has_host = True
                out_lines.append(f"{k}: {v}")
            if not has_host:
                host_hdr = dst_host if dst_port == 80 else f"{dst_host}:{dst_port}"
                out_lines.append(f"Host: {host_hdr}")
            out_lines.append("Connection: close")
            out_lines.append("")
            out_lines.append("")
            remote_writer.write("\r\n".join(out_lines).encode("latin-1", errors="replace"))
            await remote_writer.drain()

            await _relay_bidirectional(
                client_reader, client_writer, remote_reader, remote_writer
            )
        except Exception as exc:
            self.logger.debug("İstemci bağlantısı sonlandı: %s", exc)
        finally:
            await _close_writer(remote_writer)
            await _close_writer(client_writer)


async def _run_server(args: argparse.Namespace) -> None:
    logger = _setup_logger(None if args.no_log_file else args.log_file)
    settings = load_proxy_settings(args.config)
    if args.host:
        settings["host"] = args.host
    if args.port:
        settings["port"] = args.port

    server = IPv4HTTPProxyServer(
        host=settings["host"],
        port=settings["port"],
        username=settings["username"],
        password=settings["password"],
        logger=logger,
    )
    stop_event = asyncio.Event()

    loop = asyncio.get_running_loop()
    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                loop.add_signal_handler(sig, stop_event.set)
            except NotImplementedError:
                pass

    await server.start()
    try:
        await stop_event.wait()
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        logger.info("Native IPv4 HTTP proxy kapatılıyor...")
        await server.close()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="GizIndirimBot yerel IPv4-only HTTP CONNECT proxy sunucusu."
    )
    parser.add_argument("--config", default=DEFAULT_CONFIG_PATH, help="JSON ayar dosyası yolu.")
    parser.add_argument("--host", default=None, help="Dinlenecek IP (varsayılan: 127.0.0.1).")
    parser.add_argument("--port", type=int, default=None, help="Dinlenecek port (varsayılan: 18888).")
    parser.add_argument("--log-file", default=DEFAULT_LOG_PATH, help="Log dosyası yolu.")
    parser.add_argument("--no-log-file", action="store_true", help="Dosyaya log yazma.")
    args = parser.parse_args()
    try:
        asyncio.run(_run_server(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
