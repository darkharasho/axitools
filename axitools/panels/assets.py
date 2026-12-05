"""Self-hosted panel images: a guarded fetcher and a content-addressed store."""
import asyncio
import hashlib
import inspect
import ipaddress
import os
import re
import socket
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp

from axitools.panels.model import PanelError

MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_MESSAGE_BYTES = 25 * 1024 * 1024
FETCH_TIMEOUT_SECONDS = 15

_NAME_RE = re.compile(r"[0-9a-f]{32}\.(png|jpg|gif|webp)")


def sniff_ext(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    raise PanelError("image is not a png, jpg, gif or webp")


async def _default_resolve(host: str) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    return [info[4][0] for info in infos]


def _blocked(addr: str) -> bool:
    try:
        ip = ipaddress.ip_address(addr.split("%", 1)[0])
    except ValueError:
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return (not ip.is_global or ip.is_private or ip.is_loopback or ip.is_link_local
            or ip.is_reserved or ip.is_multicast or ip.is_unspecified)


class _PinnedResolver(aiohttp.abc.AbstractResolver):
    """Resolves only the host we already vetted, to only the addresses that passed."""

    def __init__(self, host: str, addrs: list[str]):
        self._host = host.lower()
        self._addrs = list(dict.fromkeys(addrs))

    async def resolve(self, host, port=0, family=socket.AF_INET):
        if host.lower() != self._host:
            raise OSError(f"host {host} was not vetted")
        return [
            {
                "hostname": host,
                "host": addr,
                "port": port,
                "family": socket.AF_INET6 if ":" in addr else socket.AF_INET,
                "proto": 0,
                "flags": socket.AI_NUMERICHOST,
            }
            for addr in self._addrs
        ]

    async def close(self) -> None:
        return None


async def fetch_image(url: str, *, resolve=None, session_factory=aiohttp.ClientSession) -> bytes:
    try:
        parts = urlsplit(url)
        hostname = parts.hostname
    except ValueError:
        raise PanelError(f"image URL is not valid: {url}") from None
    if parts.scheme not in ("http", "https") or not hostname:
        raise PanelError(f"image URL must be http or https: {url}")
    resolver = resolve or _default_resolve
    try:
        addrs = resolver(hostname)
        if inspect.isawaitable(addrs):
            addrs = await addrs
    except OSError:
        raise PanelError(f"could not resolve image host: {url}") from None
    if not addrs:
        raise PanelError(f"could not resolve image host: {url}")
    if any(_blocked(a) for a in addrs):
        raise PanelError(f"image host is not allowed (private or reserved address): {url}")

    timeout = aiohttp.ClientTimeout(total=FETCH_TIMEOUT_SECONDS)
    # Connect only to the addresses vetted above; the URL keeps the hostname so TLS/SNI stay correct.
    connector = aiohttp.TCPConnector(resolver=_PinnedResolver(hostname, addrs))
    try:
        async with session_factory(timeout=timeout, connector=connector) as session:
            async with session.get(url, allow_redirects=False) as resp:
                if 300 <= resp.status < 400:
                    raise PanelError(f"image URL redirects; give the final image URL: {url}")
                if resp.status != 200:
                    raise PanelError(f"could not fetch image (HTTP {resp.status}): {url}")
                data = bytearray()
                async for chunk in resp.content.iter_chunked(64 * 1024):
                    data.extend(chunk)
                    if len(data) > MAX_IMAGE_BYTES:
                        raise PanelError(f"image is too large; at most 8 MB: {url}")
                return bytes(data)
    except asyncio.TimeoutError:
        raise PanelError(f"image download timed out after {FETCH_TIMEOUT_SECONDS}s: {url}") from None
    except aiohttp.ClientError as exc:
        raise PanelError(f"could not fetch image ({type(exc).__name__}): {url}") from None


class AssetStore:
    def __init__(self, root: Path):
        self.root = Path(root)

    def path(self, name: str) -> Path:
        if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
            raise PanelError("invalid asset name")
        return self.root / name

    def exists(self, name: str) -> bool:
        return self.path(name).is_file()

    def size(self, name: str) -> int:
        return self.path(name).stat().st_size

    def save(self, data: bytes) -> str:
        name = f"{hashlib.sha256(data).hexdigest()[:32]}.{sniff_ext(data)}"
        target = self.path(name)
        if target.is_file():
            return name
        self.root.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.root, prefix=".tmp-")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            os.replace(tmp, target)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        return name

    def gc(self, keep: set[str]) -> None:
        if not self.root.is_dir():
            return
        for entry in self.root.iterdir():
            if entry.name.startswith(".tmp-"):
                continue  # a save() in flight owns it
            if entry.is_file() and entry.name not in keep:
                entry.unlink(missing_ok=True)
