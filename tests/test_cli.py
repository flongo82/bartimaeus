import argparse
from pathlib import Path

import pytest

from bartimaeus import cli
from bartimaeus.config import Settings
from tests.fake_ha import TOKEN, FakeHomeAssistant


def settings_for(fake: FakeHomeAssistant) -> Settings:
    return Settings(ha_url=fake.base_url, ha_token=TOKEN, exposure="assist")


def test_main_reports_missing_configuration(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)  # nessun .env da trovare
    monkeypatch.delenv("HA_URL", raising=False)
    monkeypatch.delenv("HA_TOKEN", raising=False)

    assert cli.main(["catalogo"]) == 1
    assert "HA_URL" in capsys.readouterr().err


async def test_catalogo_prints_summary_and_catalog(
    fake_ha: FakeHomeAssistant, capsys: pytest.CaptureFixture[str]
) -> None:
    assert await cli._catalogo(settings_for(fake_ha), argparse.Namespace()) == 0

    out = capsys.readouterr().out
    assert out.startswith(
        "Home Assistant 2026.11.0: 11 entità (esposte ad Assist), 7 stanze, 2 piani"
    )
    assert "## Soggiorno (alias: salotto)" in out


async def test_cerca_prints_matches_with_state(
    fake_ha: FakeHomeAssistant, capsys: pytest.CaptureFixture[str]
) -> None:
    args = argparse.Namespace(testo="tapparelle", area="salotto", dominio=None)
    assert await cli._cerca(settings_for(fake_ha), args) == 0

    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1
    assert lines[0].startswith("- cover.tapparella_soggiorno | Tapparella soggiorno")
    assert lines[0].endswith("| stanza: Soggiorno | stato: open")


async def test_cerca_unknown_area(
    fake_ha: FakeHomeAssistant, capsys: pytest.CaptureFixture[str]
) -> None:
    args = argparse.Namespace(testo="luci", area="cantina", dominio=None)
    assert await cli._cerca(settings_for(fake_ha), args) == 1
    assert "cantina" in capsys.readouterr().out
