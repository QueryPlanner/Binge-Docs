from __future__ import annotations

import threading
import types
from pathlib import Path

import pytest
import typer
from typer.testing import CliRunner

from binge_docs import __version__, cli
from binge_docs.documentation_sources import CatalogResult, DocumentationPage, PageResult
from binge_docs.errors import BingeDocsError
from binge_docs.model_store import ModelPaths
from binge_docs.speech import PlaybackController

runner = CliRunner()


def make_model_paths() -> ModelPaths:
    return ModelPaths(model=Path("/tmp/model.onnx"), voices=Path("/tmp/voices.bin"))


class StubSource:
    display_name = "Stub Docs"

    def load_catalog(self) -> CatalogResult:
        return CatalogResult(
            pages=(
                DocumentationPage(
                    title="First Steps",
                    slug="tutorial/first-steps",
                    url="https://docs.example.com/tutorial/first-steps/",
                    section="tutorial",
                    section_title="Tutorial",
                ),
            ),
            used_stale_cache=False,
        )

    def load_page(self, page_reference: str, pages: tuple[DocumentationPage, ...]) -> PageResult:
        if page_reference != "tutorial/first-steps":
            raise BingeDocsError("bad page")
        return PageResult(
            page=pages[0],
            html="<article class='md-content__inner'><p>Hello</p></article>",
            used_stale_cache=False,
        )

    def extract_narration(self, html: str) -> str:
        return "Narration"


class FakeThread:
    def __init__(self, *args: object, **kwargs: object) -> None:
        self.args = args
        self.kwargs = kwargs
        self.started = False
        self.join_timeout: float | None = None

    def start(self) -> None:
        self.started = True

    def join(self, timeout: float | None = None) -> None:
        self.join_timeout = timeout


class FakeStdin:
    def __init__(self, chars: list[str], *, tty: bool = True) -> None:
        self._chars = chars
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty

    def fileno(self) -> int:
        return 0

    def read(self, _count: int) -> str:
        return self._chars.pop(0)


class FakePrompt:
    def __init__(self, answer: str | None) -> None:
        self.answer = answer

    def ask(self) -> str | None:
        return self.answer


class FakeStdout:
    def __init__(self) -> None:
        self.output = ""

    def isatty(self) -> bool:
        return True

    def write(self, text: str) -> int:
        self.output += text
        return len(text)

    def flush(self) -> None:
        return None


def test_cli_listen_voices_and_version(monkeypatch) -> None:
    monkeypatch.setattr(cli, "MkDocsSource", lambda _url: StubSource())
    monkeypatch.setattr(cli, "_prepare_models", lambda verify_existing=False: make_model_paths())
    monkeypatch.setattr(
        cli,
        "_playback_input_listener",
        lambda _controller: cli.contextlib.nullcontext(),
    )

    async def fake_stream_speech(*_args, **_kwargs) -> None:
        return None

    monkeypatch.setattr(cli, "stream_speech", fake_stream_speech)

    listen_result = runner.invoke(
        cli.app,
        ["listen", "https://docs.example.com/", "--page", "tutorial/first-steps"],
    )
    assert listen_result.exit_code == 0
    assert "First Steps" in listen_result.stdout

    voices_result = runner.invoke(cli.app, ["voices"])
    assert voices_result.exit_code == 0
    assert "af_heart" in voices_result.stdout

    version_result = runner.invoke(cli.app, ["--version"])
    assert version_result.exit_code == 0
    assert f"binge-docs {__version__}" in version_result.stdout


def test_cli_reports_errors_and_setup_paths(monkeypatch) -> None:
    def bad_source(_url: str):
        raise BingeDocsError("invalid MkDocs URL")

    monkeypatch.setattr(cli, "MkDocsSource", bad_source)
    error_result = runner.invoke(cli.app, ["listen", "not-a-url"])
    assert error_result.exit_code == 1

    monkeypatch.setattr(cli, "MkDocsSource", lambda _url: StubSource())
    no_tty_result = runner.invoke(cli.app, ["listen", "https://docs.example.com/"])
    assert no_tty_result.exit_code == 1
    assert "Interactive selection requires a terminal." in no_tty_result.stderr

    sources_result = runner.invoke(cli.app, ["sources"])
    assert sources_result.exit_code == 2

    def raise_keyboard_interrupt(*, verify_existing: bool = False) -> ModelPaths:
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "_prepare_models", raise_keyboard_interrupt)
    setup_interrupt = runner.invoke(cli.app, ["setup"])
    assert setup_interrupt.exit_code == 130

    def raise_binge_docs_error(*, verify_existing: bool = False) -> ModelPaths:
        raise BingeDocsError("boom")

    monkeypatch.setattr(cli, "_prepare_models", raise_binge_docs_error)
    setup_error = runner.invoke(cli.app, ["setup"])
    assert setup_error.exit_code == 1


def test_stream_source_command_handles_keyboard_interrupt_and_application_errors(
    monkeypatch,
) -> None:
    source = StubSource()
    monkeypatch.setattr(cli, "_prepare_models", lambda verify_existing=False: make_model_paths())
    monkeypatch.setattr(
        cli,
        "_playback_input_listener",
        lambda _controller: cli.contextlib.nullcontext(),
    )

    async def raise_keyboard_interrupt(*_args, **_kwargs) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "stream_speech", raise_keyboard_interrupt)
    with pytest.raises(typer.Exit) as stopped:
        cli._stream_source_command(source, page="tutorial/first-steps", voice="af_heart", speed=1.0)
    assert stopped.value.exit_code == 130

    class BadSource(StubSource):
        def load_catalog(self) -> CatalogResult:
            raise BingeDocsError("catalog failed")

    with pytest.raises(typer.Exit) as failed:
        cli._stream_source_command(
            BadSource(),
            page="tutorial/first-steps",
            voice="af_heart",
            speed=1.0,
        )
    assert failed.value.exit_code == 1


def test_select_page_prepare_models_and_setup_success(monkeypatch) -> None:
    catalog = StubSource().load_catalog()
    answers = iter(["tutorial", "tutorial/first-steps"])
    monkeypatch.setattr(cli.sys, "stdin", FakeStdin([], tty=True))
    monkeypatch.setattr(cli.sys, "stdout", FakeStdout())
    monkeypatch.setattr(
        cli.questionary,
        "select",
        lambda *_args, **_kwargs: FakePrompt(next(answers)),
    )

    assert cli._select_page(catalog) == "tutorial/first-steps"

    monkeypatch.setattr(
        cli.questionary,
        "select",
        lambda *_args, **_kwargs: FakePrompt(None),
    )
    with pytest.raises(KeyboardInterrupt):
        cli._select_page(catalog)

    answers = iter(["tutorial", None])
    monkeypatch.setattr(
        cli.questionary,
        "select",
        lambda *_args, **_kwargs: FakePrompt(next(answers)),
    )
    with pytest.raises(KeyboardInterrupt):
        cli._select_page(catalog)

    class FakeStore:
        def ensure_assets(self, progress, *, verify_existing: bool) -> ModelPaths:
            progress("model.bin", 1, 2)
            progress("model.bin", 2, 2)
            assert verify_existing is True
            return make_model_paths()

    monkeypatch.setattr(cli, "ModelStore", lambda: FakeStore())
    assert cli._prepare_models(verify_existing=True) == make_model_paths()

    monkeypatch.setattr(cli, "_prepare_models", lambda verify_existing=False: make_model_paths())
    cli.setup()


def test_playback_helpers_cover_listener_paths(monkeypatch) -> None:
    controller = PlaybackController(1.0)
    original_handle_playback_key = cli._handle_playback_key
    original_windows_listener = cli._listen_for_playback_input_windows
    original_posix_listener = cli._listen_for_playback_input_posix
    assert "1.0x" in cli._playback_controls_message(1.0)

    cli._warn_if_stale("Stub", True, "catalog")
    cli._warn_if_stale("Stub", False, "catalog")

    with pytest.raises(typer.Exit) as error:
        cli._exit_with_error("nope")
    assert error.value.exit_code == 1

    monkeypatch.setattr(cli.sys, "stdin", FakeStdin([], tty=False))
    with cli._playback_input_listener(controller):
        pass

    fake_thread = FakeThread()
    monkeypatch.setattr(cli.sys, "stdin", FakeStdin([], tty=True))
    monkeypatch.setattr(cli.threading, "Thread", lambda *args, **kwargs: fake_thread)
    with cli._playback_input_listener(controller):
        pass
    assert fake_thread.started
    assert fake_thread.join_timeout == 0.5

    dispatches: list[str] = []
    monkeypatch.setattr(cli.sys, "platform", "win32")
    monkeypatch.setattr(
        cli,
        "_listen_for_playback_input_windows",
        lambda *_args: dispatches.append("windows"),
    )
    cli._listen_for_playback_input(controller, threading.Event())

    monkeypatch.setattr(cli.sys, "platform", "linux")
    monkeypatch.setattr(
        cli,
        "_listen_for_playback_input_posix",
        lambda *_args: dispatches.append("posix"),
    )
    cli._listen_for_playback_input(controller, threading.Event())
    monkeypatch.setattr(
        cli,
        "_listen_for_playback_input_posix",
        lambda *_args: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    cli._listen_for_playback_input(controller, threading.Event())
    assert dispatches == ["windows", "posix"]
    monkeypatch.setattr(
        cli,
        "_listen_for_playback_input_windows",
        original_windows_listener,
    )
    monkeypatch.setattr(
        cli,
        "_listen_for_playback_input_posix",
        original_posix_listener,
    )

    stop_listener = threading.Event()
    key_state = {"calls": 0}

    def kbhit() -> bool:
        key_state["calls"] += 1
        return key_state["calls"] > 1

    def getwch() -> str:
        stop_listener.set()
        return "q"

    monkeypatch.setitem(
        __import__("sys").modules,
        "msvcrt",
        types.SimpleNamespace(kbhit=kbhit, getwch=getwch),
    )
    monkeypatch.setattr(cli.time, "sleep", lambda _seconds: None)
    cli._listen_for_playback_input_windows(controller, stop_listener)

    posix_stdin = FakeStdin([""], tty=True)
    monkeypatch.setattr(cli.sys, "stdin", posix_stdin)
    select_answers = iter([([], [], []), ([posix_stdin], [], [])])
    monkeypatch.setitem(
        __import__("sys").modules,
        "select",
        types.SimpleNamespace(select=lambda *_args: next(select_answers)),
    )
    monkeypatch.setitem(
        __import__("sys").modules,
        "termios",
        types.SimpleNamespace(
            TCSADRAIN=1,
            tcgetattr=lambda _fd: "state",
            tcsetattr=lambda *_args: None,
        ),
    )
    monkeypatch.setitem(
        __import__("sys").modules,
        "tty",
        types.SimpleNamespace(setcbreak=lambda _fd: None),
    )
    cli._listen_for_playback_input_posix(controller, threading.Event())

    ready_stdin = FakeStdin(["x"], tty=True)
    posix_stop_listener = threading.Event()
    monkeypatch.setattr(cli.sys, "stdin", ready_stdin)
    monkeypatch.setitem(
        __import__("sys").modules,
        "select",
        types.SimpleNamespace(select=lambda *_args: ([ready_stdin], [], [])),
    )
    monkeypatch.setattr(
        cli,
        "_handle_playback_key",
        lambda _key, _controller: posix_stop_listener.set(),
    )
    cli._listen_for_playback_input_posix(controller, posix_stop_listener)
    monkeypatch.setattr(cli, "_handle_playback_key", original_handle_playback_key)

    cli._handle_playback_key(" ", controller)
    cli._handle_playback_key(" ", controller)
    cli._handle_playback_key("+", controller)
    cli._handle_playback_key("-", controller)
    cli._handle_playback_key("q", controller)
    cli._handle_playback_key("x", controller)
