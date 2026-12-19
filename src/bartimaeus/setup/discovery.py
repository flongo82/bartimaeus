"""Finding Home Assistant in the house's network, without asking its address.

Home Assistant announces itself with multicast DNS as `_home-assistant._tcp`,
and its announcement says its name and its addresses. One question on the
network (a "legacy unicast" one, from an ordinary port: the answer comes
straight back) and a short wait are enough; nothing else is needed, no
library. Then the usual addresses are tried too (this computer,
homeassistant.local), for a Home Assistant whose announcements do not reach
here.

A candidate counts only if it answers like Home Assistant: /auth/providers,
which needs no sign-in, lists its login methods.
"""

from __future__ import annotations

import asyncio
import contextlib
import socket
import struct
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import aiohttp

SERVICE = "_home-assistant._tcp.local"
MDNS = ("224.0.0.251", 5353)
LISTEN = 1.5
USUAL = ("http://127.0.0.1:8123", "http://homeassistant.local:8123")
TIMEOUT = aiohttp.ClientTimeout(total=4)

PTR, TXT, SRV, A = 12, 16, 33, 1


@dataclass(frozen=True)
class Found:
    url: str
    # Its name, as Home Assistant says it ("Home"); None if it did not say.
    name: str | None = None


def query(name: str = SERVICE) -> bytes:
    """A DNS question for the PTR records of `name`."""
    # ID 0, as mDNS wants; a random one would mark it as a legacy question only.
    header = struct.pack("!HHHHHH", 0, 0, 1, 0, 0, 0)
    return header + _encode(name) + struct.pack("!HH", PTR, 1)


def parse(packet: bytes) -> list[Found]:
    """The Home Assistants an mDNS answer announces (several records may come together)."""
    try:
        records = _records(packet)
    except (IndexError, struct.error, UnicodeDecodeError, ValueError):
        return []
    instances = [data for kind, owner, data in records if kind == PTR and owner == SERVICE]
    by_owner: dict[tuple[int, str], Any] = {(kind, owner): data for kind, owner, data in records}
    found = []
    for instance in instances:
        txt: dict[str, str] = by_owner.get((TXT, instance), {})
        srv = by_owner.get((SRV, instance))
        url = txt.get("internal_url") or txt.get("base_url")
        if not url and srv is not None:
            port, target = srv
            address = by_owner.get((A, target))
            if address:
                url = f"http://{address}:{port}"
        if url:
            found.append(Found(url.rstrip("/"), txt.get("location_name") or None))
    return found


async def listen(seconds: float = LISTEN) -> list[Found]:
    """Ask the network and gather the answers for a little while."""
    loop = asyncio.get_running_loop()
    found: list[Found] = []

    class Protocol(asyncio.DatagramProtocol):
        def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
            found.extend(parse(data))

    try:
        transport, _ = await loop.create_datagram_endpoint(Protocol, sock=_socket())
    except OSError:
        return []
    try:
        transport.sendto(query(), MDNS)
        await asyncio.sleep(seconds)
    except OSError:
        pass
    finally:
        transport.close()
    return found


def _socket() -> socket.socket:
    """On the mDNS port next to the others listening there, to hear the answers
    sent to everyone too; if that port cannot be shared, on any port, and
    only the answers sent straight back arrive."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        sock.bind(("", MDNS[1]))
        group = struct.pack("4s4s", socket.inet_aton(MDNS[0]), socket.inet_aton("0.0.0.0"))
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, group)
    except OSError:
        sock.close()
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        sock.bind(("0.0.0.0", 0))
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
    sock.setblocking(False)
    return sock


async def is_home_assistant(url: str) -> bool:
    """Whether Home Assistant answers at this address (without signing in)."""
    if urlsplit(url).scheme not in ("http", "https"):
        return False
    try:
        async with (
            aiohttp.ClientSession(timeout=TIMEOUT) as session,
            session.get(f"{url.rstrip('/')}/auth/providers") as response,
        ):
            if response.status != 200:
                return False
            data = await response.json(content_type=None)
    except (aiohttp.ClientError, TimeoutError, ValueError, UnicodeError):
        return False
    return isinstance(data, dict) and isinstance(data.get("providers"), list)


async def find(usual: Iterable[str] = USUAL, *, seconds: float = LISTEN) -> list[Found]:
    """The Home Assistants that answer: the announced ones first, then the usual addresses."""
    candidates: dict[str, Found] = {}
    for item in [*await listen(seconds), *(Found(u) for u in usual)]:
        # The same house announced twice, or also at a usual address: once.
        if item.url not in candidates or candidates[item.url].name is None:
            candidates[item.url] = item
    answers = await asyncio.gather(*(is_home_assistant(u) for u in candidates))
    return [item for item, ok in zip(candidates.values(), answers, strict=True) if ok]


def normalize(text: str) -> str | None:
    """An address the user wrote, made usable: "192.168.1.10" -> http://192.168.1.10:8123."""
    text = text.strip().rstrip("/")
    if not text or any(c.isspace() for c in text):
        return None
    if "://" not in text:
        text = f"http://{text}"
    parts = urlsplit(text)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    with contextlib.suppress(ValueError):
        if parts.port is None and parts.scheme == "http":
            text = f"{parts.scheme}://{parts.netloc}:8123{parts.path}"
        return text
    return None


# --- DNS, as much as needed ------------------------------------------------------------


def _encode(name: str) -> bytes:
    out = b""
    for label in name.rstrip(".").split("."):
        raw = label.encode()
        out += bytes([len(raw)]) + raw
    return out + b"\0"


def _name(packet: bytes, offset: int) -> tuple[str, int]:
    """A name, following compression pointers; returns it and where it ends."""
    labels: list[str] = []
    end = None
    for _ in range(64):  # a loop of pointers ends here
        length = packet[offset]
        if length & 0xC0 == 0xC0:
            pointer = ((length & 0x3F) << 8) | packet[offset + 1]
            if end is None:
                end = offset + 2
            offset = pointer
            continue
        if length == 0:
            return ".".join(labels), (end if end is not None else offset + 1)
        labels.append(packet[offset + 1 : offset + 1 + length].decode())
        offset += 1 + length
    raise ValueError("name too long")


def _records(packet: bytes) -> list[tuple[int, str, Any]]:
    _, _, questions, answers, authority, additional = struct.unpack_from("!HHHHHH", packet)
    offset = 12
    for _ in range(questions):
        _, offset = _name(packet, offset)
        offset += 4
    records = []
    for _ in range(answers + authority + additional):
        owner, offset = _name(packet, offset)
        kind, _, _, length = struct.unpack_from("!HHIH", packet, offset)
        offset += 10
        data = packet[offset : offset + length]
        if kind == PTR:
            records.append((kind, owner, _name(packet, offset)[0]))
        elif kind == SRV:
            _, _, port = struct.unpack_from("!HHH", data)
            records.append((kind, owner, (port, _name(packet, offset + 6)[0])))
        elif kind == TXT:
            records.append((kind, owner, _txt(data)))
        elif kind == A and length == 4:
            records.append((kind, owner, socket.inet_ntoa(data)))
        offset += length
    return records


def _txt(data: bytes) -> dict[str, str]:
    values = {}
    offset = 0
    while offset < len(data):
        length = data[offset]
        item = data[offset + 1 : offset + 1 + length].decode(errors="replace")
        key, _, value = item.partition("=")
        values[key.lower()] = value
        offset += 1 + length
    return values
