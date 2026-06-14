from __future__ import annotations

import asyncio
import types
from pathlib import Path

import pytest

from binge_docs.errors import PlaybackError
from binge_docs.model_store import ModelPaths
from binge_docs.speech import (
    PlaybackController,
    _merge_segments_for_streaming,
    _split_paragraph,
    _split_text_into_segments,
    _StreamingAudioPlayer,
    language_for_voice,
    stream_speech,
    validate_speed,
    validate_voice,
)


class FakeFrame:
    def __init__(self, values: list[int]) -> None:
        self.values = list(values)

    def __len__(self) -> int:
        return len(self.values)

    def __getitem__(self, item):
        if isinstance(item, slice):
            return FakeFrame(self.values[item])
        return self.values[item]

    def __mul__(self, multiplier: int) -> FakeFrame:
        return FakeFrame([value * multiplier for value in self.values])


class FakeSamples:
    def __init__(self, values: list[int]) -> None:
        self.values = values

    def reshape(self, *_args: object) -> FakeFrame:
        return FakeFrame(self.values)


class FakeOutputStream:
    def __init__(self, **kwargs: object) -> None:
        self.kwargs = kwargs
        self.started = False
        self.stopped = False
        self.closed = False
        self.writes: list[FakeFrame] = []

    def start(self) -> None:
        self.started = True

    def write(self, frame: FakeFrame) -> None:
        self.writes.append(frame)

    def stop(self) -> None:
        self.stopped = True

    def close(self) -> None:
        self.closed = True


class FakeKokoro:
    def __init__(self, model_path: str, voices_path: str) -> None:
        self.model_path = model_path
        self.voices_path = voices_path
        self.calls: list[tuple[str, str, float, str]] = []

    def create_stream(self, segment: str, *, voice: str, speed: float, lang: str):
        self.calls.append((segment, voice, speed, lang))

        async def generator():
            yield FakeSamples([1, 2, 3, 4]), 22_050

        return generator()


def test_validate_voice_and_speed_helpers() -> None:
    assert validate_voice("AF_HEART") == "af_heart"
    assert validate_speed(1.2) == 1.2
    assert language_for_voice("bf_emma") == "en-gb"
    assert language_for_voice("af_heart") == "en-us"

    with pytest.raises(PlaybackError):
        validate_voice("not-real")
    with pytest.raises(PlaybackError):
        validate_speed(0.1)


def test_playback_controller_state_transitions() -> None:
    controller = PlaybackController(1.0)

    assert controller.speed == 1.0
    assert controller.toggle_pause() is True
    assert controller.is_paused is True
    assert controller.toggle_pause() is False
    assert controller.increase_speed() == 1.1
    assert controller.decrease_speed() == 1.0
    controller.toggle_pause()
    waiter = __import__("threading").Thread(target=controller.wait_if_paused)
    waiter.start()
    controller.toggle_pause()
    waiter.join(timeout=1)
    controller.request_stop()

    with pytest.raises(KeyboardInterrupt):
        controller.ensure_not_stopped()


def test_text_segmentation_helpers() -> None:
    paragraph = "Sentence one. Sentence two. Sentence three. Sentence four." * 10
    split_paragraph = _split_paragraph(paragraph)
    assert len(split_paragraph) > 1
    assert _split_paragraph("x" * 400) == ["x" * 400]
    huge_sentence = ("x" * 330) + ". " + ("y" * 330) + "."
    assert len(_split_paragraph(huge_sentence)) == 2
    assert _merge_segments_for_streaming(["one", "two"]) == ["one\n\ntwo"]
    assert len(_merge_segments_for_streaming(["x" * 600, "y" * 600])) == 2
    assert _merge_segments_for_streaming([]) == []
    assert _split_text_into_segments("Hello\n\nWorld")
    assert _split_text_into_segments("   ") == []


def test_streaming_audio_player_primes_stream_and_closes() -> None:
    controller = PlaybackController(1.0)
    created_streams: list[FakeOutputStream] = []

    def output_stream_factory(**kwargs: object) -> FakeOutputStream:
        stream = FakeOutputStream(**kwargs)
        created_streams.append(stream)
        return stream

    player = _StreamingAudioPlayer(output_stream_factory, controller)
    player.play_chunk(FakeSamples([1, 2, 3, 4]), 16_000)
    player.play_chunk(FakeSamples([5, 6]), 16_000)
    player.close()
    player.close()

    empty_stream_player = _StreamingAudioPlayer(output_stream_factory, controller)
    empty_stream_player.output_stream = FakeOutputStream()
    empty_stream_player._prime_output_stream(FakeFrame([]))

    stream = created_streams[0]
    assert stream.started
    assert stream.stopped
    assert stream.closed
    assert len(stream.writes) >= 2


def test_stream_speech_supports_injected_and_default_factories(monkeypatch) -> None:
    model_paths = ModelPaths(model=Path("/tmp/model.onnx"), voices=Path("/tmp/voices.bin"))
    created_streams: list[FakeOutputStream] = []
    created_kokoros: list[FakeKokoro] = []

    def kokoro_factory(model_path: str, voices_path: str) -> FakeKokoro:
        kokoro = FakeKokoro(model_path, voices_path)
        created_kokoros.append(kokoro)
        return kokoro

    def output_stream_factory(**kwargs: object) -> FakeOutputStream:
        stream = FakeOutputStream(**kwargs)
        created_streams.append(stream)
        return stream

    asyncio.run(
        stream_speech(
            "Hello world",
            model_paths,
            kokoro_factory=kokoro_factory,
            output_stream_factory=output_stream_factory,
        )
    )

    fake_kokoro_module = types.SimpleNamespace(Kokoro=kokoro_factory)
    fake_sounddevice_module = types.SimpleNamespace(OutputStream=output_stream_factory)
    monkeypatch.setitem(__import__("sys").modules, "kokoro_onnx", fake_kokoro_module)
    monkeypatch.setitem(__import__("sys").modules, "sounddevice", fake_sounddevice_module)
    asyncio.run(stream_speech("Hello again", model_paths))

    assert created_kokoros
    assert created_streams


def test_stream_speech_wraps_failures_and_preserves_keyboard_interrupt() -> None:
    model_paths = ModelPaths(model=Path("/tmp/model.onnx"), voices=Path("/tmp/voices.bin"))

    with pytest.raises(PlaybackError):
        asyncio.run(
            stream_speech(
                "Hello",
                model_paths,
                kokoro_factory=lambda *_args: (_ for _ in ()).throw(RuntimeError("boom")),
                output_stream_factory=lambda **_kwargs: FakeOutputStream(),
            )
        )

    controller = PlaybackController(1.0)
    controller.request_stop()
    with pytest.raises(KeyboardInterrupt):
        asyncio.run(
            stream_speech(
                "Hello",
                model_paths,
                kokoro_factory=lambda *_args: FakeKokoro("model", "voices"),
                output_stream_factory=lambda **_kwargs: FakeOutputStream(),
                playback_controller=controller,
            )
        )
