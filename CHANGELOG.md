# Change log


## 0.6.0

The interface is new, and the engine underneath no longer draws anything itself.

- Run in a terminal, hbd now shows a live interface (built with Textual) in place of the old
  progress block: a status line, a row per download in your progress style and in colour, the
  totals, and a scrolling log. When the run ends the terminal is handed back with the warnings,
  errors and summary printed in it, and anything meant for stdout. There is nothing to turn on:
  run in a terminal, you get it. Piped, redirected or run from cron, hbd prints plain log lines as
  before
- Ctrl+C (or q) stops tidily, as before; a second press quits at once, after handing the
  terminal back. A stop from the interface gets the same `--exit-timeout` wait as a Ctrl+C
- `--progress` is accepted and does nothing, so existing commands keep working. The single
  `\r` bar for one download at a time is gone with the old display
- The sl train scenes and `--train-per-download` are removed. The one line `train` style stays
- A connection that cannot be made (no network, a proxy, Humble down) ends the run with one line
  saying why, not a traceback
- For anyone using hbd as a library: `DownloadLibrary` no longer takes `progress_bar`,
  `progress_style` or `train_per_download`. It takes a `listener` (see `events.py`) and tells it
  what happens; `request_stop()` and `force_stop()` stop a run from any thread, and a stopped run
  raises `RunStopped`, a `SystemExit` with status 130
- Code: the display, the formatting helpers and the run's live state moved out of
  `download_library.py` into `events.py`, `formatting.py`, `run_state.py`, `rich_bars.py` and
  `tui.py`
- Each run keeps its whole log in `<library>/.hbd-logs/`, the newest 20 runs' worth, and says
  where at the end. Dry runs keep none; `--no-log-file` turns it off. Query strings (download
  tokens) are taken out of every url in every log line, in the file and on screen
- An item's formats are sized up at the same time when `-f largest` (or the fallback) has to
  compare them, so an item in four formats costs one round trip rather than four. Every thread
  but the walk's own now has a connection of its own, whatever `-j` is
- Live controls in the interface: **p** pauses and resumes every download, **s** skips one for
  this run (keeping what it has, for the next run to carry on from, and not counting it as a
  failure), and **+** / **-** change how many download at once, starting more workers as needed
  and taking over from `-j auto`
- `hbd -l <library> --verify` checks every file against the checksum recorded when it was
  downloaded, offline and without a cookie, and lists anything changed or missing. Downloads now
  record their path in the library, and a sha1 even when Humble lists no checksum
- `hbd --diagnose` checks each step a run depends on (the site, the cookie, signing in, the
  site's actions, a bundle page, signing a url, the download server) and says which work, in a
  report safe to share
- Settings in `~/.config/hbd/config.toml` (or `HBD_CONFIG`, or `--config`): any long option
  as a default, with the command line winning. Unknown keys are errors that name them; `--verify`,
  `--diagnose` and `--dry-run` cannot be set there. A cookie kept there gets a warning if others
  can read the file
- `--reset-cache` starts a run from an empty cache, setting the old one aside as
  `.cache.json.reset-<date>.bak` rather than deleting it; files already on disk are recorded again,
  not downloaded
- Files Humble lists with a folder in front of their name (`abramsbooks/book.epub`, as in the
  Abrams ComicArts bundle) download again: the url is looked up under the name as listed, and
  failing that under the bare name when only one file has it. They are still saved under the bare
  name. A file with no signed url is reported as that, not as "no answer from the server"
- Downloads give up on a connection that has sent nothing for 60 seconds (30 to connect) and pick
  up where they were. There was no timeout at all, so a connection that went quiet, after the
  computer slept or the network changed, held its download and its slot for as long as the
  operating system kept it alive: hours, overnight. Requests to Humble's site get a timeout too
- The log file says where each run's time went: per file, the wait for a slot, connecting,
  transferring, stalls with no data and finishing (including any wait on the cache); every
  reconnection, with why and what the server answered; slow cache saves; throughput once a minute;
  and when the computer was asleep, which is also shown on screen
- Titles outside ASCII are read as the UTF-8 Humble sends. Humble's pages carry no charset, so
  `requests` decoded them as Latin-1 and every such title came out garbled ("Ω" as "Î©",
  "Türkiye" as "TÃrkiye"), putting its files in a second, wrongly named folder and downloading
  them again. It also put the byte counts of text rows out, which could lose the rows after one
- A folder already on disk under another Unicode spelling of its name (macOS and some network
  drives store names decomposed, then may not find them by the composed form) is used as it is,
  rather than failing with "Cannot create a folder: File exists" on every run
- Errors about folders and files on disk give the full path, and say which part of it is in the
  way when a file sits where a folder should be
- Downloads read 64 KiB at a time rather than 4 KiB, which costs a fraction of the Python per byte,
  and the log file splits each download's time between waiting on the network and writing to the
  drive, per file and once a minute, so a speed ceiling shows which of the two it is
- A run no longer hangs after its last download. When the walk finished, each worker was sent a
  sentinel by a put that gives up on a full queue, and the queue is usually full then; a worker
  left without one waited for work forever, keeping the run open with nothing happening and
  nothing said until Ctrl+C. Workers now also stop at an empty queue once everything is queued
- A minute with nothing downloading says what the run is waiting on (files queued, slots in use,
  workers, the walk, a pause, Humble holding off), and the status line counts the files waiting
  to start and says "Finishing up" once nothing is left
- `--fix-garbled-names` merges the folders the decoding bug gave garbled names into the right ones
  beside them: moving what is missing, removing copies, leaving files that differ, and pointing
  the cache at the right paths. `--dry-run` shows what it would do
- Resuming checks that the server's answer really is the rest of the same file: that it starts
  at the byte asked for, is the same version, and is the same size as before (now kept beside
  the part file). Anything else means starting the file again, rather than appending something
  that only fails its checksum once it is all downloaded. Each resume's request and answer go
  to the run log
- Re-reading a resumed file's earlier bytes, to check the finished file, is said in the log
  when there is much of it, shows in what an idle run is waiting on, and stops when asked
- Averages for resumed files count only what that run downloaded, and say how much came from
  an earlier run. The run total says how much failed a checksum and was downloaded again
- Smallest files start first, among those waiting, so a few large ones no longer hold every
  slot while small ones wait
- `--by-platform` puts files under `Books` (ebooks and comics), `Audio`, `Video` or `Software`
  (games and the rest) by the platform Humble gives each, item by item. Files already downloaded
  are moved into place as a run reaches them, and back out when it is turned off
- `--reorganize` moves the whole library into the chosen layout and downloads nothing, taking each
  item's whole folder along (older versions, formats not chosen), and says what it left behind
- `--fix-garbled-names` also renames a garbled folder that has no rightly named one beside it
- Every file moved (by `--reorganize`, a run with `--by-platform`, or `--fix-garbled-names`) is
  listed in the run log with its full old and new paths; a dry run shows them on screen instead
- The run log also names each file adopted into the cache, each partial download removed (and
  why), each emptied folder removed, files skipped as already handled through another order,
  refused download links, unusable bundle pages and quiet request failures. With skip lines
  hidden from the screen, they still go to the log file
- No more log levels: `HBD_LOGLEVEL` is gone. Everything hbd says is shown and kept in the run log,
  or kept in the run log only when there would be too much of it for the screen
- Dry runs keep a log too, named `dry-run-<date>.log` and kept apart, so they never push out a
  real run's log
- Files no longer move back and forth between platform folders on every run. Each bundle's layout
  is worked out before any file is placed: a file Humble lists under several platforms goes to the
  first of Books, Audio, Video and Software, and two items with one name (a game and its
  soundtrack) no longer sweep each other's files away. `--reorganize` checks the disk rather than
  trusting the cache's record of where a file is
- New dependencies: rich and textual (and tomli on Python 3.10)


## 0.5.0

- Bundle pages are read four at a time, ahead of the bundle being checked, each reader with a
  connection of its own. Bundles are still checked in library order. Items missing from their
  bundle's page, which are read one request each, are read four at a time too
- Every run ends by saying how long it took, and how much it downloaded at what average speed:
  `Took 1h 02m 03s, downloading 13.19 GiB at 3.63 MiB/s on average`. Interrupted and failed runs
  say it too
- The README lists the platform names `--platform` takes, as the rebuilt site uses them
- A listed checksum of an empty file, which Humble gives for some files, is treated as no checksum
  rather than one no download could match. Those files were downloaded again and again until the
  retries ran out, and then reported as failed
- A file that fails its checksum with the same wrong bytes twice is given up on there and then,
  rather than downloaded again for every remaining retry
- `largest` can be given to `--prefer-format`: `-f largest` takes the biggest file of each item
  whatever its format, and `-f cbz largest` the `.cbz` if there is one, otherwise the biggest.
  Sizes are judged by what the server sends, as for the fallback
- `--prefer-format`'s fallback, when none of the preferred formats is offered, now takes the
  largest file by what the server sends, asking with one `HEAD` per format, rather than by
  Humble's listed sizes, which for regenerated files are the old ones
- Files Humble now sends much smaller than the one on disk (under 75% of its size) no longer replace
  it: Humble regenerated most of its catalogue in November 2026, and many files came out far more
  compressed, with the originals no longer offered anywhere, torrents included. A run keeps such a
  file rather than downloading over it, even when it matches nothing in the listing, and `--update`
  keeps it rather than demoting it to a dated copy. `--accept-smaller` turns this off. Affected
  files, and new downloads much smaller than their listing, are named at the end of the run and
  kept in `.hbd-smaller-than-listed.tsv` in the library
- The worm now eats the apple at the end, as the mouse does the cheese
- Fixed `--update` crashing on a changed file with no extension, and on a path with a dot in a
  folder name, when keeping the previous version beside the new one
- Added `--vault`, for the subscriber vault that replaced the Trove: its games download into a
  `Humble Vault` folder, signed through the vault's own server action. `--trove`, which meant only
  the Trove, now means only the vault
- Fixed reading the site's pages losing data. Text rows in the stream carry their length in bytes
  and are followed directly by the next row, with no newline; the page was read a line at a time,
  so every row after a text row went missing. On the library page that was the whole vault, and on
  a bundle page with descriptions it could push items onto the slower one-page-per-item fallback
- A file stopped part way by Ctrl+C is now kept as `<file>.part`, with a `<file>.part.json` noting
  which version of the file it came from, and the next run carries on from where it stopped instead
  of downloading it again from the start. It asks for the rest only if the file is unchanged
  (`If-Range`), starts again if not, and checks the whole file's checksum at the end as before. A
  file that failed rather than stopped is still thrown away. The note is written as each transfer
  starts, so files left by a second Ctrl+C can be carried on from too
- A run that could not download some files now lists them at the end, with why, and exits `1`
  instead of `0`, so a script or scheduled job can tell it from a clean run. A file the server
  answers 404 or similar for was skipped silently before, at debug level. Interrupted runs still
  exit `130`, and files a stopped run did not get to are not counted as failures
- The cache is now written at most every five seconds, and once more when the run ends however it
  ends, instead of being rewritten in full and flushed to disk after every file. Over a large
  library that was gigabytes of writes, with every other download waiting on each one. A run killed
  outright loses at most those few seconds of entries, for files that are complete on disk and are
  recognised on the next run
- Fixed every download failing its checksum against the rebuilt site. Humble's listing gives the
  size and checksums of an older version of many files than its servers now send, so each new
  edition was rejected and downloaded again until it ran out of retries, and nothing was saved. A
  file that arrives complete at a different size from the listing is now kept as a newer version,
  with its own checksum recorded and a warning; one at the listed size that does not match is still
  treated as damaged. Files on disk that are such newer versions are recognised with one `HEAD`
  request instead of being downloaded again
- Added `--print-checksums`, which prints the sha1 Humble lists for each file to be downloaded in
  the format `shasum -c` reads, with or without `--dry-run`
- The mouse now reaches the cheese at 90% and eats it over the last tenth, until at 100% there is
  none left
- Styles that leave the bar at 100% now also enter it: at 0% the track is empty, and from 1% the
  front of the train, bike, fish and so on comes in from the left. The arrow flies in too; the mouse
  and worm set out from the start of the bar as before
- Added nine progress styles: `rocket`, `runner`, `duck`, `car`, `comet` and `ufo`, which leave the bar
  as the file completes, and `mouse`, `arrow` and `worm`, which arrive at the cheese, the target and
  the apple at the end of it
- The train now runs into its tunnel, and the fish and snail off the end of the bar, at 100%, as the
  light cycle does, instead of stopping at the end. `bars` and `blocks` just fill
- Added `-j auto`: start at 4 downloads at once and find the fastest number while the run goes,
  up to 16. It adds two at a time while that makes the total at least 10% faster, takes a step back
  as soon as one does not, and halves when throttled; it only learns while every slot is busy.
  Changes are logged with their reason, the totals line shows the current number, and the run ends
  by naming the fastest it saw
- Every file now gets one line when it is over, with its size, time and average speed: `Downloaded <file>: <size> in <time>, avg <speed>`, or for one stopped by Ctrl+C, how far it got,
  `Stopped <file> at <n>% (<done> of <size>) after <time>, avg <speed>`. This is shown with or
  without `--progress` and with `-j 1` too, where previously nothing was said when a file finished
  one at a time and a stopped file was only mentioned at debug level
- Added a `cycle` progress style: a light cycle racing across the grid, leaving a wall of light behind it,
  and riding off the end of the bar as the file completes
- A second Ctrl+C now always quits, even with downloads in flight. It used to be handled in
  Python, which meant waiting for the main thread and taking the terminal lock first; with the
  progress display up, a thread holding that lock could keep either press from getting through.
  After the first press, the second is left to the operating system, which ends the process at
  once. The progress display also gives up after two seconds when a run is leaving, rather than
  waiting on a stuck terminal
- Added a `train` progress style. Each download's train runs along its rails into a tunnel at the
  end of its bar, and the totals get the little train from sl (Toyoda Masashi's, under sl's
  licence) crossing the screen into a tunnel as the run completes. `--train-per-download` gives
  every download its own sl train when the terminal is tall enough, stepping down to fewer trains,
  then none, as it gets shorter
- The first Ctrl+C now waits up to five minutes for a stuck transfer by default, up from ten
  seconds. Moving transfers still stop at their next chunk; `--exit-timeout` still overrides it and
  a second Ctrl+C still quits at once
- Works with Humble's rebuilt website. The json api the tool was built on (`/api/v1/user/order`,
  `/api/v1/order/<key>`) answers 404 since the 2026 rebuild, so nothing could be downloaded at all.
  The library is now read the way the website reads it, through its server actions, which are found
  by name in the site's own scripts at the start of each run rather than written into the tool: their
  ids change with every deploy, and did while this was being written
- Download urls are asked for just before each file is downloaded, by the worker about to download
  it, rather than all up front. They expire after about a day, and a large library takes longer than
  that. A url that is refused is asked for again, once
- A run that finds itself signed out, at the start or part way through, now stops with a message
  saying so and a non-zero exit, instead of finishing as though the library were empty
- Files already on disk where the run would put them, at exactly the size the site lists, are now
  recorded in the cache rather than downloaded again. Without this, upgrading would have meant
  downloading a whole library a second time, because the rebuilt site's bundle ids match no existing
  cache entry. The first `--update` to reach such a file records the server's date for it instead of
  treating the missing date as a change
- `--session-auth` also accepts a whole cookie header (`name=value; ...`), for when the session
  cookie is not `_simpleauth_sess`
- `--keys` now takes bundle ids from library page urls (`/home/library/<id>`); the old purchase keys
  do not exist on the rebuilt site
- `--trove` stops straight away with an explanation: the Trove was removed from the site, and its
  endpoints answer 404. The code for it has been removed
- Added `--hide-skipped` to turn off the line logged for every file a filter passes over, which is
  most of the output on a run that filters most of a library out. The lines drop to debug rather
  than disappearing, and orders that could not be read are still reported as errors
- Added `--exit-timeout` to set how long the first Ctrl+C waits for downloads in flight before
  quitting anyway, which was fixed at ten seconds. `0` quits straight away, and a second Ctrl+C
  still ignores it entirely
- Downloads are now checked against the checksum the api reports, hashed as they stream so there is
  no extra pass over the data. A file that does not match is discarded and downloaded again from
  scratch rather than resumed, and one that never matches is left out of the library and the cache.
  `sha1` is preferred over `md5`, the result is recorded in `.cache.json`, items with no checksum
  are unaffected, and `--no-verify` turns it off
- A resumed transfer now carries `If-Range`, so the server hands back the whole of a file that
  changed rather than a slice of it. Without that, a file re-generated upstream mid-transfer had its
  new second half stitched onto the old first half, producing a file of exactly the right length and
  entirely the wrong contents
- A purchase key given more than once, or returned more than once by the library page, is now used
  once. Previously the whole order was walked again, and in parallel the same file could be queued
  twice before the first copy finished, leaving two workers writing one `.part` at the same time
- The library path is now checked before the run starts: created if missing, and refused with one
  clear line if it cannot be created or written to. Previously an unusable path was first noticed
  by a worker thread partway through a run, as a traceback repeated once per file
- A library folder that disappears mid-run, which on an external or network drive means it was
  unmounted, now stops the run. `os.makedirs` would otherwise rebuild the folder tree inside the
  empty mountpoint and fill the boot disk instead
- Added `--dry-run`/`-n` to report the number of files and total size of a download before
  downloading anything, broken down per bundle
- Added `--print-urls` to print the url of each file being collected to stdout, one per line
- Ctrl+C now stops a run reliably. The first press asks transfers to wind up, which they notice
  between chunks rather than at the end of the current file, cleans up partial downloads and exits
  `130`; the second press quits immediately whatever state things are in. A transfer wedged
  somewhere uninterruptible is given ten seconds before the run leaves without it. Interrupted runs
  previously exited `0`, and a Ctrl+C arriving while waiting on downloads escaped as a traceback
- `--progress` now gives each parallel transfer its own line, repainted in place, with a muncher
  animating along the bar, plus a totals line underneath. One reporter thread owns the block, so
  concurrent transfers cannot shred each other's output; slots are stable so finished transfers do
  not make the other rows jump; and nothing is drawn when output is not a terminal, or when the
  terminal is too small for the block, which falls back to a single summary line
- Added `--progress-style` to pick the muncher: `fish`, `snail`, `bars` or `blocks`. They live in
  the new `progress_styles` module, a plain dict with no imports, so adding your own is easy
- Interrupted transfers now resume with an http `Range` request instead of starting over. Support
  is detected rather than assumed: a `206` appends to what was already fetched, a `200` means the
  server ignored the request and the file restarts. Content is written to `<file>.part` and moved
  into place only once complete, so a partial transfer can never be mistaken for a finished file
  and an existing copy survives a failed re-download
- Connection errors and 5xx responses are now retried with exponential backoff (`--retries`,
  default 5). A `429` pauses every worker for the duration of the server's `Retry-After`, rather
  than backing off one worker while the rest keep going, and the run reports how often it was
  throttled
- Requests now identify as `humblebundle-downloader/<version>` instead of `python-requests`
- Downloads now run 4 at a time by default. `--jobs`/`-j` sets the number, `--no-parallel` goes
  back to one at a time and overrides `--jobs`. The cache write is locked, each worker gets its own
  session, and `--progress` draws the per-file bar only when sequential, reporting each file once
  on completion otherwise
- Added `--prefer-format`/`-f` to keep a single format per item, trying the given extensions in
  order and falling back to the largest available file when none of them are present
- Fixed `_process_download` always reporting success: a `return True` in its `finally` block
  swallowed the `return False` from the failure path, so a failed download looked like a completed
  one to its caller
- Fixed a crash (`KeyError: 'product'`) when the order api returns anything other than an order,
  for example an authorization error. Such an order is now reported with the reason and skipped,
  and the rest of the library still downloads
- Fixed the test suite calling `_should_download_file_type`, which was renamed to
  `_should_download_ext`


## 0.4.3

- Added support for asm games ([#75](https://github.com/xtream1101/humblebundle-downloader/pull/75))


## 0.4.2

- Added public docker image
- New version just to make sure the updated ci/cd pipeline is working, no code changes in this release


## 0.4.1

- Fixed crash when missing cli args ([#48](https://github.com/xtream1101/humblebundle-downloader/pull/48))
- Updated the Trove url ([#59](https://github.com/xtream1101/humblebundle-downloader/pull/59))
- Using [pre-commit](https://pre-commit.com/) hooks for formatting and linting
- Moved from setuptools to poetry for packaging


## 0.4.0

- Deprecate the `download` argument. It is no longer needed since that is the only action that can be taken


## 0.3.4

- Merged in [PR 35](https://github.com/xtream1101/humblebundle-downloader/pull/35) to fix some trove games not downloading


## 0.3.3

- Fixed crashing when file is missing on humblebundle
- Updated cookie info in readme
    - Supports passing in the cookie value of `_simpleauth_sess` by using `--session-auth`


## 0.3.1

- Added support for netscape cookies


## 0.3.0

- pip install now requires python version 3.4+
- `--trove` will only download trove products, nothing else
- Filtering flags now work when downloading trove content


## 0.2.2

- Confirm the download is complete by checking the expected size to what downloaded
- Fixed the platform filter


## 0.2.1

- Fixed include & exclude logic being switched in v0.2.0


## 0.2.0

- Added **Humble Trove** support _(`--trove` to also check/download trove content)_
- Now by default only new content is downloaded. Use `--update` to also check for updated content


## 0.1.3

- Fixed re-downloading for real this time
    - Only use the url last modified time as the check for new versions


## 0.1.2

- Stop using md5 & sha1 hashes to check if file is unique (was creating duplicate downloads of the same file)
- Strip periods from end of directory & file names
- Rename older versions of a file before download the new one


## 0.1.1

- Delete failed downloaded files


## 0.1.0

- Filename saved is now the original name of the file
- key used in cache is different due to changing the file name
    - _this may result in duplicate downloads if you have run the older version_
- Support for downloading a single Bundle/Purchase by using the
  flag `-k` or `--key` and getting the key from the url of a purchase


## 0.0.8

- gen-cookies now works with SSO feature and 2FA logins
- Added `--include` & `--exclude` cli args to filter file types


## 0.0.7

- Replace `:` with `-` in filenames
- Ignore items that do not have a web url


## 0.0.6

- Started change log
- Added more detail to readme
- Removed the use of f-strings to support more python versions
- Fixed bug where folders and files were only a single letter
