from humblebundle_downloader.formatting import plural, were


def test_plural():
    assert plural(1, "file") == "1 file"
    assert plural(0, "file") == "0 files"
    assert plural(3, "file") == "3 files"
    assert plural(1, "copy", "copies") == "1 copy"
    assert plural(2, "copy", "copies") == "2 copies"
    assert were(1) == "was" and were(2) == "were" and were(0) == "were"
