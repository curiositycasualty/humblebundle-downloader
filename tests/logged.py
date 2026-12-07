"""Where a test's log lines would have gone: the screen, or the run log
file only (see humblebundle_downloader/logs.py)"""
from humblebundle_downloader.logs import FileOnly


def on_screen(caplog):
    """Messages the terminal would show"""
    return [r.getMessage() for r in caplog.records if FileOnly().filter(r)]


def in_log_file_only(caplog):
    """Messages kept in the run log file and off the screen"""
    return [r.getMessage() for r in caplog.records if not FileOnly().filter(r)]


def in_log_file(caplog):
    """Every message: the run log file keeps them all"""
    return [r.getMessage() for r in caplog.records]
