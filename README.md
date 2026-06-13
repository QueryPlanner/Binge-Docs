# Binge Docs

Listen to official documentation directly from your terminal.

```bash
binge-docs fastapi
binge-docs typer
```

Choose a built-in documentation source, search for a page, and start
listening. Binge Docs downloads the selected official page, removes visual
content such as code blocks and tables, and streams the remaining prose
through Kokoro.

## Requirements

- Python 3.10 through 3.13
- An internet connection for the first catalog, page, and model downloads
- A working audio output device
- PortAudio when required by your operating system

On Debian or Ubuntu, install PortAudio before installing Binge Docs:

```bash
sudo apt-get install portaudio19-dev
```

## Install

Clone this repository and install it with `uv`:

```bash
uv tool install .
```

For local development:

```bash
uv sync
uv run binge-docs --help
```

The first playback downloads approximately 120 MB of Kokoro model files into
your operating system's user cache.

## Built-In Sources

Binge Docs currently ships with:

- FastAPI via `binge-docs fastapi`
- Typer via `binge-docs typer`

## Choose A Page

Start the interactive FastAPI browser:

```bash
binge-docs fastapi
```

Or browse Typer:

```bash
binge-docs typer
```

First choose a section such as Tutorial, Advanced, Deployment, How-To, or
Reference. Typer uses sections such as Features, Learn, Reference, Resources,
About, and Release Notes. Then type in the page picker to filter the available
pages.

During playback:

- Press `space` to pause or resume
- Press `+` or `-` to change speed for upcoming audio
- Press `q` to stop cleanly
- Press `Ctrl+C` to force stop

## Open A Page Directly

Skip the menus with a page slug:

```bash
binge-docs fastapi --page tutorial/first-steps
binge-docs typer --page tutorial/first-steps
```

A full official URL also works:

```bash
binge-docs fastapi \
  --page https://fastapi.tiangolo.com/tutorial/first-steps/

binge-docs typer \
  --page https://typer.tiangolo.com/tutorial/first-steps/
```

Direct page selection is required when the command is run without an
interactive terminal.

## Voice And Speed

Use a supported US or UK English voice:

```bash
binge-docs fastapi \
  --page tutorial/first-steps \
  --voice bf_emma \
  --speed 1.2

binge-docs typer \
  --page tutorial/first-steps \
  --voice bf_emma \
  --speed 1.2
```

List all supported voices:

```bash
binge-docs voices
```

Playback speed must be between `0.5` and `2.0`. The default voice is
`af_heart`, and the default speed is `1.0`.

## Model Setup

Models download automatically on first playback. To download them in advance
or verify and repair existing files, run:

```bash
binge-docs setup
```

Downloads are pinned and verified with SHA-256 checksums before use.

## Offline Behavior

Each built-in source keeps its own catalog and page cache for 24 hours. After
that, Binge Docs tries to refresh the cached content. If the refresh fails, it
uses the stale copy and displays an offline warning.

A page that has never been opened cannot be played offline.

## What Gets Read

Binge Docs reads:

- Headings
- Paragraphs
- Lists and blockquotes
- Notes, tips, and warnings
- Link labels and inline code

It skips:

- Navigation and page metadata
- Code blocks and terminal output
- Tables and images
- Duplicate tab variants
- Scripts and visual controls

## Commands

```text
binge-docs fastapi [--page PAGE] [--voice VOICE] [--speed SPEED]
binge-docs typer [--page PAGE] [--voice VOICE] [--speed SPEED]
binge-docs voices
binge-docs setup
binge-docs --version
```
