"""Typer command-line interface for Binge Docs."""

from __future__ import annotations

import asyncio
import contextlib
import sys
import threading
import time
from collections import OrderedDict
from collections.abc import Iterator
from typing import Annotated

import questionary
import typer
from questionary import Choice
from rich.console import Console
from rich.progress import (
    BarColumn,
    DownloadColumn,
    Progress,
    TaskID,
    TextColumn,
    TransferSpeedColumn,
)
from rich.table import Table

from binge_docs import __version__
from binge_docs.documentation_sources import (
    FASTAPI_SOURCE,
    TYPER_SOURCE,
    CatalogResult,
    DocumentationPage,
    DocumentationSource,
)
from binge_docs.errors import BingeDocsError
from binge_docs.model_store import ModelPaths, ModelStore
from binge_docs.speech import (
    DEFAULT_VOICE,
    UK_ENGLISH_VOICES,
    US_ENGLISH_VOICES,
    PlaybackController,
    stream_speech,
    validate_speed,
    validate_voice,
)

app = typer.Typer(
    name="binge-docs",
    help="Choose official documentation and listen from your terminal.",
    no_args_is_help=True,
    add_completion=True,
)
console = Console()
error_console = Console(stderr=True)


def version_callback(value: bool) -> None:
    """Print the package version and exit."""

    if value:
        typer.echo(f"binge-docs {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    version: Annotated[
        bool,
        typer.Option(
            "--version",
            help="Show the installed version and exit.",
            callback=version_callback,
            is_eager=True,
        ),
    ] = False,
) -> None:
    """Stream official documentation as speech."""


@app.command("fastapi")
def fastapi_command(
    page: Annotated[
        str | None,
        typer.Option(
            "--page",
            "-p",
            help="Page slug or full fastapi.tiangolo.com URL.",
        ),
    ] = None,
    voice: Annotated[
        str,
        typer.Option("--voice", "-v", help="Kokoro US or UK English voice."),
    ] = DEFAULT_VOICE,
    speed: Annotated[
        float,
        typer.Option("--speed", "-s", help="Playback speed from 0.5 to 2.0."),
    ] = 1.0,
) -> None:
    """Choose and stream one page from the official FastAPI documentation."""

    _stream_source_command(
        FASTAPI_SOURCE,
        page=page,
        voice=voice,
        speed=speed,
    )


@app.command("typer")
def typer_command(
    page: Annotated[
        str | None,
        typer.Option(
            "--page",
            "-p",
            help="Page slug or full typer.tiangolo.com URL.",
        ),
    ] = None,
    voice: Annotated[
        str,
        typer.Option("--voice", "-v", help="Kokoro US or UK English voice."),
    ] = DEFAULT_VOICE,
    speed: Annotated[
        float,
        typer.Option("--speed", "-s", help="Playback speed from 0.5 to 2.0."),
    ] = 1.0,
) -> None:
    """Choose and stream one page from the official Typer documentation."""

    _stream_source_command(
        TYPER_SOURCE,
        page=page,
        voice=voice,
        speed=speed,
    )


def _stream_source_command(
    source: DocumentationSource,
    *,
    page: str | None,
    voice: str,
    speed: float,
) -> None:
    try:
        selected_voice = validate_voice(voice)
        selected_speed = validate_speed(speed)
        catalog = source.load_catalog()
        _warn_if_stale(source.display_name, catalog.used_stale_cache, "catalog")

        page_reference = page or _select_page(catalog)
        page_result = source.load_page(page_reference, catalog.pages)
        _warn_if_stale(source.display_name, page_result.used_stale_cache, "page")
        narration = source.extract_narration(page_result.html)

        console.print(f"\n[bold]{page_result.page.title}[/bold]")
        console.print(f"[dim]{page_result.page.url}[/dim]\n")

        model_paths = _prepare_models()
        playback_controller = PlaybackController(selected_speed)
        console.print(_playback_controls_message(playback_controller.speed))
        console.print()

        with _playback_input_listener(playback_controller):
            asyncio.run(
                stream_speech(
                    narration,
                    model_paths,
                    voice=selected_voice,
                    speed=selected_speed,
                    playback_controller=playback_controller,
                )
            )
    except KeyboardInterrupt:
        error_console.print("\n[yellow]Playback stopped.[/yellow]")
        raise typer.Exit(code=130) from None
    except BingeDocsError as error:
        _exit_with_error(str(error))


@app.command()
def voices() -> None:
    """List supported US and UK English voices."""

    table = Table(title="Supported Kokoro voices")
    table.add_column("Accent", style="cyan")
    table.add_column("Voice")
    table.add_column("Default")

    for voice in US_ENGLISH_VOICES:
        table.add_row("US English", voice, "yes" if voice == DEFAULT_VOICE else "")

    for voice in UK_ENGLISH_VOICES:
        table.add_row("UK English", voice, "")

    console.print(table)


@app.command()
def setup() -> None:
    """Download or repair the speech model files."""

    try:
        _prepare_models(verify_existing=True)
        console.print("[green]Speech models are ready.[/green]")
    except KeyboardInterrupt:
        error_console.print("\n[yellow]Setup stopped.[/yellow]")
        raise typer.Exit(code=130) from None
    except BingeDocsError as error:
        _exit_with_error(str(error))


def _select_page(catalog: CatalogResult) -> str:
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise BingeDocsError(
            "Interactive selection requires a terminal. "
            "Provide a page with '--page tutorial/first-steps'."
        )

    pages_by_section: OrderedDict[str, list[DocumentationPage]] = OrderedDict()
    section_titles: dict[str, str] = {}

    for page in catalog.pages:
        pages_by_section.setdefault(page.section, []).append(page)
        section_titles[page.section] = page.section_title

    section_choices = [
        Choice(
            title=f"{section_titles[section]} ({len(pages)} pages)",
            value=section,
        )
        for section, pages in pages_by_section.items()
    ]
    selected_section = questionary.select(
        "Choose a documentation section:",
        choices=section_choices,
    ).ask()
    if selected_section is None:
        raise KeyboardInterrupt

    page_choices = [
        Choice(title=f"{page.title}  [{page.slug}]", value=page.slug)
        for page in pages_by_section[selected_section]
    ]
    selected_page = questionary.select(
        "Choose a page:",
        choices=page_choices,
        use_search_filter=True,
        use_jk_keys=False,
    ).ask()
    if selected_page is None:
        raise KeyboardInterrupt

    return selected_page


def _prepare_models(*, verify_existing: bool = False) -> ModelPaths:
    store = ModelStore()
    tasks: dict[str, TaskID] = {}

    with Progress(
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        DownloadColumn(),
        TransferSpeedColumn(),
        console=console,
    ) as progress:

        def report_download(filename: str, completed: int, total: int | None) -> None:
            task_id = tasks.get(filename)
            if task_id is None:
                task_id = progress.add_task(
                    f"Downloading {filename}",
                    total=total,
                )
                tasks[filename] = task_id
            progress.update(task_id, completed=completed, total=total)

        return store.ensure_assets(
            report_download,
            verify_existing=verify_existing,
        )


def _warn_if_stale(
    source_display_name: str,
    used_stale_cache: bool,
    content_name: str,
) -> None:
    if used_stale_cache:
        error_console.print(
            f"[yellow]Offline: using the cached {source_display_name} {content_name}.[/yellow]"
        )


def _exit_with_error(message: str) -> None:
    error_console.print(f"[red]Error:[/red] {message}")
    raise typer.Exit(code=1)


def _playback_controls_message(speed: float) -> str:
    return (
        "[cyan]Streaming audio.[/cyan] "
        f"[dim]space pause/resume | +/- speed ({speed:.1f}x) | q stop | Ctrl+C force stop[/dim]"
    )


@contextlib.contextmanager
def _playback_input_listener(playback_controller: PlaybackController) -> Iterator[None]:
    if not sys.stdin.isatty():
        yield
        return

    stop_listener = threading.Event()
    listener = threading.Thread(
        target=_listen_for_playback_input,
        args=(playback_controller, stop_listener),
        daemon=True,
    )
    listener.start()

    try:
        yield
    finally:
        stop_listener.set()
        listener.join(timeout=0.5)


def _listen_for_playback_input(
    playback_controller: PlaybackController,
    stop_listener: threading.Event,
) -> None:
    try:
        if sys.platform == "win32":
            _listen_for_playback_input_windows(playback_controller, stop_listener)
            return

        _listen_for_playback_input_posix(playback_controller, stop_listener)
    except Exception:
        return


def _listen_for_playback_input_windows(
    playback_controller: PlaybackController,
    stop_listener: threading.Event,
) -> None:
    import msvcrt

    while not stop_listener.is_set():
        if not msvcrt.kbhit():
            time.sleep(0.05)
            continue

        key = msvcrt.getwch()
        _handle_playback_key(key, playback_controller)


def _listen_for_playback_input_posix(
    playback_controller: PlaybackController,
    stop_listener: threading.Event,
) -> None:
    import select
    import termios
    import tty

    file_descriptor = sys.stdin.fileno()
    original_terminal_settings = termios.tcgetattr(file_descriptor)
    tty.setcbreak(file_descriptor)

    try:
        while not stop_listener.is_set():
            ready_to_read, _, _ = select.select([sys.stdin], [], [], 0.1)
            if not ready_to_read:
                continue

            key = sys.stdin.read(1)
            if not key:
                playback_controller.request_stop()
                break
            _handle_playback_key(key, playback_controller)
    finally:
        termios.tcsetattr(file_descriptor, termios.TCSADRAIN, original_terminal_settings)


def _handle_playback_key(key: str, playback_controller: PlaybackController) -> None:
    if key == " ":
        is_paused = playback_controller.toggle_pause()
        status_message = "Paused." if is_paused else "Resumed."
        console.print(f"[cyan]{status_message}[/cyan]")
        return

    if key == "+":
        updated_speed = playback_controller.increase_speed()
        console.print(f"[cyan]Speed set to {updated_speed:.1f}x for upcoming audio.[/cyan]")
        return

    if key == "-":
        updated_speed = playback_controller.decrease_speed()
        console.print(f"[cyan]Speed set to {updated_speed:.1f}x for upcoming audio.[/cyan]")
        return

    if key.lower() == "q":
        playback_controller.request_stop()
        console.print("[yellow]Stopping playback...[/yellow]")


if __name__ == "__main__":
    app()
