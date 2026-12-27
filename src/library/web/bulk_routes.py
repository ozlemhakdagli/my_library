"""Bulk add pages: a list or photos -> editable preview -> one save.

The preview keeps its rows in the form itself, so the server stores nothing until the
user saves.
"""

import base64
import binascii
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Annotated

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from starlette.datastructures import FormData

from library import bulk, covers, db
from library.backup import make_backup
from library.bulk import BulkError, Row
from library.config import Settings
from library.llm import LLMError, LLMUnavailable, chat_json

ROW_FIELDS = ("title", "subtitle", "authors", "publisher", "note", "cover", "ack")
VISION_MAX_SIDE = 1600
VISION_TIMEOUT = 180.0  # a shelf photo with many books takes longer than a chat reply


def encode_cover(photo: bytes) -> str:
    return base64.b64encode(covers.to_jpeg(photo)).decode("ascii")


def decode_cover(value: str) -> bytes | None:
    """The image in a hidden cover field, or None when it is empty or not a usable image."""
    if not value:
        return None
    try:
        photo = base64.b64decode(value, validate=True)
        covers._open_cover(photo)
    except (binascii.Error, ValueError):
        return None
    return photo


def _rows_from_form(form: FormData) -> list[Row]:
    rows = []
    for key in form.getlist("row")[: bulk.MAX_ROWS]:
        values = {name: str(form.get(f"{name}.{key}", "")).strip() for name in ROW_FIELDS}
        rows.append(Row(key=str(key), picked=f"pick.{key}" in form, **values))
    return rows


def read_photo(client, settings: Settings, photo: bytes) -> list[Row]:
    """Rows for the books the local model reads in a photo; one blank row when it reads none."""
    image = base64.b64encode(covers.to_jpeg(photo, VISION_MAX_SIDE)).decode("ascii")
    content = [
        {"type": "text", "text": "List the books in this photo."},
        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{image}"}},
    ]
    try:
        reply = chat_json(
            client,
            settings,
            bulk.PHOTO_PROMPT,
            content,
            timeout=max(settings.llm_timeout, VISION_TIMEOUT),
        )
        rows = bulk.rows_from_reply(reply)
    except LLMUnavailable:
        raise
    except LLMError:
        rows = []  # an unusable reply for this photo only
    if not rows:
        rows = [Row(picked=False)]
    if len(rows) == 1:
        rows[0].cover = encode_cover(photo)
    return rows


def register(
    app: FastAPI,
    settings: Settings,
    render: Callable[..., HTMLResponse],
    translator: Callable[..., Callable[..., str]],
    open_db: Callable,
) -> None:
    def page(request: Request, lang: str | None, status_code: int = 200, **context) -> HTMLResponse:
        values = {"rows": [], "error": None, "added": None, "pasted": "", **context}
        return render(request, "bulk.html", lang, status_code=status_code, **values)

    @app.get("/books/bulk", response_class=HTMLResponse)
    def bulk_page(request: Request, lang: str | None = None, added: int | None = None) -> HTMLResponse:
        return page(request, lang, added=added)

    @app.post("/books/bulk/preview", response_class=HTMLResponse)
    def bulk_preview(
        request: Request,
        pasted: Annotated[str, Form()] = "",
        list_file: Annotated[UploadFile | None, File()] = None,
        lang: str | None = None,
    ) -> HTMLResponse:
        t = translator(request, lang)
        try:
            if list_file is not None and list_file.filename:
                data = list_file.file.read(bulk.MAX_FILE_BYTES + 1)
                rows = bulk.parse_file(data, list_file.filename)
            else:
                rows = bulk.parse_text(pasted)
        except BulkError as exc:
            return page(request, lang, 400, error=t(exc.key), pasted=pasted)
        with open_db(settings) as conn:
            bulk.check_rows(conn, rows)
        for row in rows:
            row.picked = row.picked and row.status == "new"
        return page(request, lang, rows=rows)

    @app.post("/books/bulk/photo", response_model=None)
    def bulk_photo(
        request: Request,
        photo: Annotated[UploadFile, File()],
        lang: str | None = None,
    ) -> Response:
        """Table rows for one photo. Nothing is saved."""
        t = translator(request, lang)
        data = photo.file.read(covers.MAX_UPLOAD_BYTES + 1)
        try:
            rows = read_photo(app.state.llm_client, settings, data)
        except LLMUnavailable:
            return PlainTextResponse(t("bulk_err_llm"), status_code=503)
        except ValueError:
            return PlainTextResponse(t("err_cover_type"), status_code=400)
        with open_db(settings) as conn:
            bulk.check_rows(conn, rows)
        return render(request, "_bulk_rows.html", lang, rows=rows)

    def save(rows: list[Row]) -> tuple[str | None, int]:
        """(error key, number of books added). Nothing is added when there is an error."""
        picked = [row for row in rows if row.picked]
        with open_db(settings) as conn:
            blocked = bulk.check_rows(conn, rows)
            if not picked:
                return "bulk_err_none", 0
            if blocked:
                invalid = any(row.status == "invalid" for row in picked)
                return ("bulk_err_invalid" if invalid else "bulk_err_duplicate"), 0

            make_backup(settings.db_path, settings.backup_dir, datetime.now())
            written: list[Path] = []

            def store_cover(book_id: int, photo: bytes) -> tuple[str, str]:
                written.append(Path(settings.cover_dir) / f"{book_id}.jpg")
                return covers.save_cover(photo, book_id, settings.cover_dir)

            books = [
                {
                    "title": row.title,
                    "subtitle": row.subtitle,
                    "author_names": row.authors.split(";"),
                    "publisher": row.publisher,
                    "note": row.note,
                    "cover": decode_cover(row.cover),
                }
                for row in picked
            ]
            try:
                return None, len(db.add_books(conn, books, store_cover))
            except Exception:
                for path in written:  # the books were rolled back; drop their photos too
                    path.unlink(missing_ok=True)
                raise

    @app.post("/books/bulk/save", response_model=None)
    async def bulk_save(request: Request, lang: str | None = None) -> HTMLResponse | RedirectResponse:
        # Read by hand: a long list has more fields than the default form limit.
        form = await request.form(max_fields=bulk.MAX_ROWS * (len(ROW_FIELDS) + 2) + 10)
        rows = _rows_from_form(form)
        error, count = await run_in_threadpool(save, rows)
        if error:
            t = translator(request, lang)
            return page(request, lang, 409, rows=rows, error=t(error))
        return RedirectResponse(f"/books/bulk?added={count}", status_code=303)
