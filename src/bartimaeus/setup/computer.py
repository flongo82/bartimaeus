"""What the setup does on this computer: the voice services and Bartimaeus's own.

All of them are services of the user, never of the system: nothing here
needs sudo. Whisper and Piper run in rootless Podman containers written with
Quadlet, like the sandbox's (dev/sandbox/sandbox.sh); Bartimaeus runs as a
plain systemd user service, from the Python it was installed with.

Nothing is installed on the computer itself: what is missing (Podman, the
NVIDIA Container Toolkit) is said, and the user or whoever helps them
installs it.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import socket
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Any, Literal, Protocol

WHISPER = "bartimaeus-whisper"
PIPER = "bartimaeus-piper"
SERVE = "bartimaeus"
WHISPER_IMAGE = "docker.io/rhasspy/wyoming-whisper:3.11.1"
PIPER_IMAGE = "docker.io/rhasspy/wyoming-piper:2.5.7"
# Piper's list of voices, inside that image.
PIPER_VOICES = "/usr/src/wyoming_piper/voices.json"
WHISPER_PORT = 10300
PIPER_PORT = 10200
GPU_MODEL = "large-v3-turbo"
CUDA_LIBS = "cuda-libs"
# The names of the house for Whisper (see bartimaeus.speech_hints), in its data folder.
PROMPT_FILE = "prompt.txt"
PROMPT_ENV = "WYO_WHISPER_INITIAL_PROMPT_FILE"
# How the units the setup writes begin: only those it may change.
SETUP_MARK = "# Written by `bartimaeus setup`"
QUADLET = ("/usr/libexec/podman/quadlet", "/usr/lib/podman/quadlet")
CDI = ("/etc/cdi", "/var/run/cdi")
# What the voice services download, roughly, for the question to the user.
DOWNLOAD_GPU = "4 GB"
DOWNLOAD_CPU = "2 GB"

Podman = Literal["ok", "missing", "old"]
Gpu = Literal["ok", "not_listed", "missing"]


class Shell(Protocol):
    """Runs a program; the tests use a fake."""

    async def run(self, args: Sequence[str], *, timeout: float | None = 120) -> tuple[int, str]: ...


class RealShell:
    async def run(self, args: Sequence[str], *, timeout: float | None = 120) -> tuple[int, str]:
        try:
            process = await asyncio.create_subprocess_exec(
                *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
            )
        except OSError as err:
            return 127, str(err)
        try:
            output, _ = await asyncio.wait_for(process.communicate(), timeout)
        except TimeoutError:
            process.kill()
            await process.wait()
            return 124, "timed out"
        return process.returncode or 0, output.decode(errors="replace")


@dataclass(frozen=True)
class Places:
    """Where the services' files go (XDG folders of the user)."""

    quadlet: Path
    systemd: Path
    data: Path

    @classmethod
    def of(cls, env: dict[str, str] | None = None) -> Places:
        env = dict(os.environ) if env is None else env
        home = Path.home()
        config = Path(env.get("XDG_CONFIG_HOME") or home / ".config")
        data = Path(env.get("XDG_DATA_HOME") or home / ".local" / "share")
        return cls(
            config / "containers" / "systemd", config / "systemd" / "user", data / "bartimaeus"
        )


# --- What this computer has -------------------------------------------------------------


def podman() -> Podman:
    if shutil.which("podman") is None:
        return "missing"
    return "ok" if any(Path(p).exists() for p in QUADLET) else "old"


def gpu() -> Gpu:
    """Whether Podman can give the NVIDIA card to a container (the CDI list names it)."""
    for folder in CDI:
        with contextlib.suppress(OSError):
            for path in Path(folder).iterdir():
                with contextlib.suppress(OSError):
                    if "nvidia.com/gpu" in path.read_text(errors="replace"):
                        return "ok"
    if shutil.which("nvidia-smi") or Path("/proc/driver/nvidia").exists():
        return "not_listed"
    return "missing"


async def wyoming_answers(host: str, port: int, *, timeout: float = 3.0) -> bool:
    """Whether a Wyoming service answers. An open port is not enough: Podman accepts
    the connection even before the service listens inside."""
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
    except (OSError, TimeoutError):
        return False
    try:
        writer.write(b'{"type": "describe"}\n')
        await writer.drain()
        line = await asyncio.wait_for(reader.readline(), timeout)
        return json.loads(line or b"{}").get("type") == "info"
    except (OSError, TimeoutError, ValueError):
        return False
    finally:
        writer.close()
        with contextlib.suppress(OSError):
            await writer.wait_closed()


async def port_open(host: str, port: int, *, timeout: float = 1.0) -> bool:
    """Whether some program already accepts connections at this address and port."""
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
    except (OSError, TimeoutError):
        return False
    writer.close()
    with contextlib.suppress(OSError):
        await writer.wait_closed()
    return True


def address_towards(host: str) -> str:
    """This computer's address as another one sees it (no packet is sent)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        try:
            sock.connect((host, 9))
            return str(sock.getsockname()[0])
        except OSError:
            return "127.0.0.1"


def is_this_computer(host: str) -> bool:
    """Whether a host name or address is this very computer."""
    try:
        addresses = {info[4][0] for info in socket.getaddrinfo(host, None, socket.AF_INET)}
    except OSError:
        return False
    for address in addresses:
        if address.startswith("127."):
            return True
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            try:
                sock.bind((address, 0))
                return True
            except OSError:
                continue
    return False


# --- The voice services -------------------------------------------------------------


def whisper_unit(places: Places, *, listen: str, language: str, card: bool) -> str:
    folder = places.data / "whisper"
    common = f"""\
{SETUP_MARK}: run it again to change it.
[Unit]
Description=Whisper speech recognition for Home Assistant (Bartimaeus)

[Container]
ContainerName={WHISPER}
Image={WHISPER_IMAGE}
Network=pasta
PublishPort={listen}:{WHISPER_PORT}:{WHISPER_PORT}
Volume={folder}:/data
"""
    if card:
        middle = f"""\
# The NVIDIA card, by the name the NVIDIA Container Toolkit gives it.
AddDevice=nvidia.com/gpu=all
SecurityLabelDisable=true
# cuBLAS and cuDNN are not in the image: the setup put them here.
Environment=LD_LIBRARY_PATH={_LIBS.format(name="cublas")}:{_LIBS.format(name="cudnn")}
# The names of the house, which Whisper then writes better: the setup keeps
# the file up to date. The file must be there, even empty.
Environment={PROMPT_ENV}=/data/{PROMPT_FILE}
Exec=--device cuda --language {language} --stt-library faster-whisper \
  --model {GPU_MODEL} --vad-filter
"""
    else:
        middle = f"""\
# On the processor: Canary-1b-v2 (int8), which takes the language as part of its prompt.
Exec=--language {language} --stt-library onnx-asr --onnx-quantization int8
"""
    return common + middle + _SERVICE.format(start=900) + "MemorySwapMax=0\n" + _INSTALL


class UnitNotOurs(Exception):
    """A unit by one of the setup's names, written by someone else: never overwritten."""

    def __init__(self, path: Path) -> None:
        super().__init__(f"{path} was not written by the setup")
        self.path = path


def not_ours(path: Path) -> bool:
    """Whether a unit by this name is there, written by someone else."""
    return path.exists() and not is_setup_unit(path)


def is_setup_unit(path: Path) -> bool:
    """Whether the setup wrote this unit (and so may change it)."""
    try:
        return path.read_text("utf-8").startswith(SETUP_MARK)
    except OSError:
        return False


def listen_on(path: Path, listen: str) -> None:
    """Make a voice service of the setup listen at another address of this computer."""
    text = path.read_text("utf-8")
    text = re.sub(r"^PublishPort=[^:\n]+:", f"PublishPort={listen}:", text, flags=re.M)
    path.write_text(text, encoding="utf-8")


def takes_prompt(places: Places) -> bool:
    """Whether the Whisper of this computer is the setup's, reading the names from a file."""
    try:
        return PROMPT_ENV in (places.quadlet / f"{WHISPER}.container").read_text("utf-8")
    except OSError:
        return False


def write_prompt(places: Places, text: str) -> bool:
    """Give Whisper the house's names (from its next start); False if it had them already."""
    path = places.data / "whisper" / PROMPT_FILE
    try:
        if path.read_text("utf-8") == text:
            return False
    except OSError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{PROMPT_FILE}.")
    with os.fdopen(handle, "w", encoding="utf-8") as file:
        file.write(text)
    os.chmod(temporary, 0o644)
    os.replace(temporary, path)
    return True


async def piper_voice(shell: Shell, language: str) -> str | None:
    """A voice of Piper's own list for a language ("de", "pt-BR"): of medium
    quality and of the language's region first. None if Piper has none."""
    command = ["podman", "run", "--rm", "--entrypoint", "cat", PIPER_IMAGE, PIPER_VOICES]
    code, output = await shell.run(command)
    if code != 0 or "{" not in output:
        return None
    try:
        voices = json.loads(output[output.index("{") :])
    except ValueError:
        return None
    parts = language.replace("_", "-").split("-")
    family, region = parts[0].lower(), (parts[1].upper() if len(parts) > 1 else "")
    found = [
        (key, voice)
        for key, voice in voices.items()
        if isinstance(voice, dict) and (voice.get("language") or {}).get("family") == family
    ]
    if not found:
        return None

    def rank(item: tuple[str, dict[str, Any]]) -> tuple[bool, bool, str]:
        key, voice = item
        other_region = bool(region) and voice["language"].get("region") != region
        return voice.get("quality") != "medium", other_region, key

    return min(found, key=rank)[0]


def piper_unit(places: Places, *, listen: str, voice: str) -> str:
    return (
        f"""\
{SETUP_MARK}: run it again to change it.
[Unit]
Description=Piper speech synthesis for Home Assistant (Bartimaeus)

[Container]
ContainerName={PIPER}
Image={PIPER_IMAGE}
Network=pasta
PublishPort={listen}:{PIPER_PORT}:{PIPER_PORT}
Volume={places.data / "piper"}:/data
Exec=--voice {voice}
"""
        + _SERVICE.format(start=300)
        + _INSTALL
    )


_LIBS = f"/data/{CUDA_LIBS}/nvidia/{{name}}/lib"
_SERVICE = """
[Service]
# Right after boot Podman's pause process may not be there yet.
ExecStartPre=/bin/sh -c '/usr/bin/pgrep -u %U -x catatonit >/dev/null || /bin/sleep 10'
Restart=on-failure
RestartSec=30
# The first start downloads the model.
TimeoutStartSec={start}
"""
_INSTALL = """
[Install]
WantedBy=default.target
"""


def serve_unit(*, listen: str, port: int, python: str = sys.executable) -> str:
    return f"""\
{SETUP_MARK}: run it again to change it.
[Unit]
Description=Bartimaeus, the voice assistant for Home Assistant
After=network-online.target
Wants=network-online.target

[Service]
ExecStart="{python}" -m bartimaeus serve --execute --host {listen} --port {port}
Restart=on-failure
RestartSec=10

[Install]
WantedBy=default.target
"""


class Services:
    """Writes the services' files and starts them, through `systemctl --user`."""

    def __init__(self, shell: Shell, places: Places) -> None:
        self.shell = shell
        self.places = places

    def write_unit(self, folder: Path, name: str, text: str) -> None:
        """Write a unit; one by the same name that the setup did not write stays as it is."""
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / name
        if path.exists() and not is_setup_unit(path):
            raise UnitNotOurs(path)
        handle, temporary = tempfile.mkstemp(dir=folder, prefix=f".{name}.")
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            file.write(text)
        os.replace(temporary, path)

    async def pull(self, image: str) -> str | None:
        """Download an image if it is not here yet; an error message, or None."""
        code, _ = await self.shell.run(["podman", "image", "exists", image])
        if code == 0:
            return None
        code, output = await self.shell.run(["podman", "pull", "--quiet", image], timeout=None)
        return None if code == 0 else _last_line(output)

    async def cuda_libraries(self) -> str | None:
        """cuBLAS 12 and cuDNN 9 for Whisper on the card, which its image does not carry.
        pip, in a throwaway container, unpacks NVIDIA's packages into Whisper's
        data folder: nothing is installed on this computer."""
        folder = self.places.data / "whisper"
        libs = folder / CUDA_LIBS / "nvidia"
        if (libs / "cublas/lib/libcublas.so.12").exists() and (
            libs / "cudnn/lib/libcudnn.so.9"
        ).exists():
            return None
        folder.mkdir(parents=True, exist_ok=True)
        code, output = await self.shell.run(
            [
                "podman", "run", "--rm", "--volume", f"{folder}:/data",
                "--security-opt", "label=disable",
                "--entrypoint", "/usr/src/.venv/bin/python3", WHISPER_IMAGE,
                "-m", "pip", "install", "--quiet", "--no-cache-dir", "--no-deps",
                "--only-binary=:all:", "--upgrade", "--target", f"/data/{CUDA_LIBS}",
                "nvidia-cublas-cu12==12.*", "nvidia-cudnn-cu12==9.*",
            ],
            timeout=None,
        )  # fmt: skip
        return None if code == 0 else _last_line(output)

    async def start(self, unit: str, *, enable: bool = False) -> str | None:
        """Reload the units and (re)start one; an error message, or None."""
        code, output = await self.shell.run(["systemctl", "--user", "daemon-reload"])
        if code != 0:
            return _last_line(output)
        if enable:
            # Quadlet's units are enabled by their [Install] section, not by systemctl.
            code, output = await self.shell.run(["systemctl", "--user", "enable", unit])
            if code != 0:
                return _last_line(output)
        code, output = await self.shell.run(["systemctl", "--user", "restart", unit], timeout=None)
        return None if code == 0 else _last_line(output)

    async def lingering(self) -> bool:
        code, output = await self.shell.run(
            ["loginctl", "show-user", os.environ.get("USER", ""), "--property=Linger"]
        )
        return code == 0 and output.strip() == "Linger=yes"

    async def linger(self) -> str | None:
        code, output = await self.shell.run(["loginctl", "enable-linger"])
        return None if code == 0 else _last_line(output)


def _last_line(output: str) -> str:
    lines = [line for line in output.strip().splitlines() if line.strip()]
    return lines[-1][:300] if lines else "unknown error"


# --- The integration, copied into Home Assistant's folder ---------------------------------


def integration_source() -> Path:
    """The integration's files: in the package when installed, in the repository otherwise."""
    packaged = resources.files("bartimaeus") / "integration" / "bartimaeus"
    if packaged.is_dir():
        return Path(str(packaged))
    return Path(__file__).resolve().parents[3] / "custom_components" / "bartimaeus"


def integration_version(source: Path | None = None) -> str:
    """The version in this integration's manifest."""
    manifest = json.loads(((source or integration_source()) / "manifest.json").read_text("utf-8"))
    return str(manifest["version"])


def integration_differs(ha_config: Path, source: Path | None = None) -> bool:
    """Whether the integration in Home Assistant's folder is not this one, file by file."""
    source = source or integration_source()
    target = ha_config / "custom_components" / "bartimaeus"
    if not target.is_dir():
        return True

    def files(root: Path) -> dict[Path, bytes]:
        return {
            path.relative_to(root): path.read_bytes()
            for path in root.rglob("*")
            if path.is_file() and "__pycache__" not in path.parts
        }

    return files(source) != files(target)


async def ha_folder(shell: Shell, config_dir: str, house: dict[str, object]) -> Path | None:
    """Home Assistant's configuration folder, if this computer can write in it.

    It is the same path when Home Assistant runs here directly, or the folder
    one of the user's Podman containers mounts there. A folder counts only if
    its saved settings are this house's (name and position), not another
    Home Assistant's.
    """
    candidates = [Path(config_dir)]
    code, output = await shell.run(["podman", "ps", "--format", "json"])
    if code == 0:
        with contextlib.suppress(ValueError, TypeError):
            for container in json.loads(output or "[]"):
                code, details = await shell.run(["podman", "inspect", container["Id"]])
                if code != 0:
                    continue
                for info in json.loads(details or "[]"):
                    for mount in info.get("Mounts") or []:
                        if mount.get("Destination") == config_dir and mount.get("Source"):
                            candidates.append(Path(mount["Source"]))
    for folder in candidates:
        if _is_this_house(folder, house) and os.access(folder, os.W_OK):
            return folder
    return None


def _is_this_house(folder: Path, house: dict[str, object]) -> bool:
    try:
        saved = json.loads((folder / ".storage" / "core.config").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    data = saved.get("data") if isinstance(saved, dict) else None
    if not isinstance(data, dict):
        return False
    return all(
        data.get(key) == house.get(key) for key in ("location_name", "latitude", "longitude")
    )


def copy_integration(ha_config: Path, source: Path | None = None) -> None:
    """Put the integration into custom_components, replacing an older copy whole."""
    source = source or integration_source()
    target = ha_config / "custom_components" / "bartimaeus"
    target.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(dir=target.parent, prefix=".bartimaeus-"))
    try:
        shutil.copytree(
            source, staging / "bartimaeus", ignore=shutil.ignore_patterns("__pycache__")
        )
        if target.exists():
            old = staging / "old"
            target.rename(old)
        (staging / "bartimaeus").rename(target)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
