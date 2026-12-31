"""Which messages ask for a picture. Only the hosted app can make one, so in local-only mode only /image counts."""
from dataclasses import replace

import pytest

from cortex_engine import api
from tests.test_local_agent import chat, local, owner  # noqa: F401

CODING = [
    "Create an image upload endpoint", "Make the image column nullable", "Generate a logo of the build status in the README", "Draw the login button with CSS", "Add a picture of the schema to docs/a.md",
    "The command has run: python make_image.py --photo of.png\nContinue with its result.",
]  # fmt: skip
PICTURES = [("/image a cat", "a cat"), ("/img a cat", "a cat"), ("Create an image of a cat", "a cat"), ("can you make me a picture of a dragon", "a dragon"), ("draw a house", "a house")]


@pytest.mark.parametrize("message", CODING)
@pytest.mark.parametrize("stream", [True, False])
def test_local_coding_questions_go_to_the_model(local, owner, monkeypatch, message, stream):  # noqa: F811
    monkeypatch.setattr(api.llm, "generate_image", lambda **_: pytest.fail("taken for a request for a picture"))
    answer = {"answer": "Sure.", "hits": [], "web_results": []}
    monkeypatch.setattr(api.chat_service, "ask_stream", lambda **_: iter([("done", answer)]))
    monkeypatch.setattr(api.chat_service, "ask", lambda **_: ("Sure.", [], [], None))
    reply = chat(local, owner, stream, message=message)
    assert (reply[-1][1] if stream else reply.json())["answer"] == "Sure."


def test_the_command_still_explains_itself_locally(local, owner):  # noqa: F811
    response = chat(local, owner, message="/image a cat")
    assert response.status_code == 400 and "local-only mode" in response.json()["detail"]


@pytest.mark.parametrize("message, prompt", PICTURES)
def test_the_hosted_app_still_makes_pictures(local, owner, monkeypatch, message, prompt):  # noqa: F811
    monkeypatch.setattr(api, "LLM_SETTINGS", replace(api.LLM_SETTINGS, local_only=False))
    asked = []
    monkeypatch.setattr(api.llm, "generate_image", lambda prompt: asked.append(prompt) or "data:image/png;base64,AA==")
    payload = chat(local, owner, message=message)[-1][1]
    assert payload["generated_images"] == ["data:image/png;base64,AA=="] and asked == [prompt]
