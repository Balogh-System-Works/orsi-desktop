"""The page's playback on uneven networks, and its orb next to the window's. Synthetic sound only."""
import json
from pathlib import Path
import re

import pytest
from PySide6.QtCore import QCoreApplication
from PySide6.QtQml import QJSEngine

import app.session
from app.ui import voice_orb

PAGE = Path(app.session.__file__).with_name("page")
# A small stand-in for the browser's sound thread. Sound comes in pieces of 0.1 seconds, as OpenAI sends it,
# and every spoken piece has a loudness of its own, so what is heard tells which piece it is.
DRIVER = """
var made = {}, currentTime = 0, sampleRate = 4800;
function registerProcessor(name, kind) { made[name] = kind; }
SOUND
function play(arrivals, seconds, clear) {
  currentTime = 0;
  const player = new made.playback({ processorOptions: { rate: 2400 } }), output = new Float32Array(48), heard = [];
  let next = 0, last = -2, silent = 0, longest = 0, dropouts = 0;
  for (let now = 0; now < seconds; now += 48 / sampleRate) {
    currentTime = now;
    if (clear && now >= clear) { player.port.onmessage({ data: null }); clear = 0; }
    for (; next < arrivals.length && arrivals[next][1] <= now; next++) {
      const pcm = new Int16Array(240);
      if (arrivals[next][2]) for (let at = 0; at < 240; at++) pcm[at] = 4000 + arrivals[next][0] * 40;
      player.port.onmessage({ data: pcm });
    }
    player.process([], [[output]]);
    const value = output[20] * 32768, piece = Math.round((value - 4000) / 40);
    if (value > 3900 && Math.abs(output[20] - output[40]) < 1e-6 && Math.abs(value - 4000 - piece * 40) < 3) {
      if (piece !== last) { heard.push([piece, now - piece * .1]); if (piece === last + 1 && silent > .015) { dropouts++; longest = Math.max(longest, silent); } }
      last = piece; silent = 0;
    } else silent += 48 / sampleRate;
  }
  return JSON.stringify({ heard, dropouts, longest, goal: player.goal, waiting: player.stored });
}"""


@pytest.fixture(scope="module")
def play():
    QCoreApplication.instance() or QCoreApplication([])
    engine = QJSEngine()
    # Qt's engine loses "this" in the functions of a derived constructor, so the classes stand alone here.
    source = (PAGE / "sound.js").read_text("utf-8")
    assert source.count("super();") == source.count(" extends AudioWorkletProcessor") == 2
    source = source.replace(" extends AudioWorkletProcessor", "").replace("super();", "this.port = { postMessage() {} };")
    loaded = engine.evaluate(DRIVER.replace("SOUND", source))
    assert not loaded.isError(), loaded.toString()

    def run(delays, *, pieces=300, talks=lambda index: index % 40 < 34, seconds=None, clear=0):
        arrivals, free = [], 0
        for index in range(pieces):
            delay = delays(index)
            if delay is not None:
                free = max(free, index * .1 + delay)  # In order, so a late one holds up those behind it.
                arrivals.append([index, free, talks(index)])
        result = engine.evaluate(f"play({json.dumps(arrivals)}, {seconds or pieces * .1 + 2}, {clear})")
        assert not result.isError(), result.toString()
        return json.loads(result.toString())
    return run


def test_everything_is_heard_once_and_soon_on_a_steady_network(play):
    result = play(lambda _: .03)
    assert [piece for piece, _ in result["heard"]] == [index for index in range(300) if index % 40 < 34]
    assert result["dropouts"] == 0 and max(late for _, late in result["heard"]) < .4


def test_ordinary_unevenness_is_not_heard(play):
    # Every second one piece is 0.18 seconds late. A buffer of 0.12 seconds dropped out here.
    result = play(lambda index: .21 if index % 10 == 5 else .03)
    assert result["dropouts"] == 0


def test_the_buffer_grows_with_the_network_after_the_first_dropout(play):
    result = play(lambda index: .48 if index % 40 == 20 else .03)
    assert result["dropouts"] <= 1 and .5 < result["goal"] <= .8
    assert len(result["heard"]) == len({piece for piece, _ in result["heard"]}) == 258


def test_a_long_stall_does_not_delay_the_rest_of_the_conversation(play):
    result = play(lambda index: 3 if index == 60 else .03)
    late = dict(result["heard"])
    assert late[61] > 2.5 and max(late[index] for index in range(200, 234)) < 1
    # Only silence is left out to catch up.
    assert [piece for piece, _ in result["heard"]] == [index for index in range(300) if index % 40 < 34]


def test_the_end_of_an_answer_is_heard_and_not_taken_for_a_slow_network(play):
    # Nothing is sent between answers, and the last answer is shorter than the buffer.
    talks = lambda index: index % 60 < 30 and index < 240 or index == 299  # noqa: E731
    result = play(lambda index: .03 if talks(index) else None, talks=talks)
    assert result["heard"][-1][0] == 299 and result["waiting"] == 0
    assert result["goal"] == pytest.approx(.3) and result["dropouts"] == 0


def test_an_interruption_drops_what_was_not_played(play):
    # At 3 seconds, the pieces from about 27 to 29 wait in the buffer.
    result = play(lambda _: .03, pieces=50, talks=lambda _: True, clear=3.0)
    pieces = [piece for piece, _ in result["heard"]]
    assert {20, 25, 35, 49} <= set(pieces) and not {28, 29} & set(pieces)
    assert dict(result["heard"])[49] < .4


def test_the_orb_has_the_lines_and_colors_of_the_window():
    QCoreApplication.instance() or QCoreApplication([])
    source = (PAGE / "voice.js").read_text("utf-8")
    values = re.search(r"  const WIDTH = 1440.*?\n  }\n", source, re.S)[0]
    engine = QJSEngine()
    loaded = engine.evaluate(f"(function () {{ {values} return {{ height, PALETTE, LENS, LINES }}; }})()")
    assert not loaded.isError(), loaded.toString()
    assert loaded.property("PALETTE").toVariant() == [list(color) for color in voice_orb._PALETTE]
    assert loaded.property("LENS").toNumber() == pytest.approx(voice_orb._LENS_RADIUS)
    assert loaded.property("LINES").toInt() == voice_orb._LINE_COUNT
    for layer in range(3):
        for line in range(voice_orb._LINE_COUNT):
            for x, seconds in ((610, 0), (720, 4.5), (833, 61)):
                ours = loaded.property("height").call([x, line, layer, seconds]).toNumber()
                assert ours == pytest.approx(voice_orb._wave_y(x, line, layer, seconds))
