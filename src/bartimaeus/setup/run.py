"""`bartimaeus setup`: the page on this computer, and the conversation behind it."""

from __future__ import annotations

import asyncio
import contextlib
import secrets
import webbrowser
from collections.abc import Awaitable, Callable

from aiohttp import web

from bartimaeus.config import ConfigError, Settings
from bartimaeus.languages import use_folder
from bartimaeus.policy import load_policy
from bartimaeus.server import DEFAULT_PORT
from bartimaeus.setup.computer import Places, RealShell
from bartimaeus.setup.installer import Installer, Tools
from bartimaeus.setup.page import PageConversation, make_app
from bartimaeus.setup.texts import setup_texts

SETUP_PORT = 8766
# After the last sentence, time for the page to read it before the server stops.
LAST_WORDS = 3.0


async def run_setup(
    settings: Settings,
    *,
    port: int = SETUP_PORT,
    serve_port: int = DEFAULT_PORT,
    browser: bool = True,
    tools: Tools | None = None,
    opened: Callable[[str], Awaitable[None]] | None = None,
) -> int:
    """Serve the page until the conversation ends; 0 if the setup reached its end.

    `opened` is for the tests: it gets the printed link, and plays the browser.
    """
    # The words of a language Bartimaeus prepared for this house, if any.
    use_folder(settings.state_dir / "languages")
    key = secrets.token_urlsafe(24)
    origin = f"http://127.0.0.1:{port}"
    talk = PageConversation()
    runner = web.AppRunner(make_app(talk, key, origin), access_log=None)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", port).start()
    except OSError as err:
        await runner.cleanup()
        raise ConfigError(
            f"Cannot open the setup page on port {port}: {err.strerror or err} "
            "(another setup running? choose another with --port)"
        ) from None
    link = f"{origin}/?key={key}"
    print(
        "To set Bartimaeus up, open this link in a browser of this computer:\n"
        f"  {link}\n"
        "(Ctrl+C to stop: the setup resumes from where it stopped.)",
        flush=True,
    )
    browsing = None
    if opened is not None:
        browsing = asyncio.create_task(opened(link))
    elif browser:
        with contextlib.suppress(Exception):
            await asyncio.to_thread(webbrowser.open, link)
    try:
        await talk.opened.wait()
        if talk.browser_language:
            talk.texts = setup_texts(talk.browser_language)
        installer = Installer(
            talk,
            tools or Tools(RealShell(), Places.of()),
            config_dir=settings.config_dir,
            page_origin=origin,
            model=settings.model,
            policy=load_policy(settings.policy_path),
            serve_port=serve_port,
        )
        done = await installer.run()
        talk.finish()
        await asyncio.sleep(LAST_WORDS)
        print(
            "Setup finished."
            if done
            else "Setup stopped: run `bartimaeus setup` again to resume from there."
        )
        return 0 if done else 1
    finally:
        if browsing is not None:
            browsing.cancel()
            await asyncio.gather(browsing, return_exceptions=True)
        await runner.cleanup()
