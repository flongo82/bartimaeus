"""The setup's page and its texts: who can open it, and how answers reach the setup."""

import asyncio
import socket
from collections.abc import AsyncIterator

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bartimaeus.setup.page import COOKIE, PageConversation, Question, make_app
from bartimaeus.setup.texts import available, browser_language, setup_texts

KEY = "k" * 32


def test_every_language_says_what_english_says() -> None:
    english = setup_texts("en")
    assert set(available()) >= {"en", "it"}
    for code in available():
        texts = setup_texts(code)
        assert texts.code == code
        assert texts.keys() == english.keys(), code
        for key in sorted(english.keys()):
            assert texts.placeholders(key) == english.placeholders(key), (code, key)


def test_the_texts_follow_the_language_or_english() -> None:
    assert setup_texts("it-IT")("page_yes") == "Sì"
    assert setup_texts("fr")("page_yes") == "Yes"
    assert setup_texts(None).code == "en"


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("it-IT,it;q=0.9,en;q=0.8", "it"),
        ("fr-FR,fr;q=0.9,en-US;q=0.8", "en"),
        ("fr, de", None),
        ("", None),
        (None, None),
    ],
)
def test_browser_language(header: str | None, expected: str | None) -> None:
    assert browser_language(header) == expected


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture
async def page() -> AsyncIterator[tuple[TestClient, PageConversation]]:
    talk = PageConversation(setup_texts("it"))
    # The page must know its own address before it starts.
    port = free_port()
    client = TestClient(
        TestServer(make_app(talk, KEY, f"http://127.0.0.1:{port}"), host="127.0.0.1", port=port)
    )
    await client.start_server()
    yield client, talk
    await client.close()


def origin_of(client: TestClient) -> str:
    return str(client.make_url("")).rstrip("/")


async def test_only_the_printed_link_opens_the_page(
    page: tuple[TestClient, PageConversation],
) -> None:
    client, talk = page
    response = await client.get("/", headers={"Accept-Language": "it"})
    assert response.status == 403
    assert "link" in await response.text()
    assert (await client.get("/api/state")).status == 403
    assert (await client.get("/?key=wrong")).status == 403
    assert not talk.opened.is_set()

    response = await client.get(f"/?key={KEY}", allow_redirects=False)
    assert response.status == 302
    assert response.cookies[COOKIE]["httponly"]
    page_html = await (await client.get("/", headers={"Accept-Language": "it-IT,it"})).text()
    assert '<html lang="it">' in page_html
    assert talk.opened.is_set()
    assert talk.browser_language == "it"
    assert (await client.get("/api/state")).status == 200


async def test_another_address_is_refused(page: tuple[TestClient, PageConversation]) -> None:
    client, _ = page
    response = await client.get("/", headers={"Host": "evil.example:80"})
    assert response.status == 400


async def test_a_question_and_its_answer(page: tuple[TestClient, PageConversation]) -> None:
    client, talk = page
    await client.get(f"/?key={KEY}")
    asking = asyncio.create_task(talk.ask(Question("yes_no", "Procedo?")))
    await asyncio.sleep(0)
    state = await (await client.get("/api/state")).json()
    assert state["said"][-1] == {"from": "bartimaeus", "text": "Procedo?"}
    question = state["question"]
    assert question["kind"] == "yes_no"

    headers = {"Origin": origin_of(client)}
    # From another site, or without JSON: refused.
    refused = await client.post(
        "/api/answer", json={"id": question["id"], "value": "yes"}, headers={"Origin": "x"}
    )
    assert refused.status == 403
    refused = await client.post(
        "/api/answer", data="id=1&value=yes", headers={**headers, "Content-Type": "text/plain"}
    )
    assert refused.status == 415
    # Not an answer to this question.
    wrong = await client.post("/api/answer", json={"id": 99, "value": "yes"}, headers=headers)
    assert (await wrong.json())["accepted"] is False
    wrong = await client.post(
        "/api/answer", json={"id": question["id"], "value": "maybe"}, headers=headers
    )
    assert (await wrong.json())["accepted"] is False

    right = await client.post(
        "/api/answer", json={"id": question["id"], "value": "yes"}, headers=headers
    )
    assert (await right.json())["accepted"] is True
    assert await asking == "yes"
    assert talk.state()["said"][-1] == {"from": "you", "text": "Sì"}
    assert talk.state()["question"] is None


async def test_a_secret_is_never_shown_back(page: tuple[TestClient, PageConversation]) -> None:
    client, talk = page
    await client.get(f"/?key={KEY}")
    asking = asyncio.create_task(talk.ask(Question("secret", "La chiave?")))
    await asyncio.sleep(0)
    number = talk.state()["question"]["id"]
    response = await client.post(
        "/api/answer",
        json={"id": number, "value": "sk-ant-secret"},
        headers={"Origin": origin_of(client)},
    )
    assert "sk-ant-secret" not in await response.text()
    assert await asking == "sk-ant-secret"
    assert "sk-ant-secret" not in str(talk.state())


async def test_the_sign_in_comes_back_with_its_state(
    page: tuple[TestClient, PageConversation],
) -> None:
    client, talk = page
    asking = asyncio.create_task(
        talk.ask(Question("link", "Entra", url="http://ha/auth", state="s-1", button="Entra"))
    )
    await asyncio.sleep(0)
    # The page cannot answer a sign-in itself.
    await client.get(f"/?key={KEY}")
    assert not talk.answer(talk.state()["question"]["id"], "code")
    # Another state: ignored.
    await client.get("/auth/callback?state=s-2&code=c-1")
    assert not asking.done()
    # Without the cookie too: Home Assistant's page sends the browser back.
    client.session.cookie_jar.clear()
    response = await client.get("/auth/callback?state=s-1&code=c-1")
    assert response.status == 200
    assert await asking == "c-1"


async def test_the_page_says_when_it_is_over(page: tuple[TestClient, PageConversation]) -> None:
    client, talk = page
    await client.get(f"/?key={KEY}")
    talk.finish()
    state = await (await client.get("/api/state")).json()
    assert state["finished"] is True
    assert state["texts"]["page_done"].startswith("L'installazione")


async def test_the_page_scripts_are_served(page: tuple[TestClient, PageConversation]) -> None:
    client, _ = page
    response = await client.get("/static/page.js")
    assert response.status == 200
    assert "textContent" in await response.text()
    assert "script-src 'self'" in response.headers["Content-Security-Policy"]
    assert (await client.get("/static/secrets.json")).status == 404
