"""The logo in the browser tab, and links that stay whole from the model's answer to the page."""
import json
import re
import struct
import time
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from gpt_project import api
from gpt_project.core.chat_service import ChatService
from tests.test_page_history import local_only, open_page, page, server  # noqa: F401
from tests.test_page_history import pytestmark as needs_node

NEWS = "https://news.google.com/rss/articles/CBMiX2h0.dHBz?hl=en&copy=2&oc=5"


def tidy(text):
    return ChatService.__new__(ChatService)._normalize_response_punctuation(text)


# -- the icon -------------------------------------------------------------------------------------------


@pytest.mark.parametrize("local", [True, False])
def test_every_page_has_the_icon(monkeypatch, local):
    monkeypatch.setattr(api, "LLM_SETTINGS", replace(api.LLM_SETTINGS, local_only=local))
    client = TestClient(api.app, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 50000))
    for path in ("/", "/privacy", "/terms"):
        links = re.findall(r'<link rel="(?:icon|apple-touch-icon)"[^>]*href="([^"]+)"', client.get(path).text)
        assert links == ["/favicon.ico", "/icon.png", "/apple-touch-icon.png"]
    for path, kind, start in (("/favicon.ico", ("image/x-icon", "image/vnd.microsoft.icon"), b"\0\0\1\0"), ("/icon.png", ("image/png",), b"\x89PNG"), ("/apple-touch-icon.png", ("image/png",), b"\x89PNG")):
        answer = client.get(path)
        assert answer.status_code == 200 and answer.headers["content-type"] in kind and answer.content.startswith(start)
        assert len(answer.content) < 100_000


def test_the_icon_file_is_complete():
    data = (api.WEB_DIR / "favicon.ico").read_bytes()
    count = struct.unpack("<HHH", data[:6])[2]
    sizes = []
    for i in range(count):
        width, *_, length, at = struct.unpack("<BBBBHHII", data[6 + 16 * i : 22 + 16 * i])
        assert data[at : at + 4] == b"\x89PNG" and struct.unpack(">I", data[at + 16 : at + 20])[0] == width and at + length <= len(data)
        sizes.append(width)
    assert sizes == [16, 32, 48]


# -- the answer on the server ---------------------------------------------------------------------------


@pytest.mark.parametrize("text", [
    f"Rates fell [Forbes]({NEWS}).",
    f"- **[Forbes]({NEWS})** and [Reuters.com](https://www.reuters.com/a.b?i=i)",
    "See https://en.wikipedia.org/wiki/Python_(language), or (https://a.com/x.html).",
    'It is [here](https://a.com/x.y "The title.of it").',
    "Look at https://a.com/q?f=notes.txt.",
    "# Links\n```\nhttps://a.com/b.c\n```\nDone",
])
def test_links_are_left_alone(text):
    assert tidy(text) == text


def test_the_text_around_links_is_still_tidied():
    assert tidy(f"it fell,see [Forbes]({NEWS.replace('&', '&amp;')}) &amp; more.i think so") == f"It fell, see [Forbes]({NEWS}) & more. I think so."


def test_many_links_and_odd_input():
    text = " ".join(f"[s{i}](https://a{i}.com/x.y?z={i})" for i in range(12)) + "."
    assert tidy(text) == text
    started = time.monotonic()
    for odd in ("[" * 20_000, "https://" + "(" * 20_000, "[a](" + "https://a" * 5000, "https://a.com/" + "." * 20_000):
        tidy(odd)
    assert time.monotonic() - started < 5


# -- the page -------------------------------------------------------------------------------------------


def shown(page, text):  # noqa: F811
    return page.run(f"formatMessageText({json.dumps(text)})")


def anchor(url, label):
    url = url.replace("&", "&amp;")
    return f'<a href="{url}" target="_blank" rel="noopener noreferrer" title="{url}">{label}</a>'


@needs_node
def test_links_on_the_page(page):  # noqa: F811
    assert shown(page, tidy(f"it fell [Forbes]({NEWS})")) == f"<p>It fell {anchor(NEWS, 'Forbes')}</p>"
    assert shown(page, f"**[Forbes]({NEWS})**") == f"<p><strong>{anchor(NEWS, 'Forbes')}</strong></p>"
    wiki = "https://en.wikipedia.org/wiki/C_(language)"
    assert shown(page, f"[C]({wiki}), ({wiki}).") == f"<p>{anchor(wiki, 'C')}, ({anchor(wiki, 'en.wikipedia.org')}).</p>"
    assert shown(page, "- https://www.a.com/x_y.") == f"<ul><li>{anchor('https://www.a.com/x_y', 'a.com')}.</li></ul>"


@needs_node
def test_only_web_addresses_become_links_and_nothing_gets_out_of_one(page):  # noqa: F811
    for text in ("[x](javascript:alert(1))", "[x](data:text/html,a)", "[x](//a.com)", "\ue0000\ue001"):
        assert "<a" not in shown(page, text) and "undefined" not in shown(page, text)
    bad = shown(page, '[<img src=x>](https://a.com/"onclick="x) [a](https://a.com/\'x) https://a.com/<img>')
    assert "<img" not in bad and not re.search(r'<a [^>]*"\s*onclick', bad) and "https://a.com/&#39;x" in bad
