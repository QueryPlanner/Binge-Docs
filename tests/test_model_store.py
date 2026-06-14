from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from binge_docs.errors import ModelError
from binge_docs.model_store import (
    MODEL_ASSET,
    REQUIRED_ASSETS,
    VOICES_ASSET,
    ModelStore,
    _content_length,
    calculate_sha256,
    download_asset,
)


class StreamResponse:
    def __init__(self, *, chunks: tuple[bytes, ...], headers: dict[str, str] | None = None) -> None:
        self._chunks = chunks
        self.headers = headers or {}
        self.request = httpx.Request("GET", "https://example.com/file")

    def __enter__(self) -> StreamResponse:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def raise_for_status(self) -> None:
        return None

    def iter_bytes(self, _chunk_size: int):
        yield from self._chunks


def test_model_store_uses_existing_assets_without_redownloading(tmp_path) -> None:
    ready_paths = {}
    for asset in REQUIRED_ASSETS:
        destination = tmp_path / asset.filename
        destination.write_text("ready", encoding="utf-8")
        ready_paths[asset.filename] = destination

    store = ModelStore(
        model_dir=tmp_path,
        downloader=lambda *_args: (_ for _ in ()).throw(RuntimeError),
    )
    paths = store.ensure_assets()

    assert paths.model == ready_paths[MODEL_ASSET.filename]
    assert paths.voices == ready_paths[VOICES_ASSET.filename]


def test_model_store_redownloads_invalid_assets_and_wraps_errors(tmp_path, monkeypatch) -> None:
    for asset in REQUIRED_ASSETS:
        (tmp_path / asset.filename).write_text("wrong", encoding="utf-8")

    checksum_values = iter(["bad", MODEL_ASSET.sha256, "bad", VOICES_ASSET.sha256])
    monkeypatch.setattr(
        "binge_docs.model_store.calculate_sha256",
        lambda _path: next(checksum_values),
    )
    downloads: list[str] = []

    def downloader(asset, destination: Path, _progress) -> None:
        downloads.append(asset.filename)
        destination.write_bytes(asset.filename.encode("utf-8"))

    store = ModelStore(model_dir=tmp_path, downloader=downloader)
    store.ensure_assets(verify_existing=True)
    assert downloads == [MODEL_ASSET.filename, VOICES_ASSET.filename]

    failing_store = ModelStore(
        model_dir=tmp_path,
        downloader=lambda _asset, destination, _progress: (_ for _ in ()).throw(OSError("offline")),
    )
    for asset in REQUIRED_ASSETS:
        (tmp_path / asset.filename).unlink(missing_ok=True)

    with pytest.raises(ModelError):
        failing_store.ensure_assets()

    passthrough_store = ModelStore(
        model_dir=tmp_path,
        downloader=lambda _asset, _destination, _progress: (
            _ for _ in ()
        ).throw(ModelError("nope")),
    )
    with pytest.raises(ModelError):
        passthrough_store.ensure_assets()


def test_model_store_raises_on_checksum_mismatch(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("binge_docs.model_store.calculate_sha256", lambda _path: "wrong")
    store = ModelStore(
        model_dir=tmp_path,
        downloader=lambda _asset, destination, _progress: destination.write_bytes(b"downloaded"),
    )

    with pytest.raises(ModelError):
        store.ensure_assets()


def test_download_asset_retries_and_reports_progress(tmp_path, monkeypatch) -> None:
    attempts = {"count": 0}

    def fake_stream(*_args, **_kwargs):
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise httpx.HTTPError("try again")
        return StreamResponse(chunks=(b"ab", b"cd"), headers={"content-length": "4"})

    progress_updates: list[tuple[str, int, int | None]] = []
    monkeypatch.setattr("binge_docs.model_store.httpx.stream", fake_stream)

    destination = tmp_path / "asset.bin"
    download_asset(
        MODEL_ASSET,
        destination,
        lambda name, completed, total: progress_updates.append((name, completed, total)),
    )

    assert destination.read_bytes() == b"abcd"
    assert attempts["count"] == 2
    assert progress_updates[-1] == (MODEL_ASSET.filename, 4, 4)

    destination_without_progress = tmp_path / "asset-no-progress.bin"
    monkeypatch.setattr(
        "binge_docs.model_store.httpx.stream",
        lambda *_args, **_kwargs: StreamResponse(chunks=(b"ab",)),
    )
    download_asset(MODEL_ASSET, destination_without_progress)
    assert destination_without_progress.read_bytes() == b"ab"


def test_download_asset_raises_after_retries_and_support_helpers(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(
        "binge_docs.model_store.httpx.stream",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(httpx.HTTPError("still failing")),
    )

    with pytest.raises(ModelError):
        download_asset(MODEL_ASSET, tmp_path / "asset.bin")

    file_path = tmp_path / "checksum.txt"
    file_path.write_text("checksum", encoding="utf-8")
    assert calculate_sha256(file_path)
    assert _content_length(httpx.Response(200, headers={"content-length": "12"})) == 12
    assert _content_length(httpx.Response(200)) is None
    assert _content_length(httpx.Response(200, headers={"content-length": "bad"})) is None
