"""The web interface's files (docs/coordination/dashboard.md).

The pages are static: the server fills in nothing, so nothing written by an agent ever
meets HTML here. The browser gets the data from the API, and shows it as text. The files
are read once at startup, and only those are served: no path comes from a request.
"""

import logging
import os
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Final

from fastapi import APIRouter, Response

_log = logging.getLogger(__name__)

TYPES: Final = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
}
# Only this server's own files run or load, nothing inline, and no page frames these.
# Trusted Types: the browser itself refuses to turn a string into HTML or script.
CONTENT_SECURITY_POLICY: Final = "; ".join(
    (
        "default-src 'none'",
        "script-src 'self'",
        "style-src 'self'",
        "img-src 'self'",
        "connect-src 'self'",
        "base-uri 'none'",
        "form-action 'none'",
        "frame-ancestors 'none'",
        "require-trusted-types-for 'script'",
        "trusted-types 'none'",
    )
)
HEADERS: Final[Mapping[str, str]] = {
    "Content-Security-Policy": CONTENT_SECURITY_POLICY,
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Permissions-Policy": "camera=(), geolocation=(), microphone=()",
    "Cache-Control": "no-cache",
}


def read_files(directory: Path) -> dict[str, tuple[bytes, str]]:
    """The interface's files by URL path; ``index.html`` is the root."""
    files = {}
    for path in sorted(directory.rglob("*")):
        if path.is_symlink() or not path.is_file() or path.suffix not in TYPES:
            continue
        name = path.relative_to(directory).as_posix()
        files["/" if name == "index.html" else f"/{name}"] = (path.read_bytes(), TYPES[path.suffix])
    return files


def _page(content: bytes, media_type: str) -> Callable[[], Response]:
    def page() -> Response:
        return Response(content, media_type=media_type, headers=dict(HEADERS))

    return page


def build_router(directory: Path | None = None) -> APIRouter:
    """Serve the files of ``directory``, else of SWAIRM_WEB_DIR, else of ./web."""
    router = APIRouter()
    directory = directory or Path(os.environ.get("SWAIRM_WEB_DIR", "web"))
    files = read_files(directory) if directory.is_dir() else {}
    if "/" not in files:
        _log.warning("No web interface in %s: only the API is served.", directory)
    for url, (content, media_type) in files.items():
        router.add_api_route(url, _page(content, media_type), methods=["GET"])
    return router
