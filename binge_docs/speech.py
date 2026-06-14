"""Kokoro speech streaming and audio playback."""

from __future__ import annotations

import re
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from binge_docs.errors import PlaybackError
from binge_docs.model_store import ModelPaths

MINIMUM_SPEED = 0.5
MAXIMUM_SPEED = 2.0
DEFAULT_SPEED = 1.0
SPEED_STEP = 0.1
DEFAULT_VOICE = "af_heart"
OUTPUT_FRAME_SIZE = 2_048
STARTUP_SILENCE_FRAME_COUNT = 1_024
MAX_PARAGRAPH_SEGMENT_LENGTH = 320
MAX_SYNTHESIS_BATCH_LENGTH = 900

US_ENGLISH_VOICES = (
    "af_heart",
    "af_alloy",
    "af_aoede",
    "af_bella",
    "af_jessica",
    "af_kore",
    "af_nicole",
    "af_nova",
    "af_river",
    "af_sarah",
    "af_sky",
    "am_adam",
    "am_echo",
    "am_eric",
    "am_fenrir",
    "am_liam",
    "am_michael",
    "am_onyx",
    "am_puck",
    "am_santa",
)
UK_ENGLISH_VOICES = (
    "bf_alice",
    "bf_emma",
    "bf_isabella",
    "bf_lily",
    "bm_daniel",
    "bm_fable",
    "bm_george",
    "bm_lewis",
)
SUPPORTED_VOICES = US_ENGLISH_VOICES + UK_ENGLISH_VOICES


@dataclass
class PlaybackController:
    """Thread-safe playback state shared by the CLI and audio streamer."""

    initial_speed: float
    _speed: float = field(init=False)
    _is_paused: bool = field(default=False, init=False)
    _stop_requested: bool = field(default=False, init=False)
    _state_lock: threading.Lock = field(default_factory=threading.Lock, init=False)
    _pause_changed: threading.Condition = field(init=False)

    def __post_init__(self) -> None:
        self._speed = validate_speed(self.initial_speed)
        self._pause_changed = threading.Condition(self._state_lock)

    @property
    def speed(self) -> float:
        with self._state_lock:
            return self._speed

    @property
    def is_paused(self) -> bool:
        with self._state_lock:
            return self._is_paused

    def toggle_pause(self) -> bool:
        with self._pause_changed:
            self._is_paused = not self._is_paused
            self._pause_changed.notify_all()
            return self._is_paused

    def request_stop(self) -> None:
        with self._pause_changed:
            self._stop_requested = True
            self._pause_changed.notify_all()

    def increase_speed(self) -> float:
        with self._state_lock:
            updated_speed = min(MAXIMUM_SPEED, self._speed + SPEED_STEP)
            self._speed = round(updated_speed, 1)
            return self._speed

    def decrease_speed(self) -> float:
        with self._state_lock:
            updated_speed = max(MINIMUM_SPEED, self._speed - SPEED_STEP)
            self._speed = round(updated_speed, 1)
            return self._speed

    def wait_if_paused(self) -> None:
        with self._pause_changed:
            while self._is_paused and not self._stop_requested:
                self._pause_changed.wait(timeout=0.1)

    def ensure_not_stopped(self) -> None:
        with self._state_lock:
            if self._stop_requested:
                raise KeyboardInterrupt


def validate_voice(voice: str) -> str:
    """Validate and normalize a supported English voice."""

    normalized_voice = voice.strip().lower()
    if normalized_voice not in SUPPORTED_VOICES:
        raise PlaybackError(
            f"Unsupported voice '{voice}'. Run 'binge-docs voices' to see available voices."
        )
    return normalized_voice


def validate_speed(speed: float) -> float:
    """Validate the supported Kokoro playback speed range."""

    if MINIMUM_SPEED <= speed <= MAXIMUM_SPEED:
        return speed
    raise PlaybackError(
        f"Speed must be between {MINIMUM_SPEED:.1f} and {MAXIMUM_SPEED:.1f}."
    )


def language_for_voice(voice: str) -> str:
    """Infer the Kokoro language code from the voice family."""

    return "en-gb" if voice.startswith(("bf_", "bm_")) else "en-us"


async def stream_speech(
    text: str,
    model_paths: ModelPaths,
    voice: str = DEFAULT_VOICE,
    speed: float = DEFAULT_SPEED,
    *,
    kokoro_factory: Callable[[str, str], Any] | None = None,
    output_stream_factory: Callable[..., Any] | None = None,
    playback_controller: PlaybackController | None = None,
) -> None:
    """Generate speech chunks and play them in sequence."""

    validated_voice = validate_voice(voice)
    validated_speed = validate_speed(speed)
    controller = playback_controller or PlaybackController(validated_speed)

    if kokoro_factory is None:
        from kokoro_onnx import Kokoro

        kokoro_factory = Kokoro

    if output_stream_factory is None:
        import sounddevice

        output_stream_factory = sounddevice.OutputStream

    try:
        kokoro = kokoro_factory(str(model_paths.model), str(model_paths.voices))
        audio_player = _StreamingAudioPlayer(output_stream_factory, controller)
        try:
            for segment in _split_text_into_segments(text):
                controller.ensure_not_stopped()
                controller.wait_if_paused()
                controller.ensure_not_stopped()

                audio_chunks = kokoro.create_stream(
                    segment,
                    voice=validated_voice,
                    speed=controller.speed,
                    lang=language_for_voice(validated_voice),
                )

                async for samples, sample_rate in audio_chunks:
                    controller.ensure_not_stopped()
                    controller.wait_if_paused()
                    controller.ensure_not_stopped()
                    audio_player.play_chunk(samples, sample_rate)
        finally:
            audio_player.close()
    except KeyboardInterrupt:
        raise
    except Exception as error:
        raise PlaybackError(
            "Audio playback failed. Check that an output device is available and try again."
        ) from error


def _split_text_into_segments(text: str) -> list[str]:
    """Split narration into synthesis batches that balance flow and responsiveness."""

    paragraphs = [paragraph.strip() for paragraph in text.split("\n\n") if paragraph.strip()]
    paragraph_segments: list[str] = []

    for paragraph in paragraphs:
        paragraph_segments.extend(_split_paragraph(paragraph))

    merged_segments = _merge_segments_for_streaming(paragraph_segments)
    if merged_segments:
        return merged_segments

    return [text.strip()] if text.strip() else []


def _split_paragraph(paragraph: str) -> list[str]:
    if len(paragraph) <= MAX_PARAGRAPH_SEGMENT_LENGTH:
        return [paragraph]

    sentence_boundary_pattern = r"(?<=[.!?])\s+"
    sentences = [sentence.strip() for sentence in re.split(sentence_boundary_pattern, paragraph)]
    sentences = [sentence for sentence in sentences if sentence]

    if len(sentences) <= 1:
        return [paragraph]

    segments: list[str] = []
    current_segment = ""

    for sentence in sentences:
        candidate_segment = sentence if not current_segment else f"{current_segment} {sentence}"
        if len(candidate_segment) <= MAX_PARAGRAPH_SEGMENT_LENGTH:
            current_segment = candidate_segment
            continue

        if current_segment:
            segments.append(current_segment)
        current_segment = sentence

    if current_segment:  # pragma: no branch
        segments.append(current_segment)

    return segments


def _merge_segments_for_streaming(segments: list[str]) -> list[str]:
    """Merge short narration segments to avoid long synthesis gaps between headings."""

    if not segments:
        return []

    merged_segments: list[str] = []
    current_batch = ""

    for segment in segments:
        if not current_batch:
            current_batch = segment
            continue

        candidate_batch = f"{current_batch}\n\n{segment}"
        if len(candidate_batch) <= MAX_SYNTHESIS_BATCH_LENGTH:
            current_batch = candidate_batch
            continue

        merged_segments.append(current_batch)
        current_batch = segment

    if current_batch:  # pragma: no branch
        merged_segments.append(current_batch)

    return merged_segments


@dataclass
class _StreamingAudioPlayer:
    """Play generated speech in small frames for responsive controls."""

    output_stream_factory: Callable[..., Any]
    playback_controller: PlaybackController
    output_stream: Any | None = None
    _has_primed_output: bool = False

    def play_chunk(self, samples: Any, sample_rate: int) -> None:
        audio_frame = samples.reshape(-1, 1)
        self._ensure_output_stream(sample_rate)
        self._prime_output_stream(audio_frame)

        total_frame_count = len(audio_frame)
        frame_start = 0

        while frame_start < total_frame_count:
            self.playback_controller.ensure_not_stopped()
            self.playback_controller.wait_if_paused()
            self.playback_controller.ensure_not_stopped()

            frame_end = min(frame_start + OUTPUT_FRAME_SIZE, total_frame_count)
            self.output_stream.write(audio_frame[frame_start:frame_end])
            frame_start = frame_end

    def close(self) -> None:
        if self.output_stream is None:
            return

        self.output_stream.stop()
        self.output_stream.close()
        self.output_stream = None

    def _ensure_output_stream(self, sample_rate: int) -> None:
        if self.output_stream is not None:
            return

        self.output_stream = self.output_stream_factory(
            samplerate=sample_rate,
            channels=1,
            dtype="float32",
            blocksize=OUTPUT_FRAME_SIZE,
        )
        self.output_stream.start()

    def _prime_output_stream(self, audio_frame: Any) -> None:
        if self.output_stream is None or self._has_primed_output:
            return

        silence_frame_count = min(STARTUP_SILENCE_FRAME_COUNT, len(audio_frame))
        if silence_frame_count <= 0:
            self._has_primed_output = True
            return

        silent_prefix = audio_frame[:silence_frame_count] * 0
        self.output_stream.write(silent_prefix)
        self._has_primed_output = True
