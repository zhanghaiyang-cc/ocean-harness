"""Public architecture diagrams.

Every diagram lives in ``docs/architecture/<name>/<name>.html``; this router
flattens them under ``/architecture/<name>.html`` so sibling drilldown links
authored by Archify resolve without exposing review or evidence folders.
"""

from __future__ import annotations

import re
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse, RedirectResponse

router = APIRouter(tags=["architecture-docs"])

_ARCH_DIR = Path(__file__).resolve().parents[3] / "docs" / "architecture"
_MAIN_FILE = "ocean-harness-architecture.html"
_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\.html$")


def _diagram_path(filename: str) -> Path | None:
    if not _FILENAME_RE.fullmatch(filename):
        return None
    stem = filename[: -len(".html")]
    candidate = (_ARCH_DIR / stem / filename).resolve()
    try:
        candidate.relative_to(_ARCH_DIR.resolve())
    except ValueError:
        return None
    return candidate if candidate.is_file() else None


def _main_redirect() -> RedirectResponse:
    return RedirectResponse(url=f"/architecture/{_MAIN_FILE}", status_code=307)


@router.get("", include_in_schema=False)
@router.get("/", include_in_schema=False)
async def architecture_index() -> RedirectResponse:
    return _main_redirect()


@router.get("/{filename}", include_in_schema=False)
async def architecture_file(filename: str) -> FileResponse:
    path = _diagram_path(filename)
    if path is None:
        raise HTTPException(status_code=404, detail="architecture diagram not found")
    return FileResponse(path, media_type="text/html; charset=utf-8")
