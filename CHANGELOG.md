# Changelog

## [1.13.3] - 2026-12-29

### Added
- Series named `Saga - 01 - Book title` (or `Saga - 01`) continue on their own, even when each book has a different title

## [1.13.2] - 2026-12-28

### Changed
- README: how audiobooks came to be part of pocketcli

## [1.13.1] - 2026-12-28

### Changed
- One installer, `install.sh`, for Linux and macOS: works with `curl | bash` or from a clone, asks for `sudo` only when something is missing, and can uninstall
- Can be installed with `pipx` or `uv tool install`
- Shorter, cleaner README

### Fixed
- The installers no longer add unused packages (`rich`, `click`), install into the system Python with `--break-system-packages`, or add the `pocketcli-update` alias

## [1.13.0] - 2026-12-28

A much better audiobook and listening player. This release sums up 1.12.0 to 1.12.5; details below.

- **Audiobooks**: speeds from 0.5x to 3.0x in 0.1 steps, remembered per file or podcast, chapter list, time left, sleep at end of chapter, smart rewind, series that continue on their own, `pocketcli upload`
- **Up Next**: autoplay, add episodes and files, reorder, shuffle and clear
- **Sync**: follows progress made on other devices and no longer overwrites it while paused
- **Control**: `pocketcli play | pause | next | seek | status`, media keys through mpv-mpris
- **Interface**: History tab, stars, volume and voice boost, `terminal` theme, keys grouped by use, layout that follows the terminal size

## [1.12.5] - 2026-12-28

### Changed
- Keys are grouped by use (Playback, Sound, Episodes and files, Up Next, Getting around); `?` shows two columns on wide terminals and one scrolling column on narrow ones
- The bottom bar shows the few keys that matter on the current tab, and as many as fit
- The layout follows the terminal size: titles use the free width, side columns and the player panel shrink, and tabs collapse to numbers

### Fixed
- Lines no longer wrap or spill out of menus in small terminals

## [1.12.4] - 2026-12-28

### Added
- `a` / `A` add uploaded files to Up Next from the Files tab
- Up Next tab: `K` / `J` move an item, `R` shuffles and `X` clears the queue; the current item stays first

### Changed
- `←` jumps back 15 seconds, as the web player does; `→` still jumps forward 30

## [1.12.3] - 2026-12-28

### Added
- `C` opens the chapter list; the player shows the time left in the chapter and in total, at your speed
- Sleep timer: end of chapter
- When a numbered book ends, the next one in the series starts
- `pocketcli upload` and `pocketcli files`; the Files tab shows the space used
- The book you play becomes the current item of Up Next, so the phone and web show it

### Changed
- Speeds go from 0.5x to 3.0x in 0.1 steps, and each uploaded file remembers its own
- Resuming backs up more the longer you were away (up to 30 seconds)
- A book is never followed by a podcast

### Fixed
- While paused, the position was sent again every 30 seconds and on quit, which could undo what you had listened to on another device
- Playing a file, or resuming after a pause, could continue from an old position when another device had moved on

## [1.12.2] - 2026-12-28

### Added
- `pocketcli play`, `pause`, `toggle`, `next` and `seek` control the running player; `pocketcli status --watch` prints each change
- The speed is remembered for each podcast (on this computer)
- `terminal` theme, which uses the terminal's own colors; user themes can name them too
- Podcasting 2.0 chapters, for episodes whose audio has none
- The JSON status includes the volume

## [1.12.1] - 2026-12-28

### Added
- When an episode ends, the next item in Up Next starts; `c` turns this off
- `m` marks an episode or file as played or not played
- `+` / `-` set the volume (up to 150%), `M` mutes, `v` boosts quiet voices

### Changed
- Episode lists are newest first, whatever order the feed uses

### Fixed
- With skip silence on, stopping mpv from outside marked the episode as played
- Episodes played from Up Next started at the beginning, and the list showed no length: the saved position is now read
- Items shorter than 30 seconds showed as played before being started

## [1.12.0] - 2026-11-06

### Added
- **History tab** (`8`): your Pocket Casts listening history, most recent first
- `s` stars or unstars the selected episode; starred episodes show `★` in every list. The episode's played status is sent along, so starring never resets it
- `pocketcli status` prints what the running player is doing in one line, and `pocketcli status --json` as JSON, for status bars and desktop widgets
- Media keys and MPRIS widgets work through [mpv-mpris](https://github.com/hoyon/mpv-mpris) when it is installed; pausing or resuming from outside pocketcli is synced to Pocket Casts like `Space`

### Changed
- Stopping mpv from outside (for example MPRIS Stop) shows "Stopped" instead of an error

## [1.11.3] - 2026-11-06

### Added
- Playing an episode records it in your Pocket Casts listening history, so it shows up on your other devices as the apps do
- `/` in an episode list also searches episode descriptions
- Speeds of 2.5x and 3.0x

### Fixed
- Descriptions showed HTML entities as text (`&amp;`, `&#8217;`, `&nbsp;`) and joined words across paragraphs
- Titles with emoji or CJK characters pushed the right-hand column (podcast, progress, author) out of line
- An uploaded file in Up Next took its length from the Up Next entry, which can be wrong, instead of from the Files list

## [1.11.2] - 2026-11-06

### Fixed
- Titles, descriptions, chapters and search results from feeds could carry terminal control sequences and line breaks into the screen; they are now stripped before drawing
- Starting the player with stdin or stdout redirected now stops with a clear message instead of a curses error
- Saving the position of an uploaded file showed "Sync failed: Expecting value" even though Pocket Casts had saved it: that endpoint answers with an empty body
- An uploaded file whose Pocket Casts duration is wrong (an audiobook of 13:37:31 listed as 13:37) now takes the length mpv measures; a duration shorter than the saved position is not shown
- Before resuming, the player panel showed 0% completed; it now shows the saved progress, and the "press space" hint no longer overlaps long times

## [1.11.1] - 2026-10-08

### Added
- **Up Next**: what you play becomes the current item of your Pocket Casts Up Next, so other devices follow along
- **Up Next tab** (`7`): the queue in order; `Enter` plays (episodes and uploaded files), `x` removes
- `a` / `A` add the selected episode to the end of Up Next or right after the current one
- **Key registry**: one table drives key handling, the `?` keymap, the on-screen hints and the README tables
- `Home` / `End` and `g` / `G` jump to the top or bottom of a list; `r` reloads it
- Theme, speed and skip silence are remembered between runs
- `pocketcli --keys`, `--version`, `--logout` and `--help`

### Changed
- Skip silence (`S`) applies right away to what is playing
- Starting playback and startup no longer freeze the UI
- Resuming backs up 5 seconds; a position inside the first 15 seconds starts over
- Sync failures are shown in the status bar instead of being dropped silently
- The keymap and theme overlays scroll, and the tab bar shortens itself, to fit small terminals
- The auth token file is written with mode 0600
- One mpv socket per instance under `$XDG_RUNTIME_DIR`, so two instances can run at once

### Fixed
- Episode progress did not reach Pocket Casts: it was posted to an endpoint that answers 404, and under the RSS `guid` instead of the Pocket Casts episode UUID
- A stream that failed to start, or mpv dying mid-episode, marked the episode as played
- The position could read as 0:00 and then be synced as 0 when pausing
- Themes showed dark blue and dark green text in Konsole
- `q` quit the app with the keymap or theme overlay open, and could not be typed in the search boxes
- `Esc` took a full second to register
- The sleep timer resumed playback if it fired while already paused
- Quitting with Ctrl-C skipped the final position sync
- An expired login now says so instead of showing a raw HTTP error

## [1.9.1] - 2026-06-10

### Fixed
- Skip silence no longer stops playback — `stop_periods=-1` prevents mpv from halting when silence is detected at end of audio segments
- Restored `lavfi=[...]` wrapper required by mpv for ffmpeg audio filters

## [1.9.0] - 2026-06-10

### Added
- **Login screen redesign** — full ASCII art header with `POCKET` in orange/red and `CLI` in matrix green
- **Blinking cursor** — `█` pulses at the end of `CLI` until the user presses any key
- **Rotating taglines** — one of five taglines shown randomly on each login
- **Login retry** — wrong password shows `Invalid credentials. Try again.` inline and re-prompts
- **"press any key" hint** — shown below separator during blink phase; disappears when email prompt appears

### Changed
- `import random` moved to top-level imports
- `curses_login` fully documented with docstring and section comments
- `endwin()` wrapped in try/except to prevent crash on login error

### Fixed
- First keypress during blink phase no longer consumed — printable chars prepended to email input
- Duplicate lazy `from datetime import datetime` removed

## [1.8.1] - 2026-06-10

### Fixed
- Files tab now uses natural sort (001, 002... DCC8, Drew, Fred)
- Natural sort applied in both `load_files` and `_load_last_played`

## [1.8.0] - 2026-06-09

### Added
- **Sleep timer** — press `z` for 5/15/30/60 min options; navigated with `↑↓` and `Enter`
- **Sleep countdown** — `Sleep: 14:32` right-justified in player bar
- **Cancel timer** — press `z` again to cancel from the same menu
- **Theme colors in lists** — items use theme `fg` and `info` colors throughout

### Changed
- Sleep timer pauses mpv and syncs position when it fires
- Discover list title and author respect theme colors

## [1.7.0] - 2026-06-06

### Added
- **Tab navigation** — `Tab`/`Shift+Tab` cycles focus between content, tab bar, sub-menu
- **Discover sub-menu** — `←` `→` between Trending/Popular/Featured; `Enter` loads list
- **Curated lists** — Trending, Popular, Featured from `lists.pocketcasts.com`
- **Delete file from cloud** — press `x` in Files tab
- **Smart delete confirmation** — single confirm for played, two-step for unplayed/in-progress

### Fixed
- Cursor scroll bug with player active (`player_h` mismatch)

## [1.6.1] - 2026-06-06

### Fixed
- Subscribe resolves real Pocket Casts UUID (fixes 400 Bad Request)

## [1.6.0] - 2026-06-06

### Added
- **Discover tab** — search and subscribe via iTunes
- **Subscribe/Unsubscribe** with confirmation

### Changed
- Background threads for all data loading
- 271 fewer lines overall

## [1.5.0] - 2026-06-05

### Added
- 20 built-in TOML themes, truecolor support, user themes

## [1.4.0] - 2026-06-05

### Added
- Theme selector, key badge UI

## [1.3.0] - 2026-06-05

### Added
- Keymap overlay, background threading

## [1.2.0] - 2026-06-05

### Added
- Chapters, episode descriptions, search, skip silence

## [1.0.0] - 2026-06-05

### Initial release
