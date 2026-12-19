"""The setup's page: a small conversation in the browser, on this computer only.

    GET  /?key=…         the link the setup command prints: it gives the
                         cookie, then sends to /
    GET  /               the page (only with the cookie)
    GET  /api/state      what was said so far, and the question waiting
    POST /api/answer     {"id", "value"}: the answer to the question waiting
    GET  /auth/callback  where Home Assistant's sign-in sends the browser back

What keeps it safe (the Claude key and the sign-in pass through here):
- it listens on 127.0.0.1 only;
- the page and its API need a cookie that only the printed link gives: a
  random key, compared in constant time. Another site cannot read what was
  said or answer, nor can another user of this computer;
- answers come only as JSON from the page itself (Origin checked), and the
  Host header must be this very address, so a site renamed to 127.0.0.1
  (DNS rebinding) is refused;
- the sign-in's code is taken only together with the `state` of the
  sign-in question waiting;
- nothing the page receives goes into the logs.
"""

from __future__ import annotations

import asyncio
import hmac
import itertools
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from importlib import resources
from typing import Any, Literal, Protocol

from aiohttp import web

from bartimaeus.setup.texts import SetupTexts, browser_language, setup_texts

Kind = Literal["text", "secret", "yes_no", "choice", "link", "ok"]
COOKIE = "bartimaeus_setup"
MAX_TEXT = 2000
MAX_SECRET = 500


@dataclass(frozen=True)
class Question:
    kind: Kind
    text: str
    # For "choice": (value, label) pairs.
    options: tuple[tuple[str, str], ...] = ()
    # For "link": where the button goes, and the sign-in's state.
    url: str | None = None
    state: str | None = None
    # For "link" and "ok": the button's label.
    button: str | None = None


class Conversation(Protocol):
    """How the installer talks with the user: the page, or a script in the tests."""

    texts: SetupTexts

    def say(self, text: str) -> None: ...

    async def ask(self, question: Question) -> str: ...


class PageConversation:
    """The conversation the page shows: what was said, and the question waiting."""

    def __init__(self, texts: SetupTexts | None = None) -> None:
        self.texts = texts or setup_texts(None)
        self.finished = False
        # Set at the first view of the page, with the browser's language.
        self.opened = asyncio.Event()
        self.browser_language: str | None = None
        self._said: list[dict[str, str]] = []
        self._ids = itertools.count(1)
        self._waiting: tuple[int, Question, asyncio.Future[str]] | None = None

    def say(self, text: str) -> None:
        self._said.append({"from": "bartimaeus", "text": text})

    async def ask(self, question: Question) -> str:
        self.say(question.text)
        future: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        self._waiting = (next(self._ids), question, future)
        try:
            return await future
        finally:
            self._waiting = None

    def finish(self) -> None:
        self.finished = True

    def state(self) -> dict[str, Any]:
        question = None
        if self._waiting is not None:
            number, asked, _ = self._waiting
            question = {
                "id": number,
                "kind": asked.kind,
                "options": [{"value": v, "label": label} for v, label in asked.options],
                "url": asked.url,
                "button": asked.button,
            }
        return {
            "said": list(self._said),
            "question": question,
            "finished": self.finished,
            "texts": self.texts.page(),
        }

    def answer(self, number: Any, value: Any) -> bool:
        """The answer to the question waiting; False if it is not one."""
        if self._waiting is None or not isinstance(value, str):
            return False
        waiting, question, future = self._waiting
        if number != waiting or future.done():
            return False
        value = value.strip()
        match question.kind:
            case "yes_no":
                if value not in ("yes", "no"):
                    return False
                shown = self.texts("page_yes" if value == "yes" else "page_no")
            case "choice" | "ok":
                labels = dict(question.options) if question.kind == "choice" else {"ok": ""}
                if value not in labels:
                    return False
                shown = labels[value] or (question.button or "")
            case "text":
                if not value or len(value) > MAX_TEXT:
                    return False
                shown = value
            case "secret":
                if not value or len(value) > MAX_SECRET:
                    return False
                shown = self.texts("you_secret")
            case _:  # "link": only the sign-in's callback answers it
                return False
        self._said.append({"from": "you", "text": shown})
        future.set_result(value)
        return True

    def signed_in(self, state: str, code: str) -> bool:
        """Home Assistant sent the browser back with the sign-in's code."""
        if self._waiting is None or not code:
            return False
        _, question, future = self._waiting
        expected = question.state or ""
        if question.kind != "link" or not expected or future.done():
            return False
        if not hmac.compare_digest(state.encode(), expected.encode()):
            return False
        self._said.append({"from": "you", "text": self.texts("you_signed_in")})
        future.set_result(code)
        return True


def _static(name: str) -> str:
    return (resources.files("bartimaeus.setup") / "static" / name).read_text(encoding="utf-8")


Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]

_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
        "img-src 'self'; form-action 'none'; frame-ancestors 'none'; base-uri 'none'"
    ),
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "no-store",
}


def make_app(conversation: PageConversation, key: str, origin: str) -> web.Application:
    """The page's web application; `origin` is its own address, http://127.0.0.1:PORT."""
    host = origin.split("://", 1)[1].rstrip("/")

    def allowed(request: web.Request) -> bool:
        cookie = request.cookies.get(COOKIE, "")
        return hmac.compare_digest(cookie.encode(), key.encode())

    @web.middleware
    async def guard(request: web.Request, handler: Handler) -> web.StreamResponse:
        if request.host != host:
            raise web.HTTPBadRequest(text="Wrong address")
        response = await handler(request)
        response.headers.update(_HEADERS)
        return response

    def html(body: str, *, status: int = 200) -> web.Response:
        return web.Response(text=body, status=status, content_type="text/html", charset="utf-8")

    async def page(request: web.Request) -> web.StreamResponse:
        given = request.query.get("key")
        if given is not None:
            if not hmac.compare_digest(given.encode(), key.encode()):
                raise web.HTTPForbidden(text="Wrong key")
            response = web.HTTPFound("/")
            response.set_cookie(COOKIE, key, httponly=True, samesite="Lax", path="/")
            raise response
        texts = conversation.texts
        if not allowed(request):
            language = browser_language(request.headers.get("Accept-Language"))
            texts = setup_texts(language) if language else texts
            return html(_locked(texts), status=403)
        if not conversation.opened.is_set():
            conversation.browser_language = browser_language(request.headers.get("Accept-Language"))
            conversation.opened.set()
        return html(
            _static("page.html")
            .replace("{lang}", texts.code)
            .replace("{title}", _escape(texts("page_title")))
        )

    async def state(request: web.Request) -> web.Response:
        if not allowed(request):
            raise web.HTTPForbidden()
        return web.json_response(conversation.state())

    async def answer(request: web.Request) -> web.Response:
        if not allowed(request) or request.headers.get("Origin") != origin.rstrip("/"):
            raise web.HTTPForbidden()
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType()
        try:
            data = await request.json()
        except ValueError:
            raise web.HTTPBadRequest() from None
        if not isinstance(data, dict):
            raise web.HTTPBadRequest()
        accepted = conversation.answer(data.get("id"), data.get("value"))
        return web.json_response({"accepted": accepted, **conversation.state()})

    async def callback(request: web.Request) -> web.Response:
        conversation.signed_in(request.query.get("state", ""), request.query.get("code", ""))
        # Back to the page by the page's own hand: the cookie travels again.
        return html(_static("callback.html"))

    async def static(request: web.Request) -> web.Response:
        name = request.match_info["name"]
        types = {"page.js": "text/javascript", "page.css": "text/css"}
        if name not in types:
            raise web.HTTPNotFound()
        return web.Response(text=_static(name), content_type=types[name], charset="utf-8")

    app = web.Application(middlewares=[guard], client_max_size=16 * 1024)
    app.router.add_get("/", page)
    app.router.add_get("/api/state", state)
    app.router.add_post("/api/answer", answer)
    app.router.add_get("/auth/callback", callback)
    app.router.add_get("/static/{name}", static)
    return app


def _locked(texts: SetupTexts) -> str:
    return (
        f'<!doctype html><html lang="{texts.code}"><meta charset="utf-8">'
        f"<title>{_escape(texts('page_title'))}</title>"
        f"<p>{_escape(texts('page_locked'))}</p></html>"
    )


def _escape(text: str) -> str:
    return (
        text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")
    )
