"""Folders whose names are spelled differently on disk, and saying
where a folder could not be made"""
import logging
import os
import unicodedata

from humblebundle_downloader.files import _on_disk, _path_conflict

from .test_site_downloads import FakeHumble, bundle_page, download, entitlement, entry, library, real_struct

COMPOSED = unicodedata.normalize("NFC", "Out There - Î Edition")
DECOMPOSED = unicodedata.normalize("NFD", COMPOSED)


def test_a_folder_stored_decomposed_is_found_by_its_composed_name(tmp_path):
    (tmp_path / "Bundle" / DECOMPOSED).mkdir(parents=True)
    # This filesystem, like the drive, only finds it by the stored form
    assert not os.path.exists(tmp_path / "Bundle" / COMPOSED)
    found = _on_disk(str(tmp_path), str(tmp_path / "Bundle" / COMPOSED / "game.zip"))
    assert found == str(tmp_path / "Bundle" / DECOMPOSED / "game.zip")


def test_a_folder_not_there_at_all_is_left_as_asked(tmp_path):
    (tmp_path / "Bundle").mkdir()
    wanted = str(tmp_path / "Bundle" / COMPOSED / "game.zip")
    assert _on_disk(str(tmp_path), wanted) == wanted
    assert _on_disk(str(tmp_path), str(tmp_path / "nowhere" / "x")) == str(tmp_path / "nowhere" / "x")


def test_two_spellings_both_there_are_not_guessed_between(tmp_path):
    (tmp_path / DECOMPOSED).mkdir()
    (tmp_path / "other").mkdir()
    assert _on_disk(str(tmp_path), str(tmp_path / COMPOSED)) == str(tmp_path / DECOMPOSED)
    # A path outside the library is left alone
    assert _on_disk(str(tmp_path / "other"), "/elsewhere/x") == "/elsewhere/x"


def test_the_part_of_a_path_that_is_a_file_is_named(tmp_path):
    (tmp_path / "Bundle").mkdir()
    (tmp_path / "Bundle" / "Game").write_text("a file where a folder goes")
    assert _path_conflict(str(tmp_path), str(tmp_path / "Bundle" / "Game" / "sub")) == (
        "{0} is a file, not a folder".format(tmp_path / "Bundle" / "Game"))
    assert _path_conflict(str(tmp_path), str(tmp_path / "Bundle")) is None


def one_game(title):
    entries = [entry("e1", "b1", title, "Sweet Farm")]
    pages = {"/home/library/b1": bundle_page("b1", "Sweet Farm", entitlement(
        "e1", title, download("k1", "windows", real_struct("game.exe"))))}
    return FakeHumble(entries, pages)


def test_a_run_uses_the_folder_already_on_disk(tmp_path):
    lib = tmp_path / "lib"
    (lib / "Sweet Farm" / DECOMPOSED).mkdir(parents=True)
    library(tmp_path, one_game("Out There: Î Edition"), jobs=2).start()
    assert os.listdir(lib / "Sweet Farm") == [DECOMPOSED]
    assert os.listdir(lib / "Sweet Farm" / DECOMPOSED) == ["game.exe"]


def test_a_folder_that_cannot_be_made_is_named_in_full(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    lib = tmp_path / "lib"
    (lib / "Sweet Farm").mkdir(parents=True)
    (lib / "Sweet Farm" / "Game").write_text("in the way")
    dl = library(tmp_path, one_game("Game"), jobs=1)
    dl.start()
    folder = os.path.abspath(lib / "Sweet Farm" / "Game")
    message = next(r.getMessage() for r in caplog.records if r.getMessage().startswith("Cannot create"))
    assert message.startswith("Cannot create the folder {0} for game.exe: ".format(folder))
    assert message.endswith("({0} is a file, not a folder)".format(folder))
