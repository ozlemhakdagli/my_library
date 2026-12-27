import csv
import os
import sqlite3
import tempfile
import zipfile
from contextlib import closing
from datetime import datetime
from pathlib import Path

from library import db

CSV_COLUMNS = ("id", "title", "subtitle", "authors", "publisher", "status", "on_loan", "note")


def make_backup(db_path: str, backup_dir: str, now: datetime) -> str:
    """Copy the database into ``backup_dir`` with SQLite's online backup API.

    Returns the full path of the new file, named ``library-YYYYMMDD-HHMMSS.db``.
    """
    os.makedirs(backup_dir, exist_ok=True)
    target = os.path.join(backup_dir, now.strftime("library-%Y%m%d-%H%M%S.db"))
    with closing(sqlite3.connect(db_path)) as src, closing(sqlite3.connect(target)) as dst:
        src.backup(dst)
    return target


def make_backup_zip(db_path: str, cover_dir: str, out_path: str, now: datetime) -> int:
    """Write the database and all cover photos to one ZIP file.

    The archive holds ``library.db`` and ``covers/<book id>.jpg``. Returns the number of covers.
    """
    count = 0
    with tempfile.TemporaryDirectory() as tmp_dir, zipfile.ZipFile(out_path, "w") as archive:
        copy = make_backup(db_path, tmp_dir, now)
        archive.write(copy, "library.db", compress_type=zipfile.ZIP_DEFLATED)
        for path in sorted(Path(cover_dir).glob("*.jpg")):
            try:
                archive.write(path, f"covers/{path.name}")  # JPEG does not compress further
            except FileNotFoundError:
                continue  # removed in the app meanwhile
            count += 1
    return count


def export_csv(conn: sqlite3.Connection, out_path: str) -> int:
    """Write every non-deleted book to ``out_path`` as UTF-8 CSV with a BOM.

    Returns the number of book rows written (header not counted).
    """
    ids = [
        row["id"]
        for row in conn.execute("SELECT id FROM book WHERE deleted_at IS NULL ORDER BY id")
    ]
    with open(out_path, "w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(CSV_COLUMNS)
        for book_id in ids:
            book = db.get_book(conn, book_id)
            writer.writerow(
                [
                    book["id"],
                    book["title"],
                    book["subtitle"],
                    "; ".join(book["authors"]),
                    book["publisher"],
                    book["status"] or "",
                    "yes" if book["loan"] is not None else "no",
                    book["note"],
                ]
            )
    return len(ids)
