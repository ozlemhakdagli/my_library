import io

import pytest
from openpyxl import Workbook

from library import bulk, db
from library.bulk import BulkError, Row


@pytest.fixture
def conn(tmp_path):
    conn = db.connect(str(tmp_path / "b.db"))
    db.init_schema(conn)
    db.add_book(conn, title="İnce Memed", author_names=["Yaşar Kemal"])
    yield conn
    conn.close()


def _xlsx(*rows):
    book = Workbook()
    for row in rows:
        book.active.append(row)
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def test_xlsx_headers_in_any_order_and_numeric_title():
    rows = bulk.parse_file(_xlsx(["No", "Yazar", "Başlık", "Yayınevi"], [1, "George Orwell", 1984, "Can"]), "a.xlsx")
    assert [(r.title, r.authors, r.publisher) for r in rows] == [("1984", "George Orwell", "Can")]


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "cp1254", "utf-16"])
def test_csv_encodings(encoding):
    data = "Kitap Adı;Yazar\nŞeker Portakalı;José\n".encode(encoding)
    assert bulk.parse_file(data, "a.csv")[0].title == "Şeker Portakalı"


def test_csv_comma_with_quoted_authors():
    data = b'title,authors\n"Good, Bad","A B; C D"\n'
    row = bulk.parse_file(data, "a.csv")[0]
    assert (row.title, row.authors) == ("Good, Bad", "A B; C D")


def test_no_header_keeps_first_line():
    rows = bulk.parse_text("Kürk Mantolu Madonna; Sabahattin Ali; YKY\n\nTutunamayanlar")
    assert [(r.title, r.authors, r.publisher) for r in rows] == [
        ("Kürk Mantolu Madonna", "Sabahattin Ali", "YKY"),
        ("Tutunamayanlar", "", ""),
    ]


def test_book_whose_title_is_a_header_word_is_kept():
    assert bulk.parse_text("Eser; Bir Yazar")[0].title == "Eser"


def test_pasted_excel_cells():
    assert bulk.parse_text("Başlık\tYazar\nA, B\tC")[0].title == "A, B"


@pytest.mark.parametrize("data,name", [(b"PK\x03\x04broken", "a.xlsx"), (b"\xd0\xcf\x11\xe0", "a.xls")])
def test_unreadable_file(data, name):
    with pytest.raises(BulkError) as exc:
        bulk.parse_file(data, name)
    assert exc.value.key == "bulk_err_file"


def test_empty_and_too_long_lists():
    with pytest.raises(BulkError) as exc:
        bulk.parse_text(" \n ")
    assert exc.value.key == "bulk_err_empty"
    with pytest.raises(BulkError) as exc:
        bulk.parse_text("\n".join(f"Kitap {n}" for n in range(bulk.MAX_ROWS + 1)))
    assert exc.value.key == "bulk_err_too_many"


def test_statuses(conn):
    rows = [
        Row(title="INCE MEMED", authors="Kemal, Yaşar"),
        Row(title="İnce Memed", authors="Başka Biri"),
        Row(title="Yeni"),
        Row(title="yeni"),
        Row(authors="Başlıksız"),
    ]
    assert bulk.check_rows(conn, rows) is True
    assert [r.status for r in rows] == ["exists", "new", "new", "repeat", "invalid"]
    assert [r.picked for r in rows[:4]] == [False, True, True, False]


def test_seen_duplicate_stays_ticked_until_its_title_changes(conn):
    row = Row(title="İnce Memed")
    bulk.check_rows(conn, [row])
    row.picked = True
    assert bulk.check_rows(conn, [row]) is False
    assert row.picked
    db.add_book(conn, title="Başka")
    row.title = "Başka"
    assert bulk.check_rows(conn, [row]) is True


def test_symbol_only_titles_are_not_all_equal(conn):
    rows = [Row(title="???"), Row(title="!!!")]
    bulk.check_rows(conn, rows)
    assert [r.status for r in rows] == ["new", "new"]


def test_add_books_is_all_or_nothing(conn):
    with pytest.raises(ValueError):
        db.add_books(conn, [{"title": "Bir", "author_names": ["X"]}, {"title": " "}])
    assert conn.execute("SELECT COUNT(*) FROM book").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM author WHERE name = 'X'").fetchone()[0] == 0


def test_model_reply_is_read_defensively():
    reply = {"books": [{"title": "A", "authors": ["X", "Y"]}, "junk", {"title": 5}, {"title": "B" * 999}]}
    rows = bulk.rows_from_reply(reply)
    assert [(r.title[:1], r.authors, len(r.title)) for r in rows] == [("A", "X; Y", 1), ("B", "", 300)]
    assert bulk.rows_from_reply({"books": None}) == []
    assert bulk.rows_from_reply({"title": "Tek"})[0].title == "Tek"


@pytest.mark.parametrize(
    "item",
    [
        {"title": "Fareler ve İnsanlar *", "subtitle": "Türkçesi: Ayşe Ece"},
        {"title": "Fareler ve İnsanlar", "translator": "Ayşe Ece"},
        {"title": "* Fareler ve İnsanlar", "subtitle": "", "translator": "Çeviren: Ayşe Ece"},
    ],
)
def test_translator_goes_to_the_note_and_marks_are_dropped(item):
    row = bulk.rows_from_reply({"books": [item]})[0]
    assert (row.title, row.subtitle, row.note) == ("Fareler ve İnsanlar", "", "Çeviren: Ayşe Ece")


def test_marks_inside_a_title_and_real_subtitles_are_kept():
    row = bulk.rows_from_reply({"books": [{"title": "M*A*S*H", "subtitle": "Çeviribilime Giriş"}]})[0]
    assert (row.title, row.subtitle, row.note) == ("M*A*S*H", "Çeviribilime Giriş", "")
