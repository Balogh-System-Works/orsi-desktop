"""The phone page and what the Desktop gives it. Synthetic models, pictures and text only."""
import asyncio
from contextlib import contextmanager
import base64
import inspect
import json
from pathlib import Path
import re
from threading import Event
from time import monotonic

import httpx
import openai
import openai.lib.streaming.responses  # noqa: F401  Slow to load, so not during the first request.
import openai.resources.responses  # noqa: F401
import pytest
from PySide6.QtCore import QBuffer, QCoreApplication, QIODevice
from PySide6.QtGui import QColor, QImage
from PySide6.QtQml import QJSEngine, QJSValue

import app.session
from app.inference.hybrid import HybridInferenceEngine
from app.inference.model_discovery import ApiModel
from app.inference.openai_backend import OpenAIResponsesInferenceEngine
from app.session.content import picture
from app.session.events import SessionError
from app.ui import generation_placeholder
from app.ui.chat import _split_fenced_code
from app.ui.status import progress_sentence
from tests import test_threads
from tests.test_message_images import image_bytes
from tests.test_openai_phase1 import config, response, sse_response
from tests.test_run_guidance import working
from tests.test_session_host import client
from tests.test_web_access import Browser, port, served  # noqa: F401
from tests.test_workstation import until

PAGE = Path(app.session.__file__).with_name("page")


class Provider:
    """A cloud model that answers with text at once, and with pictures when it is told to."""
    def __init__(self, monkeypatch):
        self.asked, self.gate, self.pictures, self.answer = [], Event(), [image_bytes("#6272ac", 1024, 1024)], "Done"
        sdk = openai.AsyncOpenAI

        async def models(*_):
            return tuple(ApiModel(profile.id, "openai", 1) for profile in config().profiles)
        monkeypatch.setattr("app.inference.model_discovery.fetch_openai_models", models)  # Never the network.
        monkeypatch.setattr(openai, "DefaultAsyncHttpxClient", lambda **values: httpx.AsyncClient(
            transport=httpx.MockTransport(self.handle), event_hooks=values["event_hooks"]))
        monkeypatch.setattr(openai, "AsyncOpenAI", lambda **values: sdk(
            api_key="fake-never-live", max_retries=0, http_client=values["http_client"]))
        monkeypatch.setattr(test_threads, "StreamingLocal", lambda **_: self.engine())

    @staticmethod
    def engine(**values):
        cloud = OpenAIResponsesInferenceEngine(config(), api_key="fake-never-live", **values)
        cloud.set_saved_api_key("fake-never-live", "saved-key-1")  # Every thread uses the same account.
        return HybridInferenceEngine(local=None, cloud=cloud, default_mode="cloud", fallback_to_local=False)

    async def handle(self, request):
        body = json.loads(request.content)
        if request.url.path.endswith("/input_tokens"):
            return httpx.Response(200, json={"object": "response.input_tokens", "input_tokens": 100})
        if body.get("tool_choice") != {"type": "image_generation"}:
            number = len(self.asked)
            return self.reply(body, response(output=[{"id": f"msg_{number}", "type": "message", "role": "assistant",
                "status": "completed", "content": [{"type": "output_text", "text": self.answer, "annotations": []}]}]))
        self.asked.append(body)
        while not self.gate.is_set():
            await asyncio.sleep(0.02)
        if not self.pictures:
            return httpx.Response(400, json={"error": {"code": "invalid_request_error", "message": "synthetic"}})
        return self.reply(body, response(output=[
            {"id": f"ig_{number}", "type": "image_generation_call", "status": "completed", "output_format": "png",
             "result": base64.b64encode(content).decode()} for number, content in enumerate(self.pictures)]))

    @staticmethod
    def reply(body, payload):
        return sse_response(payload) if body.get("stream") else httpx.Response(200, json=payload)


@contextmanager
def studio(tmp_path, port, monkeypatch, *, engine=None):
    provider = Provider(monkeypatch)
    if engine is not None:
        monkeypatch.setattr(provider, "engine", engine)
    with served(tmp_path, port) as (owner, web):
        browser = Browser(port)
        assert browser.sign_in()[0] == 200
        try:
            yield owner, browser, provider
        finally:
            provider.gate.set()
            until(lambda: all(view.runtime.turn is None for view in owner.threads.views), 20)


def snapshot(browser):
    status, result = browser.ask("GET", "/api/snapshot")
    assert status == 200
    return result


def begin(browser, text, **values):
    status, result = browser.ask("POST", "/api/messages", {
        "text": text, "request_id": "phone-request-" + str(abs(hash(text))), "generation": snapshot(browser)["generation"], **values})
    assert status == 200, result
    return result


def thread(browser, identity):
    return next(row for row in snapshot(browser)["threads"] if row["thread_id"] == identity)


def finished(browser, identity):
    until(lambda: thread(browser, identity)["run"] is None, 20)
    return browser.ask("GET", f"/api/threads/{identity}/messages")[1]["messages"]


def test_an_image_from_the_phone_has_the_desktop_shape_and_arrives_in_the_chat(tmp_path, port, monkeypatch):
    with studio(tmp_path, port, monkeypatch) as (owner, browser, provider):
        key = begin(browser, "Draw a blue circle")["thread_id"]
        until(lambda: provider.asked, 20)
        until(lambda: thread(browser, key)["run"]["image_ratio"], 10)
        assert thread(browser, key)["run"]["image_ratio"] == 1.0
        provider.gate.set()
        messages = finished(browser, key)
        assert [item["role"] for item in messages] == ["user", "assistant"]
        image, = messages[1]["images"]
        assert set(image) == {"id", "name"}
        status, content = browser.ask("GET", f"/api/threads/{key}/pictures/{image['id']}")
        assert status == 200 and browser.response.headers["Content-Type"] == "image/jpeg"
        assert browser.response.headers["Cache-Control"] == "no-store" and content[:3] == b"\xff\xd8\xff"
        status, content = browser.ask("GET", f"/api/threads/{key}/pictures/{image['id']}?full=1")
        assert content == provider.pictures[0] and browser.response.headers["Content-Type"] == "image/png"
        # Only a signed-in browser, only pictures of this thread, and never a guess.
        second = begin(browser, "Plan my garden")["thread_id"]
        finished(browser, second)
        for path in (f"{second}/pictures/{image['id']}", f"{key}/pictures/att-{'0' * 32}", f"other/pictures/{image['id']}", f"{key}/pictures/..%2F..%2Fchat"):
            assert browser.ask("GET", "/api/threads/" + path)[0] == 404
        assert Browser(port).ask("GET", f"/api/threads/{key}/pictures/{image['id']}")[0] == 401


def test_a_failed_image_keeps_the_question_and_says_so(tmp_path, port, monkeypatch):
    with studio(tmp_path, port, monkeypatch) as (owner, browser, provider):
        provider.pictures = []
        provider.gate.set()
        key = begin(browser, "Draw a blue circle")["thread_id"]
        messages = finished(browser, key)
        assert messages[0]["content"] == "Draw a blue circle" and messages[1]["images"] == []
        assert messages[1]["notice"] == "Incomplete response." and thread(browser, key)["state"] == "Failed"


def test_an_answer_carries_the_desktop_colors(tmp_path, port, monkeypatch):
    with studio(tmp_path, port, monkeypatch) as (owner, browser, provider):
        provider.answer = "Try this:\n\n```python\nx = '🌻'  # sun\n```\nand\n```nothing-known\ny\n```"
        key = begin(browser, "Plan my garden")["thread_id"]
        answer = finished(browser, key)[1]
        assert answer["content"] == provider.answer and answer["notice"] is None
        colors, plain = answer["colors"]
        assert sum(run[0] for run in colors) == len("x = '🌻'  # sun".encode("utf-16-le")) // 2
        assert colors[-1][:2] == [5, "b4becd"] and plain == []


def test_the_page_shows_the_choices_that_apply(tmp_path, port, monkeypatch):
    with studio(tmp_path, port, monkeypatch) as (owner, browser, provider):
        first = snapshot(browser)
        assert first["settings"] == {
            "review_required": True, "greeting": "Lets Roll.", "image_generation": True, "memory": None,
            "live_models": ["gpt-live-1.2", "gpt-live-1.1", "gpt-live-1"], "live_model": "gpt-live-1.2",
            "models": [{"id": "gpt-6-luna", "name": "GPT-6 Luna", "reasoning": "none",
                        "efforts": ["none", "low", "medium", "high", "xhigh", "max"]},
                       {"id": "gpt-6.1-sol", "name": "GPT-6.1 Sol", "reasoning": "medium",
                        "efforts": ["low", "medium", "high", "xhigh", "max"]}],
            "new_thread": {"mode": "cloud", "model": "GPT-6 Luna", "model_id": "gpt-6-luna", "reasoning": "none",
                           "directory": None}}
        owner.window._set_tool_approval_required(False)
        until(lambda: snapshot(browser)["settings"]["review_required"] is False)
        events = owner.threads.session.events.read(first["cursor"])
        assert [event.data["review_required"] for event in events if event.kind == "settings"][-1] is False


def test_the_model_and_effort_can_be_chosen_from_the_phone(tmp_path, port, monkeypatch):
    saved = tmp_path / "choices" / "cloud_model_selection_v1.json"
    engine = Provider.engine
    with studio(tmp_path, port, monkeypatch, engine=lambda: engine(selection_path=saved)) as (owner, browser, provider):
        generation = snapshot(browser)["generation"]

        def choose(model, reasoning, **values):
            return browser.ask("POST", "/api/model", {"generation": generation, "model": model, "reasoning": reasoning, **values})

        def shown(row):
            return row["model"], row["model_id"], row["reasoning"]

        # For new threads. What is open at the computer keeps its own.
        window = owner.window.inference.cloud_model_catalog
        assert choose("gpt-6.1-sol", "high") == (200, {"model_id": "gpt-6.1-sol", "reasoning": "high"})
        settings = snapshot(browser)["settings"]
        assert shown(settings["new_thread"]) == ("GPT-6.1 Sol", "gpt-6.1-sol", "high")
        assert [item["reasoning"] for item in settings["models"]] == ["none", "high"]
        assert window.current_id == "gpt-6-luna"
        key = begin(browser, "Draw a blue circle")["thread_id"]
        until(lambda: provider.asked, 20)
        assert shown(thread(browser, key)) == ("GPT-6.1 Sol", "gpt-6.1-sol", "high")
        status, answer = choose("gpt-6-luna", "low", thread_id=key)  # Not while it works.
        assert (status, answer["error"]) == (409, "busy") and shown(thread(browser, key))[2] == "high"
        provider.gate.set()
        finished(browser, key)

        # A thread that is loaded changes at once, in the window as well, and new threads follow it.
        view = owner.window
        assert choose("gpt-6-luna", "low", thread_id=view.service.store.session_id)[0] == 404  # It is empty, so it isn't listed.
        view.input.setPlainText("Plan my garden")
        view.submit()
        here = view.service.store.session_id
        until(lambda: view.runtime.turn is None and thread(browser, here)["run"] is None, 20)
        assert choose("gpt-6-luna", "low", thread_id=here)[0] == 200
        assert (window.current_id, view.reasoning_selector.current_effort) == ("gpt-6-luna", "low")
        assert shown(thread(browser, here)) == shown(snapshot(browser)["settings"]["new_thread"])

        # A choice made at the computer reaches the page too.
        view._select_composer_model(view.composer_model_selector.findData("cloud:gpt-6.1-sol"))
        until(lambda: snapshot(browser)["settings"]["new_thread"]["model_id"] == "gpt-6.1-sol")

        for values in (("gpt-unknown", "low"), ("gpt-6.1-sol", "none"), ("gpt-6.1-sol", None), (["gpt-6-luna"], "low")):
            assert choose(*values)[0] == 400
        assert choose("gpt-6-luna", "low", thread_id="unknown")[0] == 404
        old = {"generation": "earlier", "model": "gpt-6-luna", "reasoning": "low"}
        assert browser.ask("POST", "/api/model", old)[0] == 409
        assert Browser(port).ask("POST", "/api/model", {"generation": generation, "model": "gpt-6-luna", "reasoning": "low"})[0] == 401
        assert window.current_id == "gpt-6.1-sol"
        # The page can't move a conversation to another connection.
        monkeypatch.setattr(owner.window.inference, "_mode", "local")
        status, answer = choose("gpt-6-luna", "low")
        assert status != 200 and "on the computer" in answer["message"]


def test_steps_and_reviews_use_the_words_of_the_window(tmp_path, port):
    with working(tmp_path) as (owner, view, model, gate):
        view._set_tool_approval_required(True)
        session = owner.threads.session
        start = client(session.snapshot)
        run = start["threads"][0]["run"]
        assert run["activity"] == str(progress_sentence(view.runtime.progress.phase)) and run["image_ratio"] is None
        assert abs(start["now"] - run["started_at"]) < 60
        gate.set()
        until(lambda: view.runtime.pending_approval)
        review = client(session.snapshot)["threads"][0]["approval"]
        assert (review["title"], review["heading"], review["preview"]) == ("Write file?", "File content", "Draft 1\n")
        gate.clear()
        view._approval_panel.finish(True)
        until(lambda: view.runtime.steps)
        joined = client(session.snapshot)["threads"][0]
        step = {"text": "Updated files", "operation": "edit", "success": True}
        assert joined["steps"] == [step]
        published = [event.data for event in session.events.read(start["cursor"]) if event.kind == "step"]
        assert published == [{"thread_id": joined["thread_id"], "run_id": run["run_id"], **step}]
        view.cancel_current_task()
        until(lambda: client(session.snapshot)["threads"][0]["run"]["activity"] == "Stopping…")
        gate.set()
        until(lambda: view.runtime.turn is None)
        assert client(session.snapshot)["threads"][0]["steps"] == []


def test_the_font_and_artwork_open_without_a_profile_and_may_be_kept(tmp_path, port, monkeypatch):
    with studio(tmp_path, port, monkeypatch) as (owner, browser, provider):
        stranger = Browser(port)
        for path, kind in (("/saira.ttf", "font/ttf"), ("/background", "image/jpeg")):
            status, content = stranger.ask("GET", path)
            assert status == 200 and stranger.response.headers["Content-Type"] == kind and len(content) < 600_000
            assert stranger.response.headers.get_all("Cache-Control") == ["private, max-age=604800"]
        for path in ("/", "/app.js", "/text.js", "/artwork.js", "/app.css", "/app.webmanifest"):
            assert stranger.ask("GET", path)[0] == 200
            assert stranger.response.headers["Cache-Control"] == "no-store"
        policy = stranger.response.headers["Content-Security-Policy"]
        assert "img-src 'self' blob:;" in policy and "unsafe" not in policy and "default-src 'none'" in policy


def test_the_page_can_be_opened_from_a_home_screen_like_an_app(tmp_path, port, monkeypatch):
    page = (PAGE / "index.html").read_text("utf-8")
    assert re.search(r'name="apple-mobile-web-app-capable" content="yes"', page) and '<link rel="manifest" href="/app.webmanifest">' in page
    with studio(tmp_path, port, monkeypatch):
        stranger = Browser(port)
        status, manifest = stranger.ask("GET", "/app.webmanifest")
        assert status == 200 and stranger.response.headers["Content-Type"].startswith("application/manifest+json")
        assert "manifest-src 'self'" in stranger.response.headers["Content-Security-Policy"]
        manifest = json.loads(manifest) if isinstance(manifest, bytes) else manifest
        assert (manifest["display"], manifest["start_url"], manifest["scope"]) == ("standalone", "/", "/")
        icons = {item["src"]: item["sizes"] for item in manifest["icons"]}
        icons[re.search(r'rel="apple-touch-icon" href="([^"]+)"', page)[1]] = "180x180"
        for path, size in icons.items():
            status, content = stranger.ask("GET", path)
            image = QImage.fromData(content)
            assert status == 200 and stranger.response.headers["Content-Type"] == "image/png" and len(content) < 100_000
            assert f"{image.width()}x{image.height()}" == size and not image.hasAlphaChannel()
            side = image.width()
            assert image.pixelColor(0, 0).lightness() < 80 and image.pixelColor(side // 2, side // 2).lightness() < 80  # Only the ring is white.
            assert any(image.pixelColor(x, side // 2).lightness() > 240 for x in range(side // 5, side // 2))
        assert stranger.ask("GET", "/icon-64.png")[0] == 404


# Pictures.

def test_previews_are_bounded_and_the_type_comes_from_the_content():
    content, kind = picture(image_bytes("red", 3000, 1500))
    assert kind == "image/jpeg" and (QImage.fromData(content).width(), QImage.fromData(content).height()) == (1120, 560)
    clear = QImage(40, 40, QImage.Format.Format_ARGB32)
    clear.fill(QColor(0, 0, 0, 0))
    data = QBuffer()
    data.open(QIODevice.OpenModeFlag.WriteOnly)
    clear.save(data, "PNG")
    assert picture(bytes(data.data()))[1] == "image/png"
    jpeg = image_bytes("red", 50, 50, "JPEG")
    assert picture(jpeg, full=True) == (jpeg, "image/jpeg")
    svg = b'<svg xmlns="http://www.w3.org/2000/svg" width="9" height="9"><script>alert(1)</script></svg>'
    for full in (False, True):
        try:
            assert picture(svg, full=full)[1] in ("image/png", "image/jpeg")  # Drawn here, never passed on.
        except SessionError as error:
            assert error.code == "unavailable"
        with pytest.raises(SessionError):
            picture(b"not a picture", full=full)


def test_a_picture_with_too_many_pixels_is_refused(monkeypatch):
    monkeypatch.setattr("app.conversation.attachment_processing.MAX_IMAGE_PIXELS", 99)
    with pytest.raises(SessionError):
        picture(image_bytes("red", 10, 10), full=True)


# The page. Its text rules run in Qt's own script engine.

@pytest.fixture(scope="module")
def parse():
    QCoreApplication.instance() or QCoreApplication([])
    engine = QJSEngine()
    engine.evaluate("""String.prototype.trimStart = function () { return (this + "x").trim().slice(0, -1) }
        String.prototype.trimEnd = function () { return ("x" + this).trim().slice(1) }""")  # Every browser has these.
    loaded = engine.evaluate((PAGE / "text.js").read_text("utf-8") + "\n;text => JSON.stringify(Markdown.parse(text))")
    assert not loaded.isError(), loaded.toString()

    def run(text):
        result = loaded.call([QJSValue(text)])
        assert not result.isError(), result.toString()
        return json.loads(result.toString())
    run.engine = engine
    return run


@pytest.mark.parametrize("text", [
    "", "Just text", "a\n```py\nx\n```\nb", "```\nopen", "~~~~ js \n```\n~~~\n~~~~\nend", "```a\n1\n```\n\n```b\n2\n```",
    "  ```py\n  x\n  ```", "``` \r\nx\r\n```\r\nend", "text ```not a fence```", "```py\n\n\nx\n\n\n```\n\n\nz"])
def test_code_blocks_are_split_like_in_the_window(parse, text):
    ours = [("text" if "blocks" in part else "incomplete_code" if part["open"] else "code",
             part.get("language", ""), part.get("code")) for part in parse(text)]
    theirs = [(kind, language, None if kind == "text" else code) for kind, language, code in _split_fenced_code(text)]
    assert ours == theirs or text == "" and ours == []


def leaves(value, key):
    if isinstance(value, dict):
        yield from ([value[key]] if key in value else [])
        value = list(value.values())
    if isinstance(value, list):
        for item in value:
            yield from leaves(item, key)


@pytest.mark.parametrize("address", [
    "javascript:alert(1)", "JaVaScRiPt:alert(1)", "data:text/html,x", "file:///C:/x", "//example.com", "/api/sign-out",
    "https://name:word@example.com", "vbscript:x", "orsi://x", "https://a.example\\@b.example"])
def test_only_plain_websites_become_links(parse, address):
    for text in (f"[open]({address})", f"[open](<{address}>)", f"<{address}>", address, f"![open]({address})"):
        assert not list(leaves(parse(text), "link")), text


def test_html_stays_text_and_pictures_are_not_fetched(parse):
    text = "<img src=x onerror=alert(1)> <script>x</script> ![cat](https://example.com/cat.png)"
    assert "".join(leaves(parse(text), "text")) == "<img src=x onerror=alert(1)> <script>x</script> [Image]"
    assert not list(leaves(parse(text), "link"))


@pytest.mark.parametrize("text,wanted", [
    ("**bold** and *soft*", [{"strong": [{"text": "bold"}]}, {"text": " and "}, {"em": [{"text": "soft"}]}]),
    ("**a *b***", [{"strong": [{"text": "a "}, {"em": [{"text": "b"}]}]}]),
    ("snake_case_name 2 * 3 * 4", [{"text": "snake_case_name 2 * 3 * 4"}]),
    ("árvíztűrő_tükörfúrógép_x", [{"text": "árvíztűrő_tükörfúrógép_x"}]),
    ("`a*b*` ~~old~~", [{"code": "a*b*"}, {"text": " "}, {"strike": [{"text": "old"}]}]),
    ("one  \ntwo\nthree", [{"text": "one"}, {"line": True}, {"text": "two three"}]),
    ("see https://example.com/a_(b)).", [{"text": "see "}, {"link": "https://example.com/a_(b)",
        "nodes": [{"text": "https://example.com/a_(b)"}]}, {"text": ")."}]),
    ("\\*plain\\*", [{"text": "*plain*"}])])
def test_words_are_formatted(parse, text, wanted):
    assert parse(text) == [{"blocks": [{"nodes": wanted}]}]


def test_lists_tables_quotes_and_headings_keep_their_structure(parse):
    items, = parse("- a\n  - b\n- [x] c\n- [ ] d")[0]["blocks"]
    assert [item["task"] for item in items["list"]] == [None, True, False]
    assert items["list"][0]["blocks"][1]["list"][0]["blocks"] == [{"nodes": [{"text": "b"}]}]
    assert parse("3. a\n4. b")[0]["blocks"][0]["start"] == 3
    table, = parse("| a | b |\n|:-:|--:|\n| 1 | `x|y` |\n| 2 |")[0]["blocks"]
    assert table["align"] == ["center", "right"] and len(table["table"]) == 2 and table["table"][1][1] == []
    assert table["table"][0][1] == [{"code": "x|y"}]
    heading, rule, quote = parse("## Title\n***\n> q")[0]["blocks"]
    assert heading["heading"] == 2 and rule == {"rule": True} and quote["quote"] == [{"nodes": [{"text": "q"}]}]


@pytest.mark.parametrize("text", ["*a" * 9000, "[" * 19000, "`a``" * 5000, "> " * 9000 + "x", "- " * 9000,
                                  "|" * 9000 + "\n" + "|-" * 9000, "**a " * 5000, "https://a.example/" * 1000],
                         ids=lambda text: text[:4])
def test_strange_text_never_stalls_the_page(parse, text):
    started = monotonic()
    parse(text)
    assert monotonic() - started < 5  # Milliseconds in a browser. This engine is far slower.


def test_the_page_never_reads_text_as_html_and_every_part_exists():
    scripts = {name: (PAGE / name).read_text("utf-8") for name in ("app.js", "text.js", "artwork.js", "voice.js", "sound.js")}
    for name, script in scripts.items():
        assert not re.search(r"innerHTML|outerHTML|insertAdjacent|document\.write|\beval\b|new Function|localStorage|"
                             r"sessionStorage|setAttribute\(\"(on|style)", script), name
    page = (PAGE / "index.html").read_text("utf-8")
    assert not re.search(r"\sstyle=|\son\w+=|https?://", page)
    made = {"elapsed", "activity"}  # Drawn while O.R.S.I. works.
    assert set(re.findall(r'\$\("([\w-]+)"\)', scripts["app.js"])) - made <= set(re.findall(r'\sid="([\w-]+)"', page))


def test_the_scripts_of_the_page_do_not_replace_each_others_functions():
    scripts = re.findall(r'<script src="/([\w.]+)"', (PAGE / "index.html").read_text("utf-8"))  # They share one scope.
    names = [name for script in scripts for name in re.findall(r"^(?:async )?function (\w+)", (PAGE / script).read_text("utf-8"), re.M)]
    assert {"drawer", "follow"} <= set(names) and not {name for name in names if names.count(name) > 1}


def test_the_image_animation_uses_the_colors_and_pace_of_the_window():
    script, window = (PAGE / "artwork.js").read_text("utf-8"), inspect.getsource(generation_placeholder)
    for color in re.search(r"COLORS = \[(.*?)\]", script)[1].replace('"', "").split(", "):
        assert color in window
    assert "cycle_ms = 10_000" in window and "CYCLE = 10000" in script and "#101720" in script and "#101720" in window
