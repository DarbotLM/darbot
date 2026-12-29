"""Copy finished files out of scratch directories.

Ray workers and other short-lived jobs often write under a temporary
directory that disappears with the process. Set ``GEN_AUDIO_ARTIFACT_DIR``
(or pass a destination) and copy the WAV, PNG, and JSON you mean to keep.
"""

from __future__ import annotations

import hashlib
import os
import shutil
from pathlib import Path


def resolve_artifact_dir(dest_dir: str | Path | None = None) -> Path | None:
    """Return the durable directory, creating it, or None when unset."""
    raw = dest_dir or os.environ.get("GEN_AUDIO_ARTIFACT_DIR", "").strip()
    media = os.environ.get("GENAI_MEDIA_ROOT", "").strip()
    if not raw and media:
        if not Path(media).is_absolute():
            raise ValueError("GENAI_MEDIA_ROOT must be an absolute directory")
        raw = Path(media) / "audio" / "generated"
    if raw in (None, ""):
        return None
    path = Path(raw)
    path.mkdir(parents=True, exist_ok=True)
    return path


def publish_copy(src: Path | str, dest_dir: str | Path | None = None) -> Path:
    """Copy ``src`` into the artifact directory.

    When no directory is configured, return ``src`` unchanged. A copy next
    to itself is skipped.
    """
    source = Path(src)
    if not source.is_file():
        raise FileNotFoundError(f"artifact source does not exist: {source}")
    root = resolve_artifact_dir(dest_dir)
    if root is None:
        return source
    destination = root / source.name
    if destination.resolve() == source.resolve():
        return source
    if dest_dir or os.environ.get("GEN_AUDIO_ARTIFACT_DIR", "").strip():
        shutil.copy2(source, destination)
        return destination
    # Default shared storage is used by multiple machines. Never replace another run.
    with source.open("rb") as stream:
        expected = hashlib.file_digest(stream, "sha256").digest()
    alternate = root / f"{source.stem}-{expected.hex()[:16]}{source.suffix}"
    for target in (destination, alternate):
        try:
            with source.open("rb") as stream, target.open("xb") as output:
                shutil.copyfileobj(stream, output)
        except FileExistsError:
            if target.is_symlink() or not target.is_file():
                raise
        with target.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").digest() == expected:
                return target
    raise FileExistsError(f"Different media already exists at {alternate}")
