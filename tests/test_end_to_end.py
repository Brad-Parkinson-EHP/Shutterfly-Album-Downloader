"""Runs the downloader against a local HTTP server that imitates Shutterfly."""

import builtins
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pytest

import downloader as downloader_module
from downloader import ShutterflyDownloader, TokenUnavailableError, main
from .conftest import make_token

HOSTS = ("https://cmd.thislife.com", "https://io.thislife.com", "https://photos-api3.shutterfly.com")


class FakeShutterfly:
    def __init__(self):
        self.token = make_token(sfly_uid="sfly-uid")
        self.life_uid = "life-uid"
        self.albums = {}  # id -> (name, [moment ids])
        self.photos = {}  # moment id -> (Content-Disposition, body)
        self.truncate = {}  # moment id -> number of responses to cut short
        self.fail_albums = set()
        self.startup_works = True
        self.downloads = []

    def add_album(self, album_id, name, photos):
        self.albums[album_id] = (name, [m for m, _, _ in photos])
        for moment, filename, body in photos:
            self.photos[moment] = (f'attachment; filename="{filename}"', body)

    def api(self, method, params):
        if params[0] != self.token:
            return {"success": False, "message": "Invalid token."}
        if method == "getStartupInfo":
            return {"payload": {"person": {"life_permissions": [{"life": {"uid": self.life_uid}}]}}}
        if method == "album.getAlbums":
            if params[1] != self.life_uid:
                return {"success": False, "message": "Invalid request. Wrong or missing Parameter."}
            stories = [{"story": {"uid": i, "name": n, "visible_moment_count": len(m)}}
                       for i, (n, m) in self.albums.items()]
            return {"success": True, "payload": [stories, [], []]}
        if params[1] in self.fail_albums:
            return {"success": False, "message": "Broken album"}
        moments = "".join("x" * 9 + m.zfill(16) + "y" * 252 for m in self.albums[params[1]][1])
        return {"success": True, "payload": {"moments": moments}}


def make_handler(fake):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, status, headers, body, length=None):
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(length or len(body)))
            self.end_headers()
            self.wfile.write(body)
            self.close_connection = True

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if body["method"] == "getStartupInfo" and not fake.startup_works:
                self.reply(401, {}, b"{}")
                return
            self.reply(200, {"Content-Type": "application/json"},
                       json.dumps({"result": fake.api(body["method"], body["params"])}).encode())

        def do_GET(self):
            query = parse_qs(urlparse(self.path).query)
            moment = query["momentId"][0]
            fake.downloads.append(moment)
            if query["accessToken"][0] != fake.token:
                self.reply(400, {"Content-Type": "application/json"}, b'{"message": "Invalid token."}')
            elif moment not in fake.photos:
                self.reply(404, {}, b"")
            else:
                disposition, body = fake.photos[moment]
                time.sleep(0.01)  # let parallel downloads overlap
                headers = {"Content-Type": "image/jpeg", "Content-Disposition": disposition}
                if fake.truncate.get(moment, 0) > 0:
                    fake.truncate[moment] -= 1
                    self.reply(200, headers, body[: len(body) // 2], length=len(body))
                else:
                    self.reply(200, headers, body)

    return Handler


@pytest.fixture
def fake(monkeypatch, tmp_path):
    fake = FakeShutterfly()
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(fake))
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    real_request = downloader_module.requests.Session.request

    def local_request(self, method, url, **kwargs):
        for host in HOSTS:
            url = url.replace(host, base)
        assert url.startswith(base), "tests must never contact Shutterfly"
        return real_request(self, method, url, **kwargs)

    def no_input(prompt=""):
        raise EOFError

    monkeypatch.setattr(downloader_module.requests.Session, "request", local_request)
    monkeypatch.setattr(downloader_module, "_backoff_sleep", lambda seconds: None)
    monkeypatch.setattr(builtins, "input", no_input)
    monkeypatch.delenv("LIFE_UID", raising=False)
    monkeypatch.delenv("SHUTTERFLY_TOKEN", raising=False)
    monkeypatch.chdir(tmp_path)
    yield fake
    server.shutdown()
    server.server_close()


@pytest.fixture
def make(fake, tmp_output_dir):
    def _make(**kwargs):
        options = {"access_token": fake.token, "output_dir": tmp_output_dir, "rate_limit_delay": 0}
        return ShutterflyDownloader(**(options | kwargs))

    return _make


def saved(root):
    return {str(p.relative_to(root)): p.read_bytes()
            for p in root.rglob("*") if p.is_file() and not p.name.startswith(".")}


@pytest.mark.parametrize("workers", [1, 8, 50])
def test_same_filename_never_overwrites(fake, make, tmp_output_dir, workers):
    bodies = [f"photo {i:03d}".encode() * 500 for i in range(60)]
    fake.add_album("a", "Trip", [(str(i + 1), "IMG.jpg", b) for i, b in enumerate(bodies)])
    assert make(max_parallel_workers=workers).download_all_albums() == (60, 0)
    assert sorted(saved(tmp_output_dir).values()) == sorted(bodies)


def test_truncated_download_is_retried(fake, make, tmp_output_dir):
    fake.add_album("a", "Trip", [("1", "a.jpg", b"x" * 1000)])
    fake.truncate["1"] = 2
    assert make().download_all_albums() == (1, 0)
    assert saved(tmp_output_dir) == {"Trip/a.jpg": b"x" * 1000}


def test_permanently_truncated_download_fails_and_leaves_no_file(fake, make, tmp_output_dir):
    fake.add_album("a", "Trip", [("1", "a.jpg", b"x" * 1000)])
    fake.truncate["1"] = 99
    assert make().download_all_albums() == (0, 1)
    assert saved(tmp_output_dir) == {}
    assert not list(tmp_output_dir.rglob("*.part"))


def test_rerun_only_downloads_missing_or_damaged_photos(fake, make, tmp_output_dir):
    fake.add_album("a", "Trip", [(str(i), "IMG.jpg", b"photo%d" % i) for i in range(1, 6)])
    make().download_all_albums()
    before = saved(tmp_output_dir)
    fake.downloads.clear()

    assert make().download_all_albums() == (5, 0)
    assert fake.downloads == []

    (tmp_output_dir / "Trip" / "IMG_2.jpg").unlink()
    assert make().download_all_albums() == (5, 0)
    assert len(fake.downloads) == 1
    assert saved(tmp_output_dir) == before


def test_adopts_files_from_older_versions(fake, make, tmp_output_dir):
    fake.add_album("a", "Trip", [("1", "a.jpg", b"one"), ("2", "b.jpg", b"two")])
    (tmp_output_dir / "Trip").mkdir()
    (tmp_output_dir / "Trip" / "a.jpg").write_bytes(b"one")
    make().download_all_albums()
    assert saved(tmp_output_dir) == {"Trip/a.jpg": b"one", "Trip/b.jpg": b"two"}


def test_half_written_manifest_line_is_ignored(fake, make, tmp_output_dir):
    fake.add_album("a", "Trip", [("1", "a.jpg", b"one"), ("2", "b.jpg", b"two")])
    make().download_all_albums()
    manifest = tmp_output_dir / downloader_module.MANIFEST_NAME
    manifest.write_text(manifest.read_text()[:-10])
    assert make().download_all_albums() == (2, 0)
    fake.downloads.clear()
    assert make().download_all_albums() == (2, 0)
    assert fake.downloads == []


def test_clashing_and_empty_album_names_get_separate_folders(fake, make, tmp_output_dir):
    names = ["A/B", "AB", "ab", "\U0001F389", "Plain"]
    for i, name in enumerate(names):
        fake.add_album(f"id{i}", name, [(str(i + 1), "a.jpg", name.encode())])
    make().download_all_albums()
    files = saved(tmp_output_dir)
    assert len({path.split("/")[0].casefold() for path in files}) == 5
    assert all("/" in path for path in files)
    assert files["Plain/a.jpg"] == b"Plain"


@pytest.mark.parametrize("workers", [1, 8])
def test_token_expiring_mid_run_prompts_once(fake, make, tmp_output_dir, monkeypatch, workers):
    fake.add_album("a", "Trip", [(str(i), f"{i}.jpg", b"photo%d" % i) for i in range(1, 21)])
    d = make(max_parallel_workers=workers)
    new_token = make_token(7200)
    real_contents = d.get_album_contents
    prompts = []

    def contents_then_expire(album_id):
        contents = real_contents(album_id)
        fake.token = new_token
        return contents

    def give_token(prompt=""):
        prompts.append(prompt)
        return new_token

    monkeypatch.setattr(d, "get_album_contents", contents_then_expire)
    monkeypatch.setattr(builtins, "input", give_token)
    assert d.download_all_albums() == (20, 0)
    assert len(prompts) == 1


def test_locally_expired_token_is_read_from_token_file(fake, make, tmp_path):
    fake.add_album("a", "Trip", [("1", "a.jpg", b"one")])
    (tmp_path / "token.txt").write_text(fake.token)
    assert make(access_token=make_token(-10)).download_all_albums() == (1, 0)


def test_run_stops_when_no_new_token_is_available(fake, make):
    fake.add_album("a", "Trip", [(str(i), f"{i}.jpg", b"x") for i in range(1, 50)])
    d = make(max_parallel_workers=4)
    fake.token = "changed"
    with pytest.raises(TokenUnavailableError):
        d.download_album("a", "Trip")


def test_token_is_never_printed(fake, make, capsys):
    fake.add_album("a", "Trip", [("1", "a.jpg", b"one"), ("404", "b.jpg", b"")])
    del fake.photos["404"]
    assert make(verbose=True).download_all_albums() == (1, 1)
    out = capsys.readouterr().out
    assert "404" in out and "[token]" in out
    assert fake.token not in out
    assert fake.token.split(".")[1] not in out


def test_life_uid_is_discovered(fake, make):
    fake.add_album("a", "Trip", [("1", "a.jpg", b"one")])
    assert make().count_items() == (1, 1)


def test_uid_falls_back_to_token_when_discovery_fails(fake, make):
    fake.startup_works = False
    fake.life_uid = "sfly-uid"
    fake.add_album("a", "Trip", [("1", "a.jpg", b"one")])
    assert make().count_items() == (1, 1)


def test_life_uid_env_var_wins(fake, make, monkeypatch):
    fake.startup_works = False
    monkeypatch.setenv("LIFE_UID", fake.life_uid)
    assert make().count_items() == (0, 0)


def test_failed_album_is_counted_and_others_continue(fake, make, tmp_output_dir):
    fake.add_album("a", "Bad", [("1", "a.jpg", b"one"), ("2", "b.jpg", b"two")])
    fake.add_album("b", "Good", [("3", "c.jpg", b"three")])
    fake.fail_albums.add("a")
    assert make().download_all_albums() == (1, 2)
    assert saved(tmp_output_dir) == {"Good/c.jpg": b"three"}


def test_ignore_albums_in_normal_download(fake, make, tmp_output_dir):
    fake.add_album("a", "Skip", [("1", "a.jpg", b"one")])
    fake.add_album("b", "Keep", [("2", "b.jpg", b"two")])
    make(ignore_albums=["Skip"]).download_all_albums()
    assert saved(tmp_output_dir) == {"Keep/b.jpg": b"two"}


@pytest.mark.parametrize("disposition, expected", [
    ("attachment; filename=\"a.jpg\"; filename*=UTF-8''a.jpg", "a.jpg"),
    ("attachment; filename*=UTF-8''caf%C3%A9.jpg", "caf\u00e9.jpg"),
    ("attachment; filename=\"../../evil.jpg\"", "evil.jpg"),
    ("attachment; filename=\"..\"", "photo_0001_1.jpg"),
    ("attachment", "photo_0001_1.jpg"),
    ("attachment; filename=\"" + "n" * 400 + ".jpg\"", "n" * 200 + ".jpg"),
])
def test_filenames_are_safe(fake, make, tmp_output_dir, disposition, expected):
    fake.add_album("a", "Trip", [("1", "", b"one")])
    fake.photos["1"] = (disposition, b"one")
    make().download_all_albums()
    assert list(saved(tmp_output_dir)) == [f"Trip/{expected}"]


def test_compare_and_fix_incomplete_detect_a_damaged_file(fake, make, tmp_output_dir, capsys):
    fake.add_album("a", "Trip", [("1", "a.jpg", b"one"), ("2", "b.jpg", b"two")])
    make().download_all_albums()
    (tmp_output_dir / "Trip" / "a.jpg").write_bytes(b"")
    capsys.readouterr()
    make().compare_local_vs_server()
    assert "Missing 1" in capsys.readouterr().out

    assert make().redownload_incomplete_albums() == (2, 0)
    capsys.readouterr()
    make().compare_local_vs_server()
    assert "Complete" in capsys.readouterr().out


def test_dedupe_does_not_cause_redownloads(fake, make, tmp_output_dir):
    fake.add_album("a", "Trip", [("1", "a.jpg", b"one"), ("2", "a_1.jpg", b"one")])
    make().download_all_albums()
    assert make().dedupe_all(thorough=True) == 1
    fake.downloads.clear()
    make().download_all_albums()
    assert fake.downloads == []


def test_command_line_exit_codes(fake, tmp_output_dir):
    fake.add_album("a", "Trip", [("1", "a.jpg", b"one"), ("404", "b.jpg", b"")])
    base = ["-o", str(tmp_output_dir), "-r", "0"]
    assert main(["--dedupe", "--thorough", *base]) == 0  # works without a token
    assert main(["--count-only", "-t", fake.token, *base]) == 0
    assert main(["--album", "Missing", "-t", fake.token, *base]) == 1
    del fake.photos["404"]
    assert main(["-t", fake.token, *base]) == 1
    assert main([*base]) == 1  # no token and no terminal


def test_unexpected_album_format_is_an_error(downloader_factory):
    d = downloader_factory()
    for bad in ("x" * 100, "x" * 277):
        with pytest.raises(downloader_module.ShutterflyError):
            d.extract_moment_ids(bad)
