import io
import json
import re

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from library import covers, db
from library.config import Settings
from library.web.app import create_app


def _image(fmt="JPEG", size=(900, 1400)):
    out = io.BytesIO()
    Image.new("RGB", size, (160, 40, 40)).save(out, format=fmt)
    return out.getvalue()


@pytest.fixture
def env(tmp_path):
    settings = Settings(
        port=1, db_path=str(tmp_path / "l.db"), default_lang="en",
        backup_dir=str(tmp_path / "backups"), cover_dir=str(tmp_path / "covers"),
    )
    conn = db.connect(settings.db_path)
    db.init_schema(conn)
    db.add_book(conn, title="Known", author_names=["Ann Author"])
    yield settings, conn, tmp_path
    conn.close()


def _client(settings, reply=None, status=200, seen=None):
    def handler(request):
        if seen is not None:
            seen.append(json.loads(request.content))
        return httpx.Response(status, json={"choices": [{"message": {"content": reply}}]})

    app = create_app(settings, llm_transport=httpx.MockTransport(handler))
    return TestClient(app, follow_redirects=False)


def _fields(html):
    """The preview form as a browser would send it."""
    html = html.split('id="bulk-form"')[-1]
    data = {}
    for tag in re.findall(r"<input\b[^>]*>", html):
        attrs = dict(re.findall(r'([\w-]+)="([^"]*)"', tag))
        if attrs["type"] == "checkbox" and " checked" not in tag:
            continue
        data.setdefault(attrs["name"], []).append(attrs.get("value", ""))
    return data


def _titles(conn):
    return [r[0] for r in conn.execute("SELECT title FROM book ORDER BY id")]


def test_list_to_saved_books(env):
    settings, conn, tmp = env
    client = _client(settings)
    page = client.post("/books/bulk/preview", data={"pasted": "Known; Ann Author\nFresh; Bob; Press\nOther"})
    assert page.status_code == 200
    assert "Already added" in page.text
    assert _titles(conn) == ["Known"]
    saved = client.post("/books/bulk/save", data=_fields(page.text))
    assert saved.status_code == 303
    assert saved.headers["location"] == "/books/bulk?added=2"
    assert _titles(conn) == ["Known", "Fresh", "Other"]
    assert db.get_book(conn, 2)["publisher"] == "Press"
    assert len(list((tmp / "backups").iterdir())) == 1
    assert "2 books added" in client.get(saved.headers["location"]).text


def test_saving_twice_does_not_add_twice(env):
    settings, conn, _ = env
    client = _client(settings)
    fields = _fields(client.post("/books/bulk/preview", data={"pasted": "Fresh"}).text)
    assert client.post("/books/bulk/save", data=fields).status_code == 303
    again = client.post("/books/bulk/save", data=fields)
    assert again.status_code == 409
    assert _titles(conn) == ["Known", "Fresh"]


def test_known_book_can_be_added_on_purpose(env):
    settings, conn, _ = env
    client = _client(settings)
    fields = _fields(client.post("/books/bulk/preview", data={"pasted": "Known"}).text)
    assert client.post("/books/bulk/save", data=fields).status_code == 409
    fields["pick." + fields["row"][0]] = ["1"]
    assert client.post("/books/bulk/save", data=fields).status_code == 303
    assert _titles(conn) == ["Known", "Known"]


def test_blank_title_blocks_the_whole_save(env):
    settings, conn, _ = env
    client = _client(settings)
    fields = _fields(client.post("/books/bulk/preview", data={"pasted": "One\nTwo"}).text)
    fields["title." + fields["row"][1]] = [" "]
    assert client.post("/books/bulk/save", data=fields).status_code == 409
    assert _titles(conn) == ["Known"]


def test_thousand_books_fit_in_one_save(env):
    settings, conn, _ = env
    client = _client(settings)
    text = "\n".join(f"Book {n}" for n in range(1000))
    fields = _fields(client.post("/books/bulk/preview", data={"pasted": text}).text)
    assert client.post("/books/bulk/save", data=fields).status_code == 303
    assert len(_titles(conn)) == 1001


def test_unreadable_list_shows_an_error(env):
    client = _client(env[0])
    page = client.post("/books/bulk/preview", files={"list_file": ("a.xlsx", b"PKx")})
    assert page.status_code == 400
    assert "could not be read" in page.text


@pytest.mark.parametrize("fmt", ["JPEG", "HEIF"])
def test_photo_becomes_a_row_and_its_cover(env, fmt):
    settings, conn, tmp = env
    seen = []
    client = _client(settings, '```json\n{"books":[{"title":"<Photo>","authors":"Ann B"}]}\n```', seen=seen)
    part = client.post("/books/bulk/photo", files={"photo": ("x", _image(fmt))})
    assert part.status_code == 200
    assert "&lt;Photo&gt;" in part.text
    url = seen[0]["messages"][1]["content"][1]["image_url"]["url"]
    assert url.startswith("data:image/jpeg;base64,")
    assert _titles(conn) == ["Known"]
    fields = _fields(part.text)
    fields["title." + fields["row"][0]] = ["Photo"]
    assert client.post("/books/bulk/save", data=fields).status_code == 303
    assert (tmp / "covers" / "2.jpg").is_file()
    assert client.get("/covers/2").status_code == 200


def test_unread_photo_gives_a_blank_row_and_down_server_gives_503(env):
    files = {"photo": ("x.jpg", _image())}
    blank = _client(env[0], "no idea").post("/books/bulk/photo", files=files)
    assert blank.status_code == 200
    assert "Check the title" in blank.text
    assert _client(env[0], "x", status=500).post("/books/bulk/photo", files=files).status_code == 503
    bad = _client(env[0], "x").post("/books/bulk/photo", files={"photo": ("x.jpg", b"no")})
    assert bad.status_code == 400


def test_failed_cover_rolls_back_books_and_files(env, monkeypatch):
    settings, conn, tmp = env
    client = _client(settings, '{"books":[{"title":"A"}]}')
    fields = _fields(client.post("/books/bulk/photo", files={"photo": ("x", _image())}).text)

    def fail(photo, book_id, cover_dir):
        raise OSError("disk full")

    monkeypatch.setattr(covers, "save_cover", fail)
    with pytest.raises(OSError):
        client.post("/books/bulk/save", data=fields)
    assert _titles(conn) == ["Known"]


def test_single_add_warns_and_keeps_the_photo(env):
    settings, conn, tmp = env
    client = _client(settings)
    page = client.post("/books/new", data={"title": "known"}, files={"cover": ("x.heic", _image("HEIF"))})
    assert page.status_code == 409
    assert 'href="/books/1"' in page.text
    assert _titles(conn) == ["Known"]
    kept = re.search(r'name="cover_data" value="([^"]+)"', page.text).group(1)
    ok = re.search(r'name="duplicate_ok" value="([^"]+)"', page.text).group(1)
    done = client.post("/books/new", data={"title": "known", "cover_data": kept, "duplicate_ok": ok})
    assert done.status_code == 303
    assert (tmp / "covers" / "2.jpg").is_file()


def test_save_and_add_another(env):
    client = _client(env[0])
    done = client.post("/books/new", data={"title": "Next", "after": "new"})
    assert done.headers["location"] == "/books/new?added=2"
    assert 'href="/books/2"' in client.get("/books/new?added=2").text


def test_pages_link_to_bulk_add(env):
    client = _client(env[0])
    assert 'href="/books/bulk"' in client.get("/").text
    assert "Toplu ekle" in client.get("/books/bulk?lang=tr").text


def test_fill_from_photo_uses_the_model(env, monkeypatch):
    settings, conn, _ = env
    monkeypatch.setattr("library.ocr.ocr_text", lambda *a: pytest.fail("Tesseract was used"))
    client = _client(settings, '{"books":[{"title":"Model Title","authors":"Ann B","publisher":"Press"}]}')
    page = client.post("/books/ocr", data={"note": "mine"}, files={"cover": ("x", _image("HEIF"))})
    assert page.status_code == 200
    for value in ("Model Title", "Ann B", "Press"):
        assert f'value="{value}"' in page.text
    assert "mine" in page.text
    assert _titles(conn) == ["Known"]


def test_fill_from_photo_says_when_the_model_is_down(env, monkeypatch):
    monkeypatch.setattr("library.ocr.ocr_text", lambda *a: "Simple Title\nANN AUTHOR")
    page = _client(env[0], "x", status=500).post("/books/ocr", files={"cover": ("x", _image())})
    assert "Simple Title" in page.text
    assert "simpler reader" in page.text


def test_fill_from_photo_does_not_replace_a_typed_note(env):
    client = _client(env[0], '{"books":[{"title":"T","translator":"Ayşe Ece"}]}')
    files = {"cover": ("x", _image())}
    assert "Çeviren: Ayşe Ece" in client.post("/books/ocr", files=files).text
    page = client.post("/books/ocr", data={"note": "mine"}, files=files)
    assert "mine" in page.text and "Ayşe Ece" not in page.text
