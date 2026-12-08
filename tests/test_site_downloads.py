"""The download engine driven by the rebuilt site, end to end, against
a fake site and a fake CDN"""
import hashlib
import json
import os
import threading
import time

import pytest

from humblebundle_downloader.download_library import DownloadLibrary
from humblebundle_downloader.events import Listener
from humblebundle_downloader.humble_site import NotSignedIn
from humblebundle_downloader.web import _looks_like_cookie_header

from .logged import in_log_file_only, on_screen
from .test_humble_site import (
    FakeSite,
    bundle_page,
    download,
    entitlement,
    entry,
)

LAST_MODIFIED = "Thu, 08 Oct 2026 16:35:42 GMT"

BODIES = {
    "one.pdf": b"the first book, " * 40,
    "one.epub": b"the first book as an epub " * 10,
    "two.pdf": b"the second book " * 25,
    "game.exe": b"MZ a game " * 60,
}


def real_struct(name, body=None, kind="PDF"):
    body = BODIES[name] if body is None else body
    return {
        "name": kind,
        "fileSize": len(body),
        "md5": hashlib.md5(body).hexdigest(),
        "sha1": hashlib.sha1(body).hexdigest(),
        "url": {"web": name, "bittorrent": "t"},
    }


class CdnResponse:
    def __init__(self, body, status_code=200, url="", headers=None, streamed=None):
        self.status_code = status_code
        self._streamed = streamed
        self._name = url.split("?")[0].rsplit("/", 1)[-1]
        self._body = body
        self.url = url
        self.headers = {"Content-Length": str(len(body)), "Last-Modified": LAST_MODIFIED}
        self.headers.update(headers or {})
        self.connection = self
        self.closed = False

    def iter_content(self, chunk_size=4096):
        if self._streamed is not None:
            self._streamed.append(self._name)
        for i in range(0, len(self._body), chunk_size):
            yield self._body[i:i + chunk_size]

    def close(self):
        self.closed = True


class FakeHumble(FakeSite):
    """The fake site plus a CDN behind it.

    Tokens are numbered by signing call; any in `revoked` are refused
    with a 403, the way an expired or tampered url is
    """

    def __init__(self, entries, pages, bodies=None, sign_reply=None):
        self.sign_calls = []
        self.revoked = set()
        self.cdn_gets = []
        # Names of files whose body was actually read
        self.streamed = []
        self.bodies = dict(BODIES if bodies is None else bodies)
        self._lock = threading.Lock()
        self._sign_reply = sign_reply
        FakeSite.__init__(self, entries, pages, signer=self._sign)

    def _sign(self, ids):
        with self._lock:
            self.sign_calls.append(list(ids))
            token = len(self.sign_calls)
        if self._sign_reply is not None:
            return self._sign_reply(ids)
        urls = {}
        for path, text in self.pages.items():
            if not path.startswith("/home/library/") or "/content/" in path:
                continue
            for ent_id in ids:
                if f'"id": "{ent_id}"' not in text:
                    continue
                # Every file of the entitlement, as the site does
                for line in text.splitlines():
                    if ent_id not in line:
                        continue
                    for name in self.bodies:
                        if f'"web": "{name}"' in line:
                            urls.setdefault("m", {}).setdefault("k-" + name, {})[name] = (
                                f"https://cdn.example/{name}?t={token}"
                            )
        return {"ok": True, "data": {"signedUrls": urls, "expiresAt": "2030-01-01T00:00:00Z"}}

    def get(self, url, headers=None, stream=False, **kwargs):
        if not url.startswith("https://cdn.example/"):
            return FakeSite.get(self, url, headers=headers, **kwargs)
        name, _, token = url[len("https://cdn.example/"):].partition("?t=")
        with self._lock:
            self.cdn_gets.append((name, token, dict(headers or {})))
        if int(token) in self.revoked:
            return CdnResponse(b"", 403, url)
        if name in getattr(self, "missing", ()):
            return CdnResponse(b"", 404, url)
        body = self.bodies[name]
        start = 0
        changed = getattr(self, "last_modified", LAST_MODIFIED)
        if (headers and headers.get("If-Range") and headers["If-Range"] != changed
                and not getattr(self, "ignores_if_range", False)):
            # Not the file the caller started on: all of the new one
            return CdnResponse(body, 200, url, {"Last-Modified": changed},
                               streamed=self.streamed)
        if headers and headers.get("Range"):
            start = int(headers["Range"].split("=")[1].rstrip("-"))
            return CdnResponse(body[start:], 206, url, {
                "Content-Range": f"bytes {start}-{len(body) - 1}/{len(body)}",
                "Last-Modified": changed},
                streamed=self.streamed)
        return CdnResponse(body, 200, url, {"Last-Modified": changed}, streamed=self.streamed)

    def head(self, url, **kwargs):
        return self.get(url, **kwargs)


def two_bundles():
    entries = [
        entry("e1", "b1", "Book One", "Bundle One"),
        entry("e2", "b1", "Book Two", "Bundle One"),
        entry("e3", "b2", "Game", "Bundle Two"),
    ]
    pages = {
        "/home/library/b1": bundle_page(
            "b1", "Bundle One",
            entitlement("e1", "Book One", download("k-one", "ebook",
                        real_struct("one.pdf"), real_struct("one.epub", kind="EPUB"))),
            entitlement("e2", "Book Two", download("k-two", "ebook", real_struct("two.pdf"))),
        ),
        "/home/library/b2": bundle_page(
            "b2", "Bundle Two",
            entitlement("e3", "Game", download("k-game", "windows", real_struct("game.exe"))),
        ),
    }
    return entries, pages


def library(tmp_path, fake, **kwargs):
    kwargs.setdefault("retries", 0)
    dl = DownloadLibrary(str(tmp_path / "lib"), **kwargs)
    dl.session = fake
    dl._new_session = lambda: fake
    return dl


def files_under(root):
    return sorted(
        str(p.relative_to(root)) for p in root.rglob("*")
        if p.is_file() and p.name != ".cache.json"
    )


def cache_of(tmp_path):
    return json.loads((tmp_path / "lib" / ".cache.json").read_text())


@pytest.mark.parametrize("jobs", [1, 3])
def test_whole_library_downloads(tmp_path, jobs):
    fake = FakeHumble(*two_bundles())
    library(tmp_path, fake, jobs=jobs).start()

    root = tmp_path / "lib"
    assert files_under(root) == [
        "Bundle One/Book One/one.epub",
        "Bundle One/Book One/one.pdf",
        "Bundle One/Book Two/two.pdf",
        "Bundle Two/Game/game.exe",
    ]
    for path in root.rglob("*"):
        if path.is_file() and path.name in BODIES:
            assert path.read_bytes() == BODIES[path.name]
    assert set(cache_of(tmp_path)) == {
        "b1:one.pdf", "b1:one.epub", "b1:two.pdf", "b2:game.exe",
    }
    # One signing per item, not per file
    assert sorted(i for call in fake.sign_calls for i in call) == ["e1", "e2", "e3"]


def test_checksums_from_the_site_are_verified(tmp_path):
    entries, pages = two_bundles()
    fake = FakeHumble(entries, pages, bodies=dict(BODIES, **{"two.pdf": b"x" * len(BODIES["two.pdf"])}))
    library(tmp_path, fake, jobs=1).start()
    root = tmp_path / "lib"
    assert "Bundle One/Book Two/two.pdf" not in files_under(root)
    assert "b1:two.pdf" not in cache_of(tmp_path)
    assert "b1:one.pdf" in cache_of(tmp_path)


def test_a_second_run_downloads_nothing(tmp_path):
    fake = FakeHumble(*two_bundles())
    library(tmp_path, fake, jobs=2).start()
    before = len(fake.cdn_gets)
    signs = len(fake.sign_calls)
    library(tmp_path, fake, jobs=2).start()
    assert len(fake.cdn_gets) == before
    assert len(fake.sign_calls) == signs


def test_dry_run_signs_nothing_and_sizes_everything(tmp_path):
    fake = FakeHumble(*two_bundles())
    dl = library(tmp_path, fake, dry_run=True)
    dl.start()
    assert fake.sign_calls == []
    assert fake.cdn_gets == []
    assert sum(p["file_size"] for p in dl.pending_downloads) == sum(len(b) for b in BODIES.values())
    assert all("t=" not in p["url"] for p in dl.pending_downloads)


def test_dry_run_print_urls_signs_them(tmp_path, capsys):
    fake = FakeHumble(*two_bundles())
    library(tmp_path, fake, dry_run=True, print_urls=True).start()
    printed = capsys.readouterr().out.split()
    assert sorted(u.split("?")[0].rsplit("/", 1)[1] for u in printed) == sorted(BODIES)
    assert all(u.startswith("https://cdn.example/") for u in printed)


def test_filters_still_apply(tmp_path):
    fake = FakeHumble(*two_bundles())
    library(tmp_path, fake, platform_include=["ebook"], prefer_format=["epub", "pdf"]).start()
    assert files_under(tmp_path / "lib") == [
        "Bundle One/Book One/one.epub",
        "Bundle One/Book Two/two.pdf",
    ]
    # Nothing was signed for the game the filter left out
    assert "e3" not in [i for call in fake.sign_calls for i in call]


def test_keys_limit_the_run_to_some_bundles(tmp_path):
    fake = FakeHumble(*two_bundles())
    library(tmp_path, fake, purchase_keys=["b2", "b2"]).start()
    assert files_under(tmp_path / "lib") == ["Bundle Two/Game/game.exe"]


def test_a_refused_url_is_signed_again(tmp_path):
    fake = FakeHumble(*two_bundles())
    fake.revoked = {1}
    library(tmp_path, fake, jobs=1, purchase_keys=["b2"]).start()
    assert files_under(tmp_path / "lib") == ["Bundle Two/Game/game.exe"]
    assert [t for _, t, _ in fake.cdn_gets] == ["1", "2"]


def test_a_url_refused_twice_is_a_failed_file_not_a_crash(tmp_path):
    fake = FakeHumble(*two_bundles())
    fake.revoked = {1, 2, 3, 4, 5, 6, 7, 8}
    library(tmp_path, fake, jobs=1, purchase_keys=["b2"]).start()
    assert files_under(tmp_path / "lib") == []


def test_signed_out_mid_run_stops_the_run(tmp_path):
    fake = FakeHumble(*two_bundles(), sign_reply=lambda ids: {"ok": False, "code": "not_authenticated"})
    with pytest.raises(NotSignedIn):
        library(tmp_path, fake, jobs=2).start()
    assert files_under(tmp_path / "lib") == []
    # It noticed straight away rather than trying every file
    assert len(fake.sign_calls) <= 3


def test_signed_out_from_the_start_is_reported(tmp_path):
    fake = FakeHumble(*two_bundles())
    fake.signed_out = True
    with pytest.raises(NotSignedIn):
        library(tmp_path, fake).start()


def test_files_already_on_disk_are_adopted_not_downloaded(tmp_path):
    fake = FakeHumble(*two_bundles())
    have = tmp_path / "lib" / "Bundle One" / "Book One" / "one.pdf"
    have.parent.mkdir(parents=True)
    have.write_bytes(BODIES["one.pdf"])
    wrong = tmp_path / "lib" / "Bundle One" / "Book Two" / "two.pdf"
    wrong.parent.mkdir(parents=True)
    wrong.write_bytes(b"short")

    dl = library(tmp_path, fake, jobs=1)
    dl.start()

    fetched = [name for name, _, _ in fake.cdn_gets]
    assert "one.pdf" not in fetched
    assert "two.pdf" in fetched
    assert wrong.read_bytes() == BODIES["two.pdf"]
    assert cache_of(tmp_path)["b1:one.pdf"] == {"adopted": True, "path": "Bundle One/Book One/one.pdf"}
    assert dl.adopted_count == 1


def test_dry_run_counts_adoptable_files_but_writes_nothing(tmp_path):
    fake = FakeHumble(*two_bundles())
    have = tmp_path / "lib" / "Bundle Two" / "Game" / "game.exe"
    have.parent.mkdir(parents=True)
    have.write_bytes(BODIES["game.exe"])
    dl = library(tmp_path, fake, dry_run=True)
    dl.start()
    assert dl.adopted_count == 1
    assert "game.exe" not in [p["local_file"].rsplit("/", 1)[1] for p in dl.pending_downloads]
    assert not (tmp_path / "lib" / ".cache.json").exists()


def test_update_takes_an_adopted_file_as_its_baseline(tmp_path):
    fake = FakeHumble(*two_bundles())
    have = tmp_path / "lib" / "Bundle Two" / "Game" / "game.exe"
    have.parent.mkdir(parents=True)
    have.write_bytes(BODIES["game.exe"])
    library(tmp_path, fake, purchase_keys=["b2"]).start()
    assert cache_of(tmp_path)["b2:game.exe"] == {"adopted": True, "path": "Bundle Two/Game/game.exe"}

    library(tmp_path, fake, purchase_keys=["b2"], update=True).start()
    entry_now = cache_of(tmp_path)["b2:game.exe"]
    assert entry_now["url_last_modified"] == LAST_MODIFIED
    # Only the headers were looked at: the body was never fetched
    assert fake.streamed == []
    # Nothing renamed or rewritten
    assert files_under(tmp_path / "lib") == ["Bundle Two/Game/game.exe"]

    # And a later update compares like for like, so skips it quietly
    gets = len(fake.cdn_gets)
    library(tmp_path, fake, purchase_keys=["b2"], update=True).start()
    assert files_under(tmp_path / "lib") == ["Bundle Two/Game/game.exe"]
    assert len(fake.cdn_gets) == gets + 1
    assert fake.streamed == []


def with_vault(fake):
    from .test_humble_site import vault_item, vault_page

    fake.bodies["vaultgame.zip"] = b"a game from the vault " * 30
    fake.pages["vault"] = vault_page(vault_item(
        "u1", "vaultgame", "Vault Game",
        download("vaultgame_win", "windows", real_struct("vaultgame.zip", body=fake.bodies["vaultgame.zip"])),
    ))
    fake.vault_signer = lambda ids: {"ok": True, "data": {"signedUrls": {ids[0]: {
        "vaultgame_win": {"vaultgame.zip": "https://cdn.example/vaultgame.zip?t=9"}}},
        "expiresAt": "2030-01-01T00:00:00Z"}}
    return fake


def test_vault_downloads_alongside_the_library(tmp_path):
    fake = with_vault(FakeHumble(*two_bundles()))
    library(tmp_path, fake, jobs=2, vault=True).start()
    got = files_under(tmp_path / "lib")
    assert "Humble Vault/Vault Game/vaultgame.zip" in got
    assert "Bundle Two/Game/game.exe" in got
    assert "vault:vaultgame.zip" in cache_of(tmp_path)


def test_trove_now_means_only_the_vault(tmp_path):
    fake = with_vault(FakeHumble(*two_bundles()))
    library(tmp_path, fake, jobs=1, trove=True).start()
    assert files_under(tmp_path / "lib") == ["Humble Vault/Vault Game/vaultgame.zip"]
    assert not [p for p, _ in fake.posts if p == "/home/library" and _ == fake.list_id]


def test_without_vault_the_vault_is_left_alone(tmp_path):
    fake = with_vault(FakeHumble(*two_bundles()))
    library(tmp_path, fake, jobs=1).start()
    assert not any(p.startswith("Humble Vault") for p in files_under(tmp_path / "lib"))


@pytest.mark.parametrize("value,header", [
    ("_simpleauth_sess=eyJabc", True),
    ("a=b; c=d", True),
    ("eyJhbGciOiJIUzI1NiJ9abc==", False),
    ("eyJhbGciOiJIUzI1NiJ9abc=", False),
    ('"eyJhbGc|1234|abcd"', False),
    ("", False),
])
def test_cookie_header_or_bare_value(value, header):
    assert _looks_like_cookie_header(value) is header


def _jar(dl):
    return {(c.name, c.value, c.domain) for c in dl.session.cookies}


def test_a_bare_session_value_still_becomes_simpleauth(tmp_path):
    dl = DownloadLibrary(str(tmp_path), cookie_auth="abc==")
    assert _jar(dl) == {("_simpleauth_sess", "abc==", "www.humblebundle.com")}
    assert "cookie" not in {k.lower() for k in dl.session.headers}


def test_a_cookie_header_goes_into_the_jar(tmp_path):
    dl = DownloadLibrary(str(tmp_path), cookie_auth=" session=xyz; other=1=2 ;")
    assert _jar(dl) == {
        ("session", "xyz", "www.humblebundle.com"),
        ("other", "1=2", "www.humblebundle.com"),
    }
    assert "cookie" not in {k.lower() for k in dl.session.headers}


def test_an_old_style_raw_cookie_file_goes_into_the_jar(tmp_path):
    raw = tmp_path / "cookie.txt"
    raw.write_text("_simpleauth_sess=abc; other=1\n")
    dl = DownloadLibrary(str(tmp_path / "lib"), cookie_path=str(raw))
    assert ("_simpleauth_sess", "abc", "www.humblebundle.com") in _jar(dl)


class RedirectOnce:
    """A real requests transport: the first fetch of a page is answered
    with a 307 to the same page plus ?_rsc=, as Next.js now does, and the
    second is only served the library if the session cookie came along"""

    def __init__(self):
        self.seen = []

    def send(self, request, **kwargs):
        import requests

        self.seen.append((request.url, request.headers.get("Cookie")))
        response = requests.Response()
        response.request = request
        response.url = request.url
        if "_rsc=" not in request.url:
            response.status_code = 307
            response.headers["Location"] = request.url + "?_rsc=abc"
            response._content = b""
        else:
            signed_in = "ory_session_x=y" in (request.headers.get("Cookie") or "")
            response.status_code = 200
            response._content = (
                b'1:{"userLibraryItem":{"entitlements":{"downloads":[{"id":"e1",'
                b'"title":"Book","type":"download_drm_free","downloads":[{"key":'
                b'"k","platform":"ebook","downloadStruct":[{"name":"PDF",'
                b'"fileSize":1,"url":{"web":"b.pdf"}}]}]}]}}}\n'
                if signed_in else b'1:{"signedOut":true}\n'
            )
        return response

    def close(self):
        pass


def test_cookies_survive_the_rsc_redirect(tmp_path):
    from humblebundle_downloader.humble_site import HumbleSite

    dl = DownloadLibrary(str(tmp_path), cookie_auth="ory_session_x=y; other=1")
    transport = RedirectOnce()
    dl.session.mount("https://", transport)
    files = HumbleSite(dl.session).page_files("/home/library/b1")
    assert list(files) == ["e1"]
    assert [bool(cookie) for _, cookie in transport.seen] == [True, True]


def test_cookies_are_not_sent_to_the_download_cdn(tmp_path):
    dl = DownloadLibrary(str(tmp_path), cookie_auth="ory_session_x=y")
    transport = RedirectOnce()
    dl.session.mount("https://", transport)
    dl.session.get("https://cdn.humble.com/humblebundle/b.pdf?_rsc=1&t=tok")
    assert transport.seen[-1][1] is None


def test_a_cookie_file_keeps_session_cookies(tmp_path):
    """Exported session cookies have no expiry, or 0, and are HttpOnly"""
    cookies = tmp_path / "cookies.txt"
    cookies.write_text(
        "# Netscape HTTP Cookie File\n"
        "#HttpOnly_.humblebundle.com\tTRUE\t/\tTRUE\t0\tsession_zero\tA\n"
        ".humblebundle.com\tTRUE\t/\tTRUE\t\tsession_blank\tB\n"
        "www.humblebundle.com\tFALSE\t/\tTRUE\t4102444800\tlong_lived\tC\n"
    )
    dl = DownloadLibrary(str(tmp_path / "lib"), cookie_path=str(cookies))
    assert sorted(c.name for c in dl.session.cookies) == [
        "long_lived", "session_blank", "session_zero",
    ]


###
# Humble's listing out of date
###
NEWER = b"a newer edition of the second book, rescanned " * 40


def test_a_newer_file_than_the_listing_is_kept_not_retried(tmp_path, caplog):
    entries, pages = two_bundles()
    fake = FakeHumble(entries, pages, bodies=dict(BODIES, **{"two.pdf": NEWER}))
    dl = library(tmp_path, fake, jobs=1, purchase_keys=["b1"])
    dl.start()

    saved = tmp_path / "lib" / "Bundle One" / "Book Two" / "two.pdf"
    assert saved.read_bytes() == NEWER
    assert [n for n, _, _ in fake.cdn_gets].count("two.pdf") == 1
    entry = cache_of(tmp_path)["b1:two.pdf"]
    assert entry["sha1"] == hashlib.sha1(NEWER).hexdigest()
    assert dl.stale_listings == 1
    assert "not the version Humble lists" in caplog.text
    assert "1 file was a different version" in caplog.text


def test_a_damaged_file_at_the_listed_size_is_still_rejected(tmp_path):
    entries, pages = two_bundles()
    damaged = b"z" * len(BODIES["two.pdf"])
    fake = FakeHumble(entries, pages, bodies=dict(BODIES, **{"two.pdf": damaged}))
    dl = library(tmp_path, fake, jobs=1, purchase_keys=["b1"], retries=1)
    dl.start()
    assert not (tmp_path / "lib" / "Bundle One" / "Book Two" / "two.pdf").exists()
    assert dl.stale_listings == 0


def test_a_newer_edition_already_on_disk_is_adopted_after_one_head(tmp_path):
    entries, pages = two_bundles()
    fake = FakeHumble(entries, pages, bodies=dict(BODIES, **{"two.pdf": NEWER}))
    have = tmp_path / "lib" / "Bundle One" / "Book Two" / "two.pdf"
    have.parent.mkdir(parents=True)
    have.write_bytes(NEWER)

    dl = library(tmp_path, fake, jobs=1, purchase_keys=["b1"])
    dl.start()
    assert "two.pdf" not in fake.streamed
    assert cache_of(tmp_path)["b1:two.pdf"] == {"adopted": True, "path": "Bundle One/Book Two/two.pdf"}
    assert dl.adopted_count == 1


def test_a_file_on_disk_matching_neither_is_downloaded_again(tmp_path):
    entries, pages = two_bundles()
    fake = FakeHumble(entries, pages, bodies=dict(BODIES, **{"two.pdf": NEWER}))
    have = tmp_path / "lib" / "Bundle One" / "Book Two" / "two.pdf"
    have.parent.mkdir(parents=True)
    have.write_bytes(b"half a file")
    library(tmp_path, fake, jobs=1, purchase_keys=["b1"]).start()
    assert have.read_bytes() == NEWER


###
# --print-checksums
###
def test_print_checksums_lists_what_humble_expects(tmp_path, capsys):
    fake = FakeHumble(*two_bundles())
    library(tmp_path, fake, dry_run=True, print_checksums=True).start()
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("# sha1 as Humble lists them")
    listed = dict(line.split("  ", 1)[::-1] for line in lines[1:])
    assert listed == {
        os.path.join("Bundle One", "Book One", "one.pdf"): hashlib.sha1(BODIES["one.pdf"]).hexdigest(),
        os.path.join("Bundle One", "Book One", "one.epub"): hashlib.sha1(BODIES["one.epub"]).hexdigest(),
        os.path.join("Bundle One", "Book Two", "two.pdf"): hashlib.sha1(BODIES["two.pdf"]).hexdigest(),
        os.path.join("Bundle Two", "Game", "game.exe"): hashlib.sha1(BODIES["game.exe"]).hexdigest(),
    }


def test_printed_checksums_verify_the_downloaded_files(tmp_path, capsys):
    import subprocess

    fake = FakeHumble(*two_bundles())
    library(tmp_path, fake, jobs=2, print_checksums=True).start()
    listing = tmp_path / "SHA1SUMS"
    listing.write_text(capsys.readouterr().out)
    tool = ["shasum", "-c"] if subprocess.call(["which", "shasum"], stdout=subprocess.DEVNULL) == 0 else ["sha1sum", "-c"]
    result = subprocess.run(tool + [str(listing)], cwd=tmp_path / "lib", capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.count(": OK") == 4


def test_a_file_without_a_listed_sha1_says_so(tmp_path, capsys):
    entries, pages = two_bundles()
    pages["/home/library/b2"] = pages["/home/library/b2"].replace(
        '"sha1": "' + hashlib.sha1(BODIES["game.exe"]).hexdigest() + '"', '"sha1": null'
    )
    fake = FakeHumble(entries, pages)
    library(tmp_path, fake, dry_run=True, print_checksums=True, purchase_keys=["b2"]).start()
    out = capsys.readouterr().out
    assert "# no sha1 listed: " + os.path.join("Bundle Two", "Game", "game.exe") in out


def test_files_finished_before_a_run_fails_are_still_saved_to_the_cache(tmp_path):
    entries, pages = two_bundles()
    holder = {}

    def sign(ids):
        if "e3" in ids:
            return {"ok": False, "code": "not_authenticated"}
        return FakeHumble._sign(holder["fake"], ids)

    fake = FakeHumble(entries, pages)
    holder["fake"] = fake
    fake._sign_reply = None
    fake.signer = sign
    with pytest.raises(NotSignedIn):
        library(tmp_path, fake, jobs=1).start()
    saved = cache_of(tmp_path)
    assert {"b1:one.pdf", "b1:one.epub", "b1:two.pdf"} <= set(saved)
    assert "b2:game.exe" not in saved



###
# failed files
###
def test_a_file_the_server_does_not_have_is_a_named_failure(tmp_path, caplog):
    fake = FakeHumble(*two_bundles())
    fake.missing = {"one.epub"}
    dl = library(tmp_path, fake, jobs=2)
    dl.start()
    assert [(os.path.basename(p), why) for p, why in dl.failed_files] == [
        ("one.epub", "the server answered http 404")
    ]
    assert "1 file could not be downloaded" in caplog.text
    assert os.path.join("Bundle One", "Book One", "one.epub") in caplog.text
    assert "b1:one.epub" not in cache_of(tmp_path)
    assert "b1:one.pdf" in cache_of(tmp_path)


def test_a_damaged_file_is_a_named_failure(tmp_path):
    entries, pages = two_bundles()
    damaged = b"z" * len(BODIES["two.pdf"])
    fake = FakeHumble(entries, pages, bodies=dict(BODIES, **{"two.pdf": damaged}))
    dl = library(tmp_path, fake, jobs=1, retries=0)
    dl.start()
    assert len(dl.failed_files) == 1
    path, why = dl.failed_files[0]
    assert path.endswith("two.pdf") and "sha1" in why


def test_a_clean_run_has_no_failures(tmp_path):
    dl = library(tmp_path, FakeHumble(*two_bundles()), jobs=3)
    dl.start()
    assert dl.failed_files == []


def test_files_not_reached_because_the_run_stopped_are_not_failures(tmp_path):
    dl = DownloadLibrary(str(tmp_path))
    dl._stop.set()
    dl._record_failure("/x/y.pdf", "whatever")
    assert dl.failed_files == []


@pytest.mark.parametrize("failed,code", [([], None), ([("a.pdf", "http 404")], 1)])
def test_the_cli_exits_non_zero_only_when_something_failed(monkeypatch, failed, code):
    from humblebundle_downloader import cli as cli_module

    def start(self):
        self.failed_files = list(failed)

    monkeypatch.setattr(DownloadLibrary, "start", start)
    monkeypatch.setattr(cli_module.sys, "argv", ["hbd", "-s", "x", "-l", "lib"])
    if code is None:
        assert cli_module.cli() is None
    else:
        with pytest.raises(SystemExit) as stopped:
            cli_module.cli()
        assert stopped.value.code == code



###
# carrying on from an earlier run
###
BIG = bytes(range(256)) * 200          # 51,200 bytes: a dozen chunks


def one_big_file(body=BIG):
    entries = [entry("g1", "bg", "Big Game", "Big Bundle")]
    pages = {"/home/library/bg": bundle_page(
        "bg", "Big Bundle",
        entitlement("g1", "Big Game", download("k-big.zip", "windows", real_struct("big.zip", body=body))),
    )}
    return entries, pages


class StopAfter:
    """Has the CDN ask the run to stop after so many chunks of a file"""

    def __init__(self, fake, chunks):
        self.fake, self.chunks, self.dl = fake, chunks, None
        original = CdnResponse.iter_content
        hook = self

        def iter_content(response, chunk_size=4096):
            for n, chunk in enumerate(original(response, chunk_size)):
                if hook.dl is not None and n == hook.chunks:
                    hook.dl._stop.set()
                yield chunk

        self.patch = iter_content


def stopped_part_way(tmp_path, monkeypatch, chunks=4, body=BIG):
    # Stopped after a count of 4 KiB chunks, smaller than real ones
    monkeypatch.setattr("humblebundle_downloader.transfer.CHUNK_SIZE", 4096)
    fake = FakeHumble(*one_big_file(body), bodies={"big.zip": body})
    stopper = StopAfter(fake, chunks)
    monkeypatch.setattr(CdnResponse, "iter_content", stopper.patch)
    dl = library(tmp_path, fake, jobs=1)
    stopper.dl = dl
    with pytest.raises(SystemExit) as stopped:
        dl.start()
    assert stopped.value.code == 130
    monkeypatch.undo()
    return fake


def test_a_stopped_transfer_keeps_its_part_file_and_note(tmp_path, monkeypatch, caplog):
    stopped_part_way(tmp_path, monkeypatch)
    assert "the next run carries on from there" in caplog.text
    folder = tmp_path / "lib" / "Big Bundle" / "Big Game"
    part = folder / "big.zip.part"
    assert part.exists() and 0 < part.stat().st_size < len(BIG)
    assert json.loads((folder / "big.zip.part.json").read_text()) == {"validator": LAST_MODIFIED, "total": len(BIG)}
    assert not (folder / "big.zip").exists()


def test_the_next_run_carries_on_where_it_stopped(tmp_path, monkeypatch):
    stopped_part_way(tmp_path, monkeypatch)
    folder = tmp_path / "lib" / "Big Bundle" / "Big Game"
    held = (folder / "big.zip.part").stat().st_size

    fake = FakeHumble(*one_big_file(), bodies={"big.zip": BIG})
    library(tmp_path, fake, jobs=1).start()

    assert (folder / "big.zip").read_bytes() == BIG
    assert not (folder / "big.zip.part").exists()
    assert not (folder / "big.zip.part.json").exists()
    # One request for the rest, not a second go from the top
    assert len(fake.cdn_gets) == 1
    name, _, headers = fake.cdn_gets[0]
    assert headers.get("Range") == f"bytes={held}-"
    assert headers.get("If-Range") == LAST_MODIFIED
    # And the checksum, over earlier bytes and new, matched the listing
    assert cache_of(tmp_path)["bg:big.zip"]["sha1"] == hashlib.sha1(BIG).hexdigest()


def test_a_file_changed_since_starts_again_from_the_top(tmp_path, monkeypatch):
    stopped_part_way(tmp_path, monkeypatch)
    folder = tmp_path / "lib" / "Big Bundle" / "Big Game"
    newer = bytes(reversed(range(256))) * 200

    fake = FakeHumble(*one_big_file(newer), bodies={"big.zip": newer})
    fake.last_modified = "Fri, 20 Nov 2026 09:00:00 GMT"
    library(tmp_path, fake, jobs=1).start()
    assert (folder / "big.zip").read_bytes() == newer


def test_a_server_that_ignores_if_range_cannot_corrupt_a_resumed_file(tmp_path, monkeypatch, caplog):
    # It answers with the rest of a newer file, as if it were the rest
    # of the one the part file came from
    stopped_part_way(tmp_path, monkeypatch)
    folder = tmp_path / "lib" / "Big Bundle" / "Big Game"
    newer = bytes(reversed(range(256))) * 200
    fake = FakeHumble(*one_big_file(newer), bodies={"big.zip": newer})
    fake.last_modified = "Fri, 20 Nov 2026 09:00:00 GMT"
    fake.ignores_if_range = True
    library(tmp_path, fake, jobs=1).start()
    assert (folder / "big.zip").read_bytes() == newer
    assert "a different version of the file" in caplog.text
    assert "taking it from the top" in caplog.text


def test_a_resumed_file_says_what_came_from_an_earlier_run(tmp_path, monkeypatch, caplog):
    stopped_part_way(tmp_path, monkeypatch)
    caplog.clear()
    fake = FakeHumble(*one_big_file(), bodies={"big.zip": BIG})
    library(tmp_path, fake, jobs=1).start()
    line = next(r.getMessage() for r in caplog.records if r.getMessage().startswith("Downloaded big.zip"))
    assert "of it from an earlier run" in line


def test_a_failed_transfer_throws_its_part_away(tmp_path):
    entries, pages = one_big_file()
    fake = FakeHumble(entries, pages, bodies={"big.zip": b"q" * len(BIG)})
    library(tmp_path, fake, jobs=1, retries=0).start()
    folder = tmp_path / "lib" / "Big Bundle" / "Big Game"
    assert not (folder / "big.zip.part").exists()
    assert not (folder / "big.zip.part.json").exists()


def test_a_part_file_without_a_note_is_not_trusted(tmp_path):
    folder = tmp_path / "lib" / "Big Bundle" / "Big Game"
    folder.mkdir(parents=True)
    (folder / "big.zip.part").write_bytes(b"left by an older version")
    fake = FakeHumble(*one_big_file(), bodies={"big.zip": BIG})
    library(tmp_path, fake, jobs=1).start()
    assert (folder / "big.zip").read_bytes() == BIG
    assert "Range" not in fake.cdn_gets[0][2]


def test_adopting_a_file_clears_what_an_earlier_run_left(tmp_path):
    folder = tmp_path / "lib" / "Big Bundle" / "Big Game"
    folder.mkdir(parents=True)
    (folder / "big.zip").write_bytes(BIG)
    (folder / "big.zip.part").write_bytes(BIG[:100])
    (folder / "big.zip.part.json").write_text('{"validator": "x"}')
    library(tmp_path, FakeHumble(*one_big_file(), bodies={"big.zip": BIG}), jobs=1).start()
    assert sorted(p.name for p in folder.iterdir()) == ["big.zip"]


###
# much smaller than before
###
ORIGINAL = b"the original, far less compressed " * 60      # 2,040 bytes


def game_on_disk(tmp_path, body=ORIGINAL):
    have = tmp_path / "lib" / "Bundle Two" / "Game" / "game.exe"
    have.parent.mkdir(parents=True, exist_ok=True)
    have.write_bytes(body)
    return have


def report_rows(tmp_path):
    path = tmp_path / "lib" / ".hbd-smaller-than-listed.tsv"
    if not path.exists():
        return None
    return [line.split("\t") for line in path.read_text().splitlines() if not line.startswith("#")]


def test_an_original_on_disk_is_not_overwritten_by_a_much_smaller_file(tmp_path, caplog):
    have = game_on_disk(tmp_path)
    fake = FakeHumble(*two_bundles())
    dl = library(tmp_path, fake, jobs=1, purchase_keys=["b2"])
    dl.start()
    assert have.read_bytes() == ORIGINAL
    assert "game.exe" not in fake.streamed
    assert cache_of(tmp_path)["b2:game.exe"] == {"adopted": True, "path": "Bundle Two/Game/game.exe", "kept_larger": len(BODIES["game.exe"])}
    assert "Keeping your game.exe" in caplog.text
    rows = report_rows(tmp_path)
    assert rows == [[os.path.join("Bundle Two", "Game", "game.exe"), "kept",
                     str(len(ORIGINAL)), str(len(BODIES["game.exe"])), "29%", rows[0][5]]]


def test_accept_smaller_takes_the_new_file(tmp_path):
    have = game_on_disk(tmp_path)
    fake = FakeHumble(*two_bundles())
    library(tmp_path, fake, jobs=1, purchase_keys=["b2"], accept_smaller=True).start()
    assert have.read_bytes() == BODIES["game.exe"]


def test_update_keeps_the_original_when_the_new_version_is_much_smaller(tmp_path):
    fake = FakeHumble(*two_bundles())
    library(tmp_path, fake, jobs=1, purchase_keys=["b2"]).start()
    have = tmp_path / "lib" / "Bundle Two" / "Game" / "game.exe"
    assert have.read_bytes() == BODIES["game.exe"]

    # Humble regenerates it, much smaller
    fake.bodies["game.exe"] = b"tiny"
    fake.last_modified = "Mon, 02 Nov 2026 00:00:00 GMT"
    streamed_before = list(fake.streamed)
    library(tmp_path, fake, jobs=1, purchase_keys=["b2"], update=True).start()
    assert have.read_bytes() == BODIES["game.exe"]
    assert fake.streamed == streamed_before
    entry = cache_of(tmp_path)["b2:game.exe"]
    assert entry["url_last_modified"] == "Mon, 02 Nov 2026 00:00:00 GMT"
    assert entry["kept_larger"] == 4
    assert sorted(p.name for p in have.parent.iterdir()) == ["game.exe"]

    # and the next update has nothing new to decide
    gets = len(fake.cdn_gets)
    dl = library(tmp_path, fake, jobs=1, purchase_keys=["b2"], update=True)
    dl.start()
    assert len(fake.cdn_gets) == gets + 1
    assert dl.smaller_files == []


def test_update_still_takes_a_new_version_that_is_not_much_smaller(tmp_path):
    fake = FakeHumble(*two_bundles())
    library(tmp_path, fake, jobs=1, purchase_keys=["b2"]).start()
    fake.bodies["game.exe"] = BODIES["game.exe"] + b" with a patch"
    fake.last_modified = "Mon, 02 Nov 2026 00:00:00 GMT"
    library(tmp_path, fake, jobs=1, purchase_keys=["b2"], update=True).start()
    folder = tmp_path / "lib" / "Bundle Two" / "Game"
    assert (folder / "game.exe").read_bytes().endswith(b" with a patch")
    assert len(list(folder.iterdir())) == 2      # the old one kept, dated, as ever


def test_a_new_download_much_smaller_than_listed_is_reported(tmp_path, caplog):
    entries, pages = two_bundles()
    fake = FakeHumble(entries, pages, bodies=dict(BODIES, **{"two.pdf": b"much less" * 10}))
    dl = library(tmp_path, fake, jobs=1, purchase_keys=["b1"])
    dl.start()
    assert [(os.path.basename(p), kind) for p, _, _, kind in dl.smaller_files] == [("two.pdf", "downloaded")]
    assert "1 file arrived much smaller than Humble lists" in caplog.text
    assert [r[0] for r in report_rows(tmp_path)] == [os.path.join("Bundle One", "Book Two", "two.pdf")]


def test_the_report_keeps_one_line_per_file_across_runs(tmp_path):
    for _ in range(2):
        (tmp_path / "lib" / "Bundle Two" / "Game").mkdir(parents=True, exist_ok=True)
        (tmp_path / "lib" / ".cache.json").unlink(missing_ok=True)
        game_on_disk(tmp_path)
        library(tmp_path, FakeHumble(*two_bundles()), jobs=1, purchase_keys=["b2"]).start()
    assert len(report_rows(tmp_path)) == 1


def test_a_dry_run_reports_but_writes_no_list(tmp_path):
    game_on_disk(tmp_path)
    dl = library(tmp_path, FakeHumble(*two_bundles()), dry_run=True, purchase_keys=["b2"])
    dl.start()
    assert len(dl.smaller_files) == 1
    assert report_rows(tmp_path) is None


def test_a_new_version_only_a_little_smaller_is_taken_as_usual(tmp_path):
    fake = FakeHumble(*two_bundles())
    library(tmp_path, fake, jobs=1, purchase_keys=["b2"]).start()
    slightly = BODIES["game.exe"][: int(len(BODIES["game.exe"]) * 0.9)]
    fake.bodies["game.exe"] = slightly
    fake.last_modified = "Mon, 02 Nov 2026 00:00:00 GMT"
    dl = library(tmp_path, fake, jobs=1, purchase_keys=["b2"], update=True)
    dl.start()
    assert (tmp_path / "lib" / "Bundle Two" / "Game" / "game.exe").read_bytes() == slightly
    assert dl.smaller_files == []


###
# --prefer-format's fallback, by real sizes
###
def two_formats(pdf_listed, cbz_listed, pdf_body, cbz_body):
    def struct(name, body, listed, kind):
        s = real_struct(name, body=body, kind=kind)
        s["fileSize"] = listed                # the listing, out of date
        s["md5"] = s["sha1"] = None
        return s

    entries = [entry("w1", "bw", "Wytches", "Comics")]
    pages = {"/home/library/bw": bundle_page("bw", "Comics", entitlement(
        "w1", "Wytches", download("wytches_ebook", "ebook",
                                  struct("wytches.cbz", cbz_body, cbz_listed, "CBZ"),
                                  struct("wytches.pdf", pdf_body, pdf_listed, "PDF")),
    ))}
    return FakeHumble(entries, pages, bodies={"wytches.cbz": cbz_body, "wytches.pdf": pdf_body})


def test_the_fallback_picks_the_largest_by_what_is_served(tmp_path, caplog):
    # Listed: the pdf three times the cbz. Served: the cbz is bigger
    fake = two_formats(pdf_listed=3000, cbz_listed=1000,
                       pdf_body=b"p" * 900, cbz_body=b"c" * 1000)
    library(tmp_path, fake, jobs=1, prefer_format=["epub"]).start()
    assert files_under(tmp_path / "lib") == ["Comics/Wytches/wytches.cbz"]
    assert "taking the largest file (cbz 1000 B, pdf 900 B)" in caplog.text


def test_the_fallback_works_in_a_dry_run_too(tmp_path):
    fake = two_formats(3000, 1000, b"p" * 900, b"c" * 1000)
    dl = library(tmp_path, fake, dry_run=True, prefer_format=["epub"])
    dl.start()
    assert [os.path.basename(p["local_file"]) for p in dl.pending_downloads] == ["wytches.cbz"]


def test_the_fallback_uses_the_listing_when_the_server_cannot_say(tmp_path):
    fake = two_formats(3000, 1000, b"p" * 900, b"c" * 1000)
    fake.missing = {"wytches.pdf", "wytches.cbz"}
    dl = library(tmp_path, fake, dry_run=True, prefer_format=["epub"])
    dl.start()
    assert [os.path.basename(p["local_file"]) for p in dl.pending_downloads] == ["wytches.pdf"]


def test_a_preferred_format_needs_no_sizes_at_all(tmp_path):
    fake = two_formats(3000, 1000, b"p" * 900, b"c" * 1000)
    dl = library(tmp_path, fake, dry_run=True, prefer_format=["pdf"])
    dl.start()
    assert [os.path.basename(p["local_file"]) for p in dl.pending_downloads] == ["wytches.pdf"]
    assert fake.cdn_gets == [] and fake.sign_calls == []


###
# -f largest
###
def picked(dl):
    return [os.path.basename(p["local_file"]) for p in dl.pending_downloads]


def test_largest_takes_the_biggest_by_what_is_served(tmp_path, caplog):
    fake = two_formats(3000, 1000, b"p" * 900, b"c" * 1000)
    dl = library(tmp_path, fake, dry_run=True, prefer_format=["largest"])
    dl.start()
    assert picked(dl) == ["wytches.cbz"]
    assert "taking the largest file (cbz 1000 B, pdf 900 B)" in caplog.text
    assert "no preferred format" not in caplog.text


def test_largest_is_case_insensitive(tmp_path):
    fake = two_formats(3000, 1000, b"p" * 1100, b"c" * 1000)
    dl = library(tmp_path, fake, dry_run=True, prefer_format=["LARGEST"])
    dl.start()
    assert picked(dl) == ["wytches.pdf"]


def test_a_format_before_largest_wins_when_offered(tmp_path):
    fake = two_formats(3000, 1000, b"p" * 1100, b"c" * 1000)
    dl = library(tmp_path, fake, dry_run=True, prefer_format=["cbz", "largest"])
    dl.start()
    assert picked(dl) == ["wytches.cbz"]
    assert fake.cdn_gets == [] and fake.sign_calls == []


def test_largest_stops_the_search_before_later_formats(tmp_path):
    fake = two_formats(3000, 1000, b"p" * 900, b"c" * 1000)
    dl = library(tmp_path, fake, dry_run=True, prefer_format=["epub", "largest", "pdf"])
    dl.start()
    assert picked(dl) == ["wytches.cbz"]


def test_largest_with_one_file_asks_the_server_nothing(tmp_path):
    fake = two_formats(3000, 1000, b"p" * 900, b"c" * 1000)
    dl = library(tmp_path, fake, dry_run=True, prefer_format=["largest"], ext_exclude=["pdf"])
    dl.start()
    assert picked(dl) == ["wytches.cbz"]
    assert fake.cdn_gets == [] and fake.sign_calls == []


def test_largest_downloads_only_the_one(tmp_path):
    fake = two_formats(3000, 1000, b"p" * 1100, b"c" * 1000)
    library(tmp_path, fake, jobs=1, prefer_format=["largest"]).start()
    assert files_under(tmp_path / "lib") == ["Comics/Wytches/wytches.pdf"]


###
# Checksums the listing gets wrong
###
def test_a_listed_checksum_of_an_empty_file_is_ignored(tmp_path, caplog):
    # As Humble lists some files: the right size, the checksums of nothing
    struct = real_struct("two.pdf")
    struct["sha1"] = "da39a3ee5e6b4b0d3255bfef95601890afd80709"
    struct["md5"] = "d41d8cd98f00b204e9800998ecf8427e"
    entries = [entry("e2", "b1", "Book Two", "Bundle One")]
    pages = {"/home/library/b1": bundle_page("b1", "Bundle One", entitlement(
        "e2", "Book Two", download("k-two", "ebook", struct)))}
    fake = FakeHumble(entries, pages)
    dl = library(tmp_path, fake, jobs=1, retries=3)
    dl.start()
    assert files_under(tmp_path / "lib") == ["Bundle One/Book Two/two.pdf"]
    assert [get[0] for get in fake.cdn_gets] == ["two.pdf"]
    assert "not what was promised" not in caplog.text
    assert dl.failed_files == []


def test_the_same_wrong_bytes_twice_stop_the_retries(tmp_path, caplog):
    entries, pages = two_bundles()
    wrong = b"x" * len(BODIES["two.pdf"])
    fake = FakeHumble(entries, pages, bodies=dict(BODIES, **{"two.pdf": wrong}))
    dl = library(tmp_path, fake, jobs=1, retries=5)
    dl.start()
    assert not (tmp_path / "lib" / "Bundle One" / "Book Two" / "two.pdf").exists()
    assert [get[0] for get in fake.cdn_gets].count("two.pdf") == 2
    assert "the same again when downloaded a second time" in caplog.text
    assert len(dl.failed_files) == 1
    assert "b1:two.pdf" not in cache_of(tmp_path)


###
# --platform on the rebuilt site
###
def test_platform_keeps_only_the_platforms_asked_for(tmp_path):
    fake = FakeHumble(*two_bundles())
    library(tmp_path, fake, jobs=1, platform_include=["EBOOK"]).start()
    files = files_under(tmp_path / "lib")
    assert "Bundle Two/Game/game.exe" not in files
    assert "Bundle One/Book Two/two.pdf" in files


def test_platform_windows_keeps_only_the_game(tmp_path):
    fake = FakeHumble(*two_bundles())
    library(tmp_path, fake, jobs=1, platform_include=["windows"]).start()
    assert files_under(tmp_path / "lib") == ["Bundle Two/Game/game.exe"]


###
# The runtime at the end
###
def test_human_duration():
    from humblebundle_downloader.formatting import _human_duration

    assert _human_duration(0.4) == "0s"
    assert _human_duration(59.6) == "1m 00s"
    assert _human_duration(245) == "4m 05s"
    assert _human_duration(3723) == "1h 02m 03s"
    assert _human_duration(90061) == "25h 01m 01s"


def test_the_runtime_is_the_last_thing_said(tmp_path, caplog):
    fake = FakeHumble(*two_bundles())
    library(tmp_path, fake, jobs=2).start()
    last = caplog.records[-1].getMessage()
    total = sum(len(body) for body in BODIES.values())
    assert last.startswith("Took ")
    from humblebundle_downloader.formatting import _human_size

    assert f", downloading {_human_size(total)}" in last


def test_a_dry_run_says_how_long_it_took_without_a_download_total(tmp_path, caplog):
    library(tmp_path, FakeHumble(*two_bundles()), dry_run=True).start()
    last = caplog.records[-1].getMessage()
    assert last.startswith("Took ") and "downloading" not in last


def test_the_runtime_is_said_when_a_run_fails_too(tmp_path, caplog):
    import pytest

    dl = library(tmp_path, FakeHumble(*two_bundles()), jobs=1)

    def broken():
        raise KeyboardInterrupt
        yield

    dl._all_orders = broken
    with pytest.raises(SystemExit):
        dl.start()
    assert caplog.records[-1].getMessage().startswith("Took ")


###
# Stopping from outside, as the interface does, and the events heard
###


class Recorder(Listener):
    def __init__(self, stop_on=None):
        super().__init__()
        self.heard = []
        self.lines = []
        self.stop_on = stop_on
        self.library = None
        self._lock = threading.Lock()

    def _note(self, *event):
        with self._lock:
            self.heard.append(event)
        if self.stop_on and event[0] == self.stop_on:
            self.library.request_stop()

    def downloads_started(self, slots): self._note("downloads_started", slots)
    def downloads_finished(self): self._note("downloads_finished")
    def bundle_started(self, title): self._note("bundle_started", title)
    def file_queued(self): self._note("file_queued")
    def traversal_finished(self): self._note("traversal_finished")
    def file_started(self, name, total): self._note("file_started", name)
    def file_finished(self, name, ok=True, skipped=False): self._note("file_finished", name, ok)
    def stopping(self): self._note("stopping")
    def run_ending(self): self._note("run_ending")
    def output(self, line): self.lines.append(line)


def test_a_run_tells_its_listener_what_happens(tmp_path):
    heard = Recorder()
    library(tmp_path, FakeHumble(*two_bundles()), jobs=2, listener=heard).start()
    names = [e[0] for e in heard.heard]
    assert names[0] == "downloads_started" and heard.heard[0][1] == 2
    assert ("bundle_started", "Bundle One") in heard.heard
    assert names.count("file_started") == 4
    assert sorted(e[1] for e in heard.heard if e[0] == "file_finished") == [
        "game.exe", "one.epub", "one.pdf", "two.pdf"]
    assert names.index("traversal_finished") < names.index("downloads_finished") < names.index("run_ending")


def test_print_urls_goes_through_the_listener(tmp_path):
    heard = Recorder()
    library(tmp_path, FakeHumble(*two_bundles()), dry_run=True, print_urls=True, listener=heard).start()
    assert len(heard.lines) == 4 and all(line.startswith("https://") for line in heard.lines)


@pytest.mark.parametrize("jobs", [1, 3])
def test_request_stop_ends_the_run_tidily(tmp_path, jobs):
    from humblebundle_downloader.errors import (
        INTERRUPT_EXIT_CODE,
        RunStopped,
    )

    heard = Recorder(stop_on="file_started")
    dl = library(tmp_path, FakeHumble(*two_bundles()), jobs=jobs, listener=heard)
    heard.library = dl
    with pytest.raises(RunStopped) as stopped:
        dl.start()
    assert stopped.value.code == INTERRUPT_EXIT_CODE
    assert ("stopping",) in heard.heard
    # Nothing new is begun once asked to stop
    assert sum(1 for e in heard.heard if e[0] == "file_started") <= jobs
    assert ("downloads_finished",) in heard.heard
    # Stopped at their first chunk, so nothing finished
    assert not any(e[0] == "file_finished" and e[2] for e in heard.heard)


def test_request_stop_twice_is_once(tmp_path):
    heard = Recorder()
    dl = library(tmp_path, FakeHumble(*two_bundles()), jobs=1, listener=heard)
    heard.library = dl
    dl.request_stop()
    dl.request_stop()
    assert heard.heard.count(("stopping",)) == 1


###
# An item's formats are sized up side by side
###
def four_formats():
    names = ["comic.cbz", "comic.pdf", "comic.epub", "comic.cbr"]
    bodies = {name: name.encode() * (n + 1) * 10 for n, name in enumerate(names)}
    entries = [entry("e1", "b1", "Comic", "Bundle")]
    pages = {"/home/library/b1": bundle_page("b1", "Bundle", entitlement(
        "e1", "Comic", download("k1", "ebook", *[real_struct(n, body=bodies[n]) for n in names])))}
    return FakeHumble(entries, pages, bodies=bodies), bodies


class SlowHeads:
    """Wraps a FakeHumble so each size request takes a while, and notes
    which sessions asked and how many at once"""

    def __init__(self, fake, delay=0.2):
        self.fake = fake
        self.delay = delay
        self.busy = self.most = 0
        self.sessions = set()
        self.lock = threading.Lock()

    def session(self):
        outer = self
        fake = self.fake

        class Session:
            headers = fake.headers
            cookies = fake.cookies

            def head(self, url, **kwargs):
                with outer.lock:
                    outer.busy += 1
                    outer.most = max(outer.most, outer.busy)
                    outer.sessions.add(id(self))
                time.sleep(outer.delay)
                try:
                    return outer.fake.head(url, **kwargs)
                finally:
                    with outer.lock:
                        outer.busy -= 1

            def __getattr__(self, name):
                return getattr(outer.fake, name)

        return Session()


def test_an_items_formats_are_sized_at_the_same_time(tmp_path):
    fake, bodies = four_formats()
    slow = SlowHeads(fake)
    dl = library(tmp_path, fake, dry_run=True, prefer_format=["largest"])
    dl._new_session = slow.session
    started = time.time()
    dl.start()
    took = time.time() - started
    assert [os.path.basename(p["local_file"]) for p in dl.pending_downloads] == ["comic.cbr"]
    assert slow.most == 4
    # Each size request came from a session of its own thread
    assert len(slow.sessions) == 4
    assert took < 4 * slow.delay


def test_a_single_format_asks_nothing_and_needs_no_threads(tmp_path):
    fake, _ = four_formats()
    dl = library(tmp_path, fake, dry_run=True, prefer_format=["largest"], ext_include=["pdf"])
    dl.start()
    assert fake.cdn_gets == []
    assert getattr(dl, "_sizer", None) is None


###
# Live controls: downloads at once, pause, skip
###
def test_set_jobs_starts_workers_and_moves_the_gate(tmp_path):
    dl = library(tmp_path, FakeHumble(*two_bundles()), jobs=2)
    dl._start_workers()
    try:
        assert dl.set_jobs(5) == 5
        assert len(dl._workers) == 5 and dl.jobs_now == 5
        assert dl.set_jobs(1) == 1 and len(dl._workers) == 5
        assert dl.set_jobs(99) == 16
    finally:
        dl._stop.set()
        dl._stop_workers(timeout=2)


def test_set_jobs_by_hand_stops_auto(tmp_path):
    dl = library(tmp_path, FakeHumble(*two_bundles()), jobs="auto")
    dl._start_workers()
    try:
        dl.set_jobs(6)
        assert dl._tuner_stop.is_set()
    finally:
        dl._stop.set()
        dl._stop_workers(timeout=2)


def test_set_jobs_without_workers_says_so(tmp_path):
    assert library(tmp_path, FakeHumble(*two_bundles()), jobs=1).set_jobs(4) is None


class Controller(Recorder):
    """Pauses, or skips, when a chosen file starts"""

    def __init__(self, action, target):
        super().__init__()
        self.action, self.target = action, target
        self.progress = []

    def file_started(self, name, total):
        super().file_started(name, total)
        if name == self.target:
            getattr(self.library, self.action)(*(() if self.action == "pause" else (name,)))

    def file_progress(self, name, downloaded):
        self.progress.append((time.time(), name, downloaded))

    def paused(self, paused):
        self._note("paused", paused)


def test_pause_holds_transfers_until_resumed(tmp_path):
    heard = Controller("pause", "one.pdf")
    dl = library(tmp_path, FakeHumble(*two_bundles()), jobs=1, listener=heard)
    heard.library = dl
    runner = threading.Thread(target=dl.start, daemon=True)
    runner.start()
    try:
        time.sleep(0.5)
        assert dl.is_paused and runner.is_alive()
        # Started, so its part file is there, but nothing is finished
        assert all(f.endswith((".part", ".part.json")) for f in files_under(tmp_path / "lib"))
    finally:
        resumed_at = time.time()
        dl.resume()
    runner.join(timeout=5)
    assert not runner.is_alive()
    assert len(files_under(tmp_path / "lib")) == 4
    assert all(when >= resumed_at for when, name, done in heard.progress if done > 0)
    assert ("paused", True) in heard.heard and ("paused", False) in heard.heard


def test_skip_gives_up_on_one_file_and_keeps_its_part(tmp_path, caplog):
    heard = Controller("skip", "two.pdf")
    dl = library(tmp_path, FakeHumble(*two_bundles()), jobs=1, listener=heard)
    heard.library = dl
    dl.start()
    files = files_under(tmp_path / "lib")
    assert "Bundle One/Book Two/two.pdf" not in files
    assert len([f for f in files if not f.endswith((".part", ".part.json"))]) == 3
    assert dl.failed_files == []
    assert "Skipped two.pdf" in caplog.text
    assert not dl._skipping


###
# --reset-cache
###
def test_reset_cache_sets_the_old_one_aside_and_downloads_nothing_again(tmp_path, caplog):
    library(tmp_path, FakeHumble(*two_bundles()), jobs=2).start()
    lib = tmp_path / "lib"
    before = json.loads((lib / ".cache.json").read_text())
    fake = FakeHumble(*two_bundles())
    library(tmp_path, fake, jobs=2, reset_cache=True).start()
    (aside,) = [p for p in lib.iterdir() if p.name.startswith(".cache.json.reset-")]
    assert json.loads(aside.read_text()) == before
    after = json.loads((lib / ".cache.json").read_text())
    assert set(after) == set(before)
    assert all(entry.get("adopted") and entry.get("path") for entry in after.values())
    # Nothing was downloaded again: the bodies were never streamed
    assert fake.streamed == []
    assert "--reset-cache: starting from an empty cache" in caplog.text


def test_a_dry_run_reset_leaves_the_cache_file_alone(tmp_path):
    library(tmp_path, FakeHumble(*two_bundles()), jobs=1).start()
    lib = tmp_path / "lib"
    before = (lib / ".cache.json").read_text()
    library(tmp_path, FakeHumble(*two_bundles()), dry_run=True, reset_cache=True).start()
    assert (lib / ".cache.json").read_text() == before
    assert not [p for p in lib.iterdir() if ".reset-" in p.name]


def test_reset_with_no_cache_just_starts(tmp_path):
    library(tmp_path, FakeHumble(*two_bundles()), jobs=1, reset_cache=True).start()
    assert len(files_under(tmp_path / "lib")) == 4


def test_reset_cache_is_refused_with_verify_and_in_settings(tmp_path, monkeypatch, capsys):
    from humblebundle_downloader.cli import parse_args

    with pytest.raises(SystemExit):
        parse_args(["-l", "x", "--verify", "--reset-cache"])
    assert "--reset-cache cannot go with --verify" in capsys.readouterr().err
    settings = tmp_path / "config.toml"
    settings.write_text("reset-cache = true")
    monkeypatch.setenv("HBD_CONFIG", str(settings))
    with pytest.raises(SystemExit):
        parse_args(["-l", "x", "-s", "y"])
    assert "chosen on the command line" in capsys.readouterr().err
    assert parse_args(["-l", "x", "-s", "y", "--reset-cache", "--no-config"]).reset_cache is True


def test_files_listed_with_a_folder_download_under_their_own_name(tmp_path):
    # As Humble lists and signs Abrams' books: "abramsbooks/x.epub",
    # signed under download keys the page does not give
    body = b"an abrams book" * 50
    struct = real_struct("smoke.epub", body=body, kind="EPUB")
    struct["url"]["web"] = "abramsbooks/smoke.epub"
    entries = [entry("e1", "b1", "smokegetsinyoureyes", "Abrams")]
    pages = {"/home/library/b1": bundle_page("b1", "Abrams", entitlement(
        "e1", "smokegetsinyoureyes", download("page-key", "ebook", struct)))}
    fake = FakeHumble(entries, pages, bodies={"smoke.epub": body})
    fake._sign_reply = lambda ids: {"ok": True, "data": {"signedUrls": {"m": {
        "signed-key": {"abramsbooks/smoke.epub": "https://cdn.example/smoke.epub?t=1"}}},
        "expiresAt": "2030-01-01T00:00:00Z"}}
    dl = library(tmp_path, fake, jobs=1)
    dl.start()
    assert files_under(tmp_path / "lib") == ["Abrams/smokegetsinyoureyes/smoke.epub"]
    assert dl.failed_files == []


def test_no_signed_url_is_reported_as_that(tmp_path):
    fake = FakeHumble(*two_bundles())
    fake._sign_reply = lambda ids: {"ok": True, "data": {"signedUrls": {"m": {
        "k": {"something-else.pdf": "https://cdn.example/x?t=1"}}},
        "expiresAt": "2030-01-01T00:00:00Z"}}
    dl = library(tmp_path, fake, jobs=1)
    dl.start()
    reasons = {reason for _, reason in dl.failed_files}
    assert reasons == {"Humble gave no download url for it"}


###
# A run ends by itself when the queue was full as the walk finished
###
def test_a_run_finishes_when_the_queue_was_full_at_the_end_of_the_walk(tmp_path):
    names = [f"file{n:02d}.pdf" for n in range(20)]
    bodies = {name: name.encode() * 50 for name in names}
    entries = [entry("e1", "b1", "Many", "Bundle")]
    pages = {"/home/library/b1": bundle_page("b1", "Bundle", entitlement(
        "e1", "Many", download("k1", "ebook", *[real_struct(n, body=bodies[n]) for n in names])))}
    fake = FakeHumble(entries, pages, bodies=bodies)
    original = CdnResponse.iter_content

    def slow(self, chunk_size=4096):
        # Slow enough that the queue (2 workers: 8 places) is still full
        # when the walk has queued the last of the twenty
        time.sleep(0.05)
        return original(self, chunk_size)

    dl = library(tmp_path, fake, jobs=2)
    CdnResponse.iter_content = slow
    try:
        runner = threading.Thread(target=dl.start, daemon=True)
        runner.start()
        runner.join(timeout=20)
        hung = runner.is_alive()
    finally:
        CdnResponse.iter_content = original
        if runner.is_alive():
            dl._stop.set()
            runner.join(timeout=5)
    assert len(files_under(tmp_path / "lib")) == 20
    assert not hung, "the run hung after its last download"


###
# --by-platform
###
def mixed_bundle():
    """One bundle with a comic, an audiobook and a game in it"""
    entries = [
        entry("e1", "b1", "Comic", "Mixed Bundle"),
        entry("e2", "b1", "Audiobook", "Mixed Bundle"),
        entry("e3", "b1", "Game", "Mixed Bundle"),
    ]
    pages = {"/home/library/b1": bundle_page(
        "b1", "Mixed Bundle",
        entitlement("e1", "Comic", download("k-one", "ebook", real_struct("one.pdf"))),
        entitlement("e2", "Audiobook", download("k-two", "audio", real_struct("two.pdf"))),
        entitlement("e3", "Game", download("k-game", "windows", real_struct("game.exe"))),
    )}
    return entries, pages


def test_by_platform_puts_each_item_under_its_kind(tmp_path):
    library(tmp_path, FakeHumble(*mixed_bundle()), jobs=1, by_platform=True).start()
    assert files_under(tmp_path / "lib") == [
        "Audio/Mixed Bundle/Audiobook/two.pdf",
        "Books/Mixed Bundle/Comic/one.pdf",
        "Software/Mixed Bundle/Game/game.exe",
    ]
    assert cache_of(tmp_path)["b1:one.pdf"]["path"] == "Books/Mixed Bundle/Comic/one.pdf"


def test_turning_it_on_moves_what_is_there_rather_than_downloading_it(tmp_path, caplog):
    library(tmp_path, FakeHumble(*mixed_bundle()), jobs=1).start()
    lib = tmp_path / "lib"
    (lib / "Mixed Bundle" / "Comic" / ".DS_Store").write_bytes(b"finder")

    dry = FakeHumble(*mixed_bundle())
    library(tmp_path, dry, jobs=1, by_platform=True, dry_run=True).start()
    assert dry.cdn_gets == []
    assert "3 files would be moved into the Books" in caplog.text
    assert files_under(lib)[0].startswith("Mixed Bundle/")

    again = FakeHumble(*mixed_bundle())
    library(tmp_path, again, jobs=1, by_platform=True).start()
    assert again.cdn_gets == [], "nothing should be downloaded again"
    assert files_under(lib) == [
        "Audio/Mixed Bundle/Audiobook/two.pdf",
        "Books/Mixed Bundle/Comic/one.pdf",
        "Software/Mixed Bundle/Game/game.exe",
    ]
    assert not (lib / "Mixed Bundle").exists(), "emptied folders are removed"
    assert cache_of(tmp_path)["b1:game.exe"]["path"] == "Software/Mixed Bundle/Game/game.exe"
    assert "3 files were moved into the Books" in caplog.text

    # And back out again when it is turned off
    back = FakeHumble(*mixed_bundle())
    library(tmp_path, back, jobs=1).start()
    assert back.cdn_gets == []
    assert files_under(lib) == [
        "Mixed Bundle/Audiobook/two.pdf",
        "Mixed Bundle/Comic/one.pdf",
        "Mixed Bundle/Game/game.exe",
    ]
    assert not (lib / "Books").exists()


def test_a_partial_download_moves_with_its_file(tmp_path, monkeypatch):
    stopped_part_way(tmp_path, monkeypatch)
    lib = tmp_path / "lib"
    held = (lib / "Big Bundle" / "Big Game" / "big.zip.part").stat().st_size
    fake = FakeHumble(*one_big_file(), bodies={"big.zip": BIG})
    library(tmp_path, fake, jobs=1, by_platform=True).start()
    assert (lib / "Software" / "Big Bundle" / "Big Game" / "big.zip").read_bytes() == BIG
    assert fake.cdn_gets[0][2].get("Range") == f"bytes={held}-"
    assert not (lib / "Big Bundle").exists()


def test_files_of_other_bundles_are_not_moved(tmp_path):
    # Only the platform folder may differ: a file elsewhere under
    # another name (a bundle Humble renamed) is left alone
    lib = tmp_path / "lib"
    stray = lib / "Old Name" / "Comic" / "one.pdf"
    stray.parent.mkdir(parents=True)
    stray.write_bytes(b"something else")
    library(tmp_path, FakeHumble(*mixed_bundle()), jobs=1, by_platform=True).start()
    assert stray.read_bytes() == b"something else"


def test_reorganize_moves_and_downloads_nothing(tmp_path, caplog):
    library(tmp_path, FakeHumble(*mixed_bundle()), jobs=1).start()
    lib = tmp_path / "lib"
    # One file never downloaded: reorganizing must not fetch it
    (lib / "Mixed Bundle" / "Game" / "game.exe").unlink()

    fake = FakeHumble(*mixed_bundle())
    library(tmp_path, fake, jobs=1, by_platform=True, reorganize=True).start()
    assert fake.cdn_gets == []
    assert files_under(lib) == [
        "Audio/Mixed Bundle/Audiobook/two.pdf",
        "Books/Mixed Bundle/Comic/one.pdf",
    ]
    assert not (lib / "Software").exists(), "no empty folders for what is not there"
    assert "2 files were moved into the Books" in caplog.text

    caplog.clear()
    library(tmp_path, FakeHumble(*mixed_bundle()), jobs=1, by_platform=True, reorganize=True).start()
    assert "Nothing to move" in caplog.text


def test_reorganize_is_not_for_the_config_file_and_goes_alone(capsys):
    from humblebundle_downloader import config
    from humblebundle_downloader.cli import parse_args

    assert "reorganize" in config.NOT_IN_CONFIG
    assert parse_args(["-l", "x", "-s", "y", "--reorganize", "--by-platform", "--dry-run"]).reorganize
    with pytest.raises(SystemExit):
        parse_args(["-l", "x", "-s", "y", "--reorganize", "--verify"])
    assert "--reorganize goes with" in capsys.readouterr().err


def item_with_formats():
    entries = [entry("e1", "b1", "Comic", "Book Bundle")]
    pages = {"/home/library/b1": bundle_page(
        "b1", "Book Bundle",
        entitlement("e1", "Comic", download(
            "k-one", "ebook", real_struct("one.pdf"), real_struct("one.epub", kind="EPUB"))),
    )}
    return entries, pages


def test_an_items_other_files_move_with_it(tmp_path, caplog):
    # Older versions --update kept, and formats not chosen this run
    library(tmp_path, FakeHumble(*item_with_formats()), jobs=1).start()
    lib = tmp_path / "lib"
    old = lib / "Book Bundle" / "Comic"
    (old / "one_2023-11-02.pdf").write_bytes(b"older")
    (old / "extras").mkdir()
    (old / "extras" / "notes.txt").write_bytes(b"notes")

    dry = FakeHumble(*item_with_formats())
    library(tmp_path, dry, jobs=1, by_platform=True, reorganize=True, dry_run=True,
            prefer_format=["pdf"]).start()
    assert "4 files would be moved" in caplog.text

    library(tmp_path, FakeHumble(*item_with_formats()), jobs=1, by_platform=True,
            reorganize=True, prefer_format=["pdf"]).start()
    assert files_under(lib) == [
        "Books/Book Bundle/Comic/extras/notes.txt",
        "Books/Book Bundle/Comic/one.epub",
        "Books/Book Bundle/Comic/one.pdf",
        "Books/Book Bundle/Comic/one_2023-11-02.pdf",
    ]
    assert not (lib / "Book Bundle").exists()


def test_a_split_item_sends_each_leftover_where_its_kind_went(tmp_path):
    entries = [entry("e1", "b1", "Story", "Mixed")]
    pages = {"/home/library/b1": bundle_page(
        "b1", "Mixed",
        entitlement("e1", "Story",
                    download("k-one", "ebook", real_struct("one.pdf")),
                    download("k-two", "audio", real_struct("two.zip", b"audio " * 50, kind="MP3"))),
    )}
    bodies = dict(BODIES, **{"two.zip": b"audio " * 50})
    library(tmp_path, FakeHumble(entries, pages, bodies=bodies), jobs=1).start()
    lib = tmp_path / "lib"
    old = lib / "Mixed" / "Story"
    (old / "one_old.pdf").write_bytes(b"older book")
    (old / "two_old.zip").write_bytes(b"older audio")
    (old / "readme.txt").write_bytes(b"which?")
    library(tmp_path, FakeHumble(entries, pages, bodies=bodies), jobs=1, by_platform=True,
            reorganize=True).start()
    assert (lib / "Books" / "Mixed" / "Story" / "one_old.pdf").exists()
    assert (lib / "Audio" / "Mixed" / "Story" / "two_old.zip").exists()
    # Matches neither, so stays put rather than being guessed at
    assert (old / "readme.txt").exists()


def test_reorganize_says_what_it_left_and_not_that_nothing_downloaded(tmp_path, caplog):
    library(tmp_path, FakeHumble(*mixed_bundle()), jobs=1).start()
    lib = tmp_path / "lib"
    renamed = lib / "Bundle Since Renamed" / "Item"
    renamed.mkdir(parents=True)
    (renamed / "x.pdf").write_bytes(b"x")
    dl = library(tmp_path, FakeHumble(*mixed_bundle()), jobs=1, by_platform=True, reorganize=True)
    assert dl.watch.describe_idle is None
    dl.start()
    assert "1 file in 1 folder was left where it is" in caplog.text
    assert "Left behind: 1 file in " + str(renamed.parent) in caplog.text


def test_every_move_is_logged_with_full_paths_for_the_log_file_only(tmp_path, caplog):
    library(tmp_path, FakeHumble(*mixed_bundle()), jobs=1).start()
    lib = (tmp_path / "lib").resolve()
    library(tmp_path, FakeHumble(*mixed_bundle()), jobs=1, by_platform=True, dry_run=True,
            reorganize=True).start()
    shown = [r for r in caplog.records if r.getMessage().startswith("Would move")]
    assert len(shown) == 3 and all(r.getMessage() in on_screen(caplog) for r in shown), "a dry run shows them"
    assert "Would move {0} to {1}".format(
        lib / "Mixed Bundle" / "Comic" / "one.pdf",
        lib / "Books" / "Mixed Bundle" / "Comic" / "one.pdf") in caplog.text

    caplog.clear()
    library(tmp_path, FakeHumble(*mixed_bundle()), jobs=1, by_platform=True, reorganize=True).start()
    moved = [r for r in caplog.records if r.getMessage().startswith("Moved ")]
    assert len(moved) == 3
    assert not any(r.getMessage() in on_screen(caplog) for r in moved), "kept off the screen"
    assert "Moved {0} to {1}".format(
        lib / "Mixed Bundle" / "Game" / "game.exe",
        lib / "Software" / "Mixed Bundle" / "Game" / "game.exe") in caplog.text
    assert "Each is listed in this run's log" in caplog.text


###
# What happens to which file reaches the run log, if not the screen
###
def test_a_failed_downloads_part_file_removal_is_logged(tmp_path, caplog):
    entries, pages = one_big_file()
    fake = FakeHumble(entries, pages, bodies={"big.zip": b"q" * len(BIG)})
    library(tmp_path, fake, jobs=1, retries=0).start()
    part = (tmp_path / "lib" / "Big Bundle" / "Big Game" / "big.zip.part").resolve()
    assert f"Removed {part}: it failed its checksum" in in_log_file_only(caplog)


def test_adopted_files_are_named_in_the_log(tmp_path, caplog):
    folder = tmp_path / "lib" / "Big Bundle" / "Big Game"
    folder.mkdir(parents=True)
    (folder / "big.zip").write_bytes(BIG)
    (folder / "big.zip.part").write_bytes(b"half")
    library(tmp_path, FakeHumble(*one_big_file(), bodies={"big.zip": BIG}), jobs=1).start()
    lines = in_log_file_only(caplog)
    assert "recorded in the cache rather than downloaded: {0}".format(
        (folder / "big.zip").resolve()) in " ".join(lines)
    assert "Removed {0}, a partial download no longer needed".format(
        (folder / "big.zip.part").resolve()) in lines


def test_emptied_folders_removed_after_moves_are_logged(tmp_path, caplog):
    library(tmp_path, FakeHumble(*mixed_bundle()), jobs=1).start()
    library(tmp_path, FakeHumble(*mixed_bundle()), jobs=1, by_platform=True, reorganize=True).start()
    lib = (tmp_path / "lib").resolve()
    lines = in_log_file_only(caplog)
    assert f"Removed the emptied folder {lib / 'Mixed Bundle' / 'Comic'}" in lines
    assert f"Removed the emptied folder {lib / 'Mixed Bundle'}" in lines


SAME_NAME_BODIES = {"ftl.exe": b"game " * 40, "ost.zip": b"music " * 40,
                    "breakneck.pdf": b"book " * 40}


def same_name_fake():
    return FakeHumble(*same_name_items(), bodies=SAME_NAME_BODIES)


def same_name_items():
    """FTL the game and FTL's soundtrack: two items with one name, so one
    folder. And a book Humble lists under two platforms"""
    entries = [
        entry("e1", "b1", "FTL", "Justice Bundle"),
        entry("e2", "b1", "FTL", "Justice Bundle"),
        entry("e3", "b1", "Breakneck", "Justice Bundle"),
    ]
    pages = {"/home/library/b1": bundle_page(
        "b1", "Justice Bundle",
        entitlement("e1", "FTL", download("k-game", "windows", real_struct("ftl.exe", b"game " * 40))),
        entitlement("e2", "FTL", download("k-ost", "audio", real_struct("ost.zip", b"music " * 40))),
        entitlement("e3", "Breakneck",
                    download("k-book", "ebook", real_struct("breakneck.pdf", b"book " * 40)),
                    download("k-other", "windows", real_struct("breakneck.pdf", b"book " * 40))),
    )}
    return entries, pages


def test_items_sharing_a_folder_settle_and_stay_put(tmp_path):
    # From a library in the old layout, then run after run
    library(tmp_path, same_name_fake(), jobs=1).start()
    lib = tmp_path / "lib"
    settled = [
        "Audio/Justice Bundle/FTL/ost.zip",
        "Books/Justice Bundle/Breakneck/breakneck.pdf",
        "Software/Justice Bundle/FTL/ftl.exe",
    ]
    first = library(tmp_path, same_name_fake(), jobs=1, by_platform=True)
    first.start()
    assert files_under(lib) == settled
    for _ in range(2):
        again = library(tmp_path, same_name_fake(), jobs=1, by_platform=True)
        again.start()
        assert again.relocated_count == 0, "nothing should move once settled"
        assert files_under(lib) == settled


def test_a_tangled_library_is_untangled(tmp_path):
    # As the bug left it: each file in the other item's folder
    library(tmp_path, same_name_fake(), jobs=1, by_platform=True).start()
    lib = tmp_path / "lib"
    (lib / "Audio" / "Justice Bundle" / "FTL" / "ost.zip").rename(
        lib / "Software" / "Justice Bundle" / "FTL" / "ost.zip")
    (lib / "Books" / "Justice Bundle" / "Breakneck").rename(lib / "Software" / "Justice Bundle" / "Breakneck")
    fix = library(tmp_path, same_name_fake(), jobs=1, by_platform=True, reorganize=True)
    fix.start()
    assert files_under(lib) == [
        "Audio/Justice Bundle/FTL/ost.zip",
        "Books/Justice Bundle/Breakneck/breakneck.pdf",
        "Software/Justice Bundle/FTL/ftl.exe",
    ]
    again = library(tmp_path, same_name_fake(), jobs=1, by_platform=True, reorganize=True)
    again.start()
    assert again.relocated_count == 0
