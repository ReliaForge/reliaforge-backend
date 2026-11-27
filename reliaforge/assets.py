"""Safe path resolution and deterministic MIME types for static console and UI assets."""

from __future__ import annotations

import mimetypes
from pathlib import Path

STATIC_MIME_TYPES: dict[str, str] = {
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".svg": "image/svg+xml",
    ".woff2": "font/woff2",
    ".map": "application/json; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".png": "image/png",
    ".ico": "image/x-icon",
}


def parse_safe_relative_parts(relative_path: str) -> tuple[str, ...] | None:
    """Split a relative POSIX asset path and reject traversal or device tokens."""

    if (
        not relative_path
        or "\x00" in relative_path
        or "\\" in relative_path
        or ":" in relative_path
        or relative_path.startswith("/")
    ):
        return None
    parts = relative_path.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        return None
    return tuple(parts)


def resolve_safe_file(root: Path, relative_path: str) -> Path | None:
    """Resolve a regular file strictly inside root, blocking traversal and symlink escape."""

    parts = parse_safe_relative_parts(relative_path)
    if parts is None:
        return None
    try:
        resolved_root = root.resolve()
        if not resolved_root.is_dir():
            return None
        current = resolved_root
        for part in parts:
            current = current / part
            if current.is_symlink() and not current.resolve().is_relative_to(resolved_root):
                return None
        resolved = current.resolve()
        if not resolved.is_relative_to(resolved_root) or not resolved.is_file():
            return None
        return resolved
    except (OSError, RuntimeError):
        return None


def media_type_for_path(path: Path) -> str:
    """Return an explicit MIME type immune to host OS registry overrides."""

    suffix = path.suffix.lower()
    if suffix in STATIC_MIME_TYPES:
        return STATIC_MIME_TYPES[suffix]
    guessed, _ = mimetypes.guess_type(path.name)
    return guessed or "application/octet-stream"
