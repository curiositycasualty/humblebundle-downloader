"""hbd --fix-garbled-names, on a library laid out the way the decoding
bug left it"""
import json
import logging
import os
import sys
import unicodedata

import pytest

from humblebundle_downloader import repair

TURKIYE = "Türkiye-Syria Earthquake Relief Bundle"
GARBLED_TURKIYE = "TÃrkiye-Syria Earthquake Relief Bundle"
OMEGA = "Out There: Ω Edition"


def test_the_garbled_names_the_bug_made():
    assert repair.garbled(TURKIYE) == GARBLED_TURKIYE
    assert repair.garbled(OMEGA) == "Out There - Î Edition"
    assert repair.garbled("Plain ASCII Bundle") is None


def write(path, size):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)


@pytest.fixture
def lib(tmp_path):
    """Laid out as the bug left it, decomposed name and all"""
    right = tmp_path / TURKIYE
    wrong = tmp_path / GARBLED_TURKIYE
    write(right / "Book A" / "a.pdf", 100)
    write(right / "Book B" / "b.pdf", 200)
    write(wrong / "Book A" / "a.pdf", 100)        # a copy
    write(wrong / "Book C" / "c.pdf", 300)        # missing from the right one
    write(wrong / "Book B" / "b.pdf", 999)        # differs: left alone
    sweet = tmp_path / "Sweet Farm"
    write(sweet / "Out There - Ω Edition" / "win.zip", 50)
    write(sweet / unicodedata.normalize("NFD", "Out There - Î Edition") / "win.zip", 50)
    (tmp_path / ".cache.json").write_text(json.dumps({
        "o:c.pdf": {"path": GARBLED_TURKIYE + "/Book C/c.pdf", "sha1": "c"},
        "o:a.pdf": {"path": TURKIYE + "/Book A/a.pdf", "sha1": "a"},
    }))
    return tmp_path


TITLES = [(TURKIYE, ["Book A", "Book B", "Book C"]), ("Sweet Farm", [OMEGA])]


def test_a_dry_run_plans_and_changes_nothing(lib):
    before = sorted(str(p) for p in lib.rglob("*"))
    the_plan = repair.plan(repair.find(str(lib), TITLES))
    assert len(the_plan.merges) == 2
    assert [os.path.basename(m[0]) for m in the_plan.moves] == ["c.pdf"]
    assert sorted(os.path.basename(c[0]) for c in the_plan.copies) == ["a.pdf", "win.zip"]
    assert [os.path.basename(c[0]) for c in the_plan.conflicts] == ["b.pdf"]
    assert the_plan.freed == 150
    assert sorted(str(p) for p in lib.rglob("*")) == before


def test_merging_moves_removes_copies_and_keeps_what_differs(lib):
    the_plan = repair.plan(repair.find(str(lib), TITLES))
    repair.apply(str(lib), the_plan)
    right = lib / TURKIYE
    assert (right / "Book C" / "c.pdf").stat().st_size == 300
    assert (right / "Book A" / "a.pdf").stat().st_size == 100
    assert (right / "Book B" / "b.pdf").stat().st_size == 200
    # Only the file that differs is left in the garbled folder
    leftover = sorted(str(p.relative_to(lib)) for p in (lib / GARBLED_TURKIYE).rglob("*") if p.is_file())
    assert leftover == [GARBLED_TURKIYE + "/Book B/b.pdf"]
    names = [unicodedata.normalize("NFC", n) for n in os.listdir(lib / "Sweet Farm")]
    assert names == ["Out There - Ω Edition"]
    cache = json.loads((lib / ".cache.json").read_text())
    assert cache["o:c.pdf"]["path"] == TURKIYE + "/Book C/c.pdf"
    assert cache["o:a.pdf"]["path"] == TURKIYE + "/Book A/a.pdf"
    # A second pass finds only what was left on purpose
    again = repair.plan(repair.find(str(lib), TITLES))
    assert not again.moves and not again.copies and len(again.conflicts) == 1


def test_nothing_garbled_is_said_plainly(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    (tmp_path / "Plain").mkdir()
    repair.report(repair.plan(repair.find(str(tmp_path), [("Plain", ["X"])])), str(tmp_path), False)
    assert "No garbled folder names found" in caplog.text


def test_the_command_reads_titles_from_humble_and_fixes(lib, monkeypatch, caplog):
    from humblebundle_downloader import cli as cli_module

    class Site:
        def __init__(self, session):
            pass

        def orders(self):
            for bundle, products in TITLES:
                yield bundle, {"product": {"human_name": bundle},
                               "subproducts": [{"human_name": p} for p in products]}

    monkeypatch.setattr("humblebundle_downloader.humble_site.HumbleSite", Site)
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(sys, "argv", ["hbd", "-l", str(lib), "-s", "x", "--fix-garbled-names", "--dry-run"])
    with pytest.raises(SystemExit) as done:
        cli_module.cli()
    assert done.value.code == 0
    assert "Would merge " + GARBLED_TURKIYE + " into " + TURKIYE in caplog.text
    assert "Nothing was changed" in caplog.text
    assert (lib / GARBLED_TURKIYE / "Book C" / "c.pdf").exists()
    monkeypatch.setattr(sys, "argv", ["hbd", "-l", str(lib), "-s", "x", "--fix-garbled-names"])
    with pytest.raises(SystemExit):
        cli_module.cli()
    assert (lib / TURKIYE / "Book C" / "c.pdf").exists()
    assert "Merged " + GARBLED_TURKIYE in caplog.text
    assert len(list((lib / ".hbd-logs").glob("dry-run-*.log"))) == 1
    logs = list((lib / ".hbd-logs").glob("hbd-*.log"))
    assert len(logs) == 1
    assert "Moved " + str(lib / GARBLED_TURKIYE / "Book C" / "c.pdf") in logs[0].read_text()


def test_it_goes_on_its_own(capsys):
    from humblebundle_downloader.cli import parse_args

    with pytest.raises(SystemExit):
        parse_args(["-l", "x", "-s", "y", "--fix-garbled-names", "--reset-cache"])
    assert "--reset-cache cannot go with --fix-garbled-names" in capsys.readouterr().err


def test_a_garbled_folder_with_no_right_one_is_renamed(tmp_path):
    bundle = tmp_path / "Crime Bundle"
    write(bundle / "Quarryâs War" / "quarryswar.pdf", 10)
    pairs = repair.find(str(tmp_path), [("Crime Bundle", ["Quarry’s War"])])
    assert [(os.path.basename(s), os.path.basename(t)) for s, t in pairs] == [("Quarryâs War", "Quarrys War")]
    repair.apply(str(tmp_path), repair.plan(pairs))
    assert (bundle / "Quarrys War" / "quarryswar.pdf").exists()
    assert not (bundle / "Quarryâs War").exists()


def test_each_file_moved_or_removed_is_logged(lib, caplog):
    caplog.set_level(logging.INFO)
    repair.report(repair.plan(repair.find(str(lib), TITLES)), str(lib), True)
    assert "Would move {0} to {1}".format(
        lib / GARBLED_TURKIYE / "Book C" / "c.pdf", lib / TURKIYE / "Book C" / "c.pdf") in caplog.text
    assert "Would remove {0}".format(lib / GARBLED_TURKIYE / "Book A" / "a.pdf") in caplog.text
    caplog.clear()
    repair.apply(str(lib), repair.plan(repair.find(str(lib), TITLES)))
    assert "Moved {0} to {1}".format(
        lib / GARBLED_TURKIYE / "Book C" / "c.pdf", lib / TURKIYE / "Book C" / "c.pdf") in caplog.text
    assert "Removed {0}, a copy".format(lib / GARBLED_TURKIYE / "Book A" / "a.pdf") in caplog.text
