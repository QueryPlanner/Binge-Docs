"""Download and validate Kokoro model assets."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import httpx
from platformdirs import user_cache_path

from binge_docs.errors import ModelError

MODEL_RELEASE_URL = (
    "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0"
)
DOWNLOAD_ATTEMPTS = 3
DOWNLOAD_CHUNK_SIZE = 1024 * 1024

DownloadProgress = Callable[[str, int, int | None], None]


@dataclass(frozen=True)
class ModelAsset:
    """A pinned model file required for speech generation."""

    filename: str
    url: str
    sha256: str


@dataclass(frozen=True)
class ModelPaths:
    """Validated local model paths."""

    model: Path
    voices: Path


MODEL_ASSET = ModelAsset(
    filename="kokoro-v1.0.int8.onnx",
    url=f"{MODEL_RELEASE_URL}/kokoro-v1.0.int8.onnx",
    sha256="6e742170d309016e5891a994e1ce1559c702a2ccd0075e67ef7157974f6406cb",
)
VOICES_ASSET = ModelAsset(
    filename="voices-v1.0.bin",
    url=f"{MODEL_RELEASE_URL}/voices-v1.0.bin",
    sha256="bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d",
)
REQUIRED_ASSETS = (MODEL_ASSET, VOICES_ASSET)


class ModelStore:
    """Ensure pinned Kokoro assets exist in the user cache."""

    def __init__(
        self,
        model_dir: Path | None = None,
        downloader: Callable[[ModelAsset, Path, DownloadProgress | None], None] | None = None,
    ) -> None:
        self.model_dir = model_dir or user_cache_path("binge-docs") / "models"
        self.downloader = downloader or download_asset

    def ensure_assets(
        self,
        progress: DownloadProgress | None = None,
        *,
        verify_existing: bool = False,
    ) -> ModelPaths:
        """Download missing or invalid model assets and return their paths."""

        self.model_dir.mkdir(parents=True, exist_ok=True)

        for asset in REQUIRED_ASSETS:
            destination = self.model_dir / asset.filename
            asset_is_ready = destination.is_file()

            if asset_is_ready and verify_existing:
                asset_is_ready = calculate_sha256(destination) == asset.sha256

            if asset_is_ready:
                continue

            destination.unlink(missing_ok=True)
            try:
                self.downloader(asset, destination, progress)
            except Exception as error:
                destination.unlink(missing_ok=True)
                if isinstance(error, ModelError):
                    raise
                raise ModelError(
                    f"Could not download {asset.filename}. "
                    "Check your internet connection and run 'binge-docs setup'."
                ) from error

            actual_checksum = calculate_sha256(destination)
            if actual_checksum != asset.sha256:
                destination.unlink(missing_ok=True)
                raise ModelError(
                    f"Downloaded {asset.filename} failed verification. "
                    "Run 'binge-docs setup' to try again."
                )

        return ModelPaths(
            model=self.model_dir / MODEL_ASSET.filename,
            voices=self.model_dir / VOICES_ASSET.filename,
        )


def download_asset(
    asset: ModelAsset,
    destination: Path,
    progress: DownloadProgress | None = None,
) -> None:
    """Download one model asset atomically with bounded retries."""

    temporary_path = destination.with_suffix(f"{destination.suffix}.tmp")
    timeout = httpx.Timeout(connect=15.0, read=60.0, write=15.0, pool=15.0)
    last_error: Exception | None = None

    for _attempt in range(DOWNLOAD_ATTEMPTS):
        temporary_path.unlink(missing_ok=True)
        downloaded_bytes = 0

        try:
            with (
                httpx.stream(
                    "GET",
                    asset.url,
                    follow_redirects=True,
                    timeout=timeout,
                ) as response,
                temporary_path.open("wb") as output_file,
            ):
                response.raise_for_status()
                total_bytes = _content_length(response)

                for chunk in response.iter_bytes(DOWNLOAD_CHUNK_SIZE):
                    output_file.write(chunk)
                    downloaded_bytes += len(chunk)
                    if progress:
                        progress(asset.filename, downloaded_bytes, total_bytes)

            temporary_path.replace(destination)
            return
        except (httpx.HTTPError, OSError) as error:
            last_error = error

    temporary_path.unlink(missing_ok=True)
    raise ModelError(f"Could not download {asset.filename} after several attempts.") from last_error


def calculate_sha256(path: Path) -> str:
    """Calculate a file's SHA-256 digest without loading it into memory."""

    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(DOWNLOAD_CHUNK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _content_length(response: httpx.Response) -> int | None:
    value = response.headers.get("content-length")
    if value is None:
        return None

    try:
        return int(value)
    except ValueError:
        return None

