"""Finding Home Assistant: the announcements on the network, and the addresses written by hand."""

import socket
import struct

import pytest

from bartimaeus.setup import discovery
from bartimaeus.setup.discovery import SERVICE, Found
from tests.fake_ha import FakeHomeAssistant

INSTANCE = f"Casa.{SERVICE}"


def name(text: str) -> bytes:
    return discovery._encode(text)


def record(owner: bytes, kind: int, data: bytes) -> bytes:
    return owner + struct.pack("!HHIH", kind, 0x8001, 120, len(data)) + data


def txt(**values: str) -> bytes:
    out = b""
    for key, value in values.items():
        item = f"{key}={value}".encode()
        out += bytes([len(item)]) + item
    return out


def announcement(*, with_url: bool) -> bytes:
    """An answer as Home Assistant sends it: PTR, then SRV, TXT and A, with compression."""
    header = struct.pack("!HHHHHH", 0, 0x8400, 0, 1, 0, 3)
    service_at = len(header)
    service = name(SERVICE)
    # The instance's name in the PTR: "Casa" and then a pointer to the service's name.
    instance = b"\x04Casa" + struct.pack("!H", 0xC000 | service_at)
    ptr = record(service, discovery.PTR, instance)
    instance_at = service_at + len(service) + 10
    pointer = struct.pack("!H", 0xC000 | instance_at)
    srv = record(pointer, discovery.SRV, struct.pack("!HHH", 0, 0, 8123) + name("casa.local"))
    values = {"location_name": "Casa", "version": "2026.11.1"}
    if with_url:
        values["internal_url"] = "http://homeassistant.lan:8123"
    text = record(pointer, discovery.TXT, txt(**values))
    address = record(name("casa.local"), discovery.A, socket.inet_aton("10.0.0.7"))
    return header + ptr + srv + text + address


def test_the_announcement_gives_the_address_home_assistant_says() -> None:
    assert discovery.parse(announcement(with_url=True)) == [
        Found("http://homeassistant.lan:8123", "Casa")
    ]


def test_without_an_address_it_is_put_together() -> None:
    assert discovery.parse(announcement(with_url=False)) == [Found("http://10.0.0.7:8123", "Casa")]


@pytest.mark.parametrize(
    "packet",
    [b"", b"\x00" * 5, announcement(with_url=True)[:40], b"\x00" * 12 + b"\xc0\x0c" * 10],
)
def test_broken_packets_are_nothing(packet: bytes) -> None:
    assert discovery.parse(packet) == []


def test_the_question_asks_for_home_assistant() -> None:
    packet = discovery.query()
    assert struct.unpack_from("!HHHHHH", packet) == (0, 0, 1, 0, 0, 0)
    assert packet[12:] == name(SERVICE) + struct.pack("!HH", discovery.PTR, 1)


@pytest.mark.parametrize(
    ("written", "expected"),
    [
        ("192.168.1.10", "http://192.168.1.10:8123"),
        ("http://192.168.1.10:8123/", "http://192.168.1.10:8123"),
        ("homeassistant.local", "http://homeassistant.local:8123"),
        ("https://casa.example.org", "https://casa.example.org"),
        ("ftp://casa", None),
        ("la mia casa", None),
        ("", None),
    ],
)
def test_an_address_written_by_hand(written: str, expected: str | None) -> None:
    assert discovery.normalize(written) == expected


async def test_only_home_assistant_counts(fake_ha: FakeHomeAssistant) -> None:
    assert await discovery.is_home_assistant(fake_ha.base_url)
    assert not await discovery.is_home_assistant(f"{fake_ha.base_url}/somewhere-else")
    assert not await discovery.is_home_assistant("http://127.0.0.1:9")


async def test_find_tries_the_usual_addresses_too(
    fake_ha: FakeHomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def announced(seconds: float) -> list[Found]:
        return [Found(fake_ha.base_url, "Casa"), Found("http://127.0.0.1:9", "Spenta")]

    monkeypatch.setattr(discovery, "listen", announced)
    found = await discovery.find([fake_ha.base_url, "http://127.0.0.1:9"])
    # Once, with its name; the one that does not answer, not at all.
    assert found == [Found(fake_ha.base_url, "Casa")]
