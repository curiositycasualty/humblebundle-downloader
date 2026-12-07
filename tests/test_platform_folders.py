from humblebundle_downloader.platform_folders import folder_for, without_platform_folder


def test_folders_by_platform():
    assert folder_for("ebook") == "Books"
    assert folder_for("EBOOK") == "Books"
    assert folder_for("audio") == "Audio"
    assert folder_for("video") == "Video"
    for platform in ("windows", "mac", "linux", "android", "asmjs", "", None):
        assert folder_for(platform) == "Software"


def test_without_platform_folder():
    assert without_platform_folder("Books/B/P/f.pdf") == "B/P/f.pdf"
    assert without_platform_folder("B/P/f.pdf") == "B/P/f.pdf"
    assert without_platform_folder("Books") == "Books"
