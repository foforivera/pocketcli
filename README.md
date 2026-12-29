<div align="center">

# pocketcli

**Pocket Casts in your terminal.**

Podcasts and audiobooks, in sync with your phone. No browser, no Electron.

![Linux](https://img.shields.io/badge/Linux-supported-2ea44f?logo=linux&logoColor=white)
![macOS](https://img.shields.io/badge/macOS-supported-2ea44f?logo=apple&logoColor=white)
[![AUR](https://img.shields.io/aur/version/pocketcli?logo=archlinux&label=AUR)](https://aur.archlinux.org/packages/pocketcli)
![Python](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

[Install](#install) · [Features](#features) · [Keys](#keys) · [Audiobooks](#audiobooks) · [Themes](#themes)

</div>

```text
 P O C K E T C L I
 [1]  [2]  [3]  [4]  [5] Files  [6]  [7]  [8]
─────────────────────────────────────────────────────────────────────────────────
 ● A Field Guide to Rivers.m4b                       8:10:00/8:10:00  2026-11-17
 ◐ Book 01 - Ada Byron - The Long Orbit.m4b         4:12:00/11:23:20  2026-11-20
 ○ Book 02 - Ada Byron - The Return Signal.m4b              10:36:40  2026-11-19
 ○ Book 03 - Ada Byron - Last Light.m4b                     12:15:00  2026-11-18
 ◐ Night Walks.mp3                                     33:00/1:30:00  2026-11-16

  Enter play   a/A up next   m played   x delete   ? keys   q quit
```

> Because sometimes you just want to listen to podcasts without opening a browser, a PWA, an Electron app, and accidentally 47 Chrome tabs.

## Install

**Arch, CachyOS, EndeavourOS, Manjaro**

```bash
paru -S pocketcli
```

**macOS and other Linux**

```bash
curl -fsSL https://raw.githubusercontent.com/foforivera/pocketcli/main/install.sh | bash
```

Then run `pocketcli` and log in with your Pocket Casts account.

The script installs what is missing (mpv, Python 3.10+, `httpx`) with Homebrew, apt, dnf, pacman or zypper, and puts `pocketcli` in `~/.local/bin`. It asks for `sudo` only if a system package is missing. You can [read it](install.sh) before running it. On macOS you need [Homebrew](https://brew.sh) first.

To update, run the same command again (`paru -Syu pocketcli` on Arch).

<details>
<summary><b>Other ways: pipx, from a clone, uninstall</b></summary>

With [pipx](https://pipx.pypa.io) or [uv](https://docs.astral.sh/uv/), after installing mpv yourself:

```bash
pipx install git+https://github.com/foforivera/pocketcli
```

```bash
uv tool install git+https://github.com/foforivera/pocketcli
```

From a clone:

```bash
git clone https://github.com/foforivera/pocketcli
cd pocketcli && bash install.sh
```

Uninstall what the script installed:

```bash
curl -fsSL https://raw.githubusercontent.com/foforivera/pocketcli/main/install.sh | bash -s -- --uninstall
```

**Windows:** use it inside WSL. Native Windows has no `curses`.

</details>

## Features

| | |
|---|---|
| **Sync** | Your position goes to Pocket Casts every 30s, on pause and on exit, and follows what you did on other devices |
| **Audiobooks** | 0.5x to 3.0x, remembered per book · chapter list · time left · series that continue on their own · uploads from the terminal |
| **Listening** | Skip silence · voice boost · volume up to 150% · sleep timer · smart rewind when you come back |
| **Queue** | Autoplay from Up Next · add, reorder, shuffle and clear |
| **Library** | Podcasts, new, in progress, starred, files, history · search · Discover with subscribe |
| **Comfort** | 21 themes · layout that fits your terminal · `?` shows every key · control from other terminals and media keys |

## Keys

The ones you will use most. Press `?` in the app for all of them.

| Key | Action | Key | Action |
|-----|--------|-----|--------|
| `Enter` | Open / play | `Space` | Play / pause |
| `← →` | Back 15s / forward 30s | `[ ]` | Slower / faster |
| `n N` | Next / previous chapter | `C` | Chapter list |
| `a A` | Add to Up Next | `z` | Sleep timer |
| `/` | Search | `q` | Quit |

<details>
<summary><b>All keys</b></summary>

#### Playback

| Key | Action |
|-----|--------|
| `Space / p` | Play / Pause |
| `← →` | Seek -15 / +30 seconds |
| `] / [` | Speed up / down |
| `n / N` | Next / previous chapter |
| `C` | Chapter list: jump to any chapter |
| `z` | Sleep timer (5 / 15 / 30 / 60 min, or end of chapter) |
| `c` | Continue with Up Next when an episode ends: on / off |

#### Sound

| Key | Action |
|-----|--------|
| `+ / -` | Volume up / down (up to 150%) |
| `M` | Mute / unmute |
| `v` | Voice boost: even out quiet voices |
| `S` | Skip silence: off / normal / medium / aggressive |

#### Episodes and files

| Key | Action |
|-----|--------|
| `Enter` | Open, play or subscribe to the selected item |
| `d` | Show episode description and chapters |
| `m` | Mark the selected episode as played / not played |
| `s` | Star / unstar the selected episode |
| `/` | Search episodes or discover podcasts |
| `r` | Reload the current list |
| `u` | Unsubscribe from selected podcast (Podcasts tab) |
| `x` | Delete selected file from cloud (Files tab) |

#### Up Next

| Key | Action |
|-----|--------|
| `a / A` | Add to Up Next: at the end / right after the current one |
| `K / J` | Move the selected item up / down (Up Next tab) |
| `x` | Remove from Up Next (Up Next tab) |
| `R` | Shuffle what is queued (Up Next tab) |
| `X` | Clear the queue, keeping the current item (Up Next tab) |

#### Getting around

| Key | Action |
|-----|--------|
| `1-8` | Jump directly to tab |
| `↑↓ / j k` | Navigate list |
| `PgUp PgDn` | Jump page |
| `Home End / g G` | Jump to top / bottom |
| `Tab` | Focus: content, tab bar, sub-menu |
| `Shift+Tab` | Focus: reverse direction |
| `← →` | Move between tabs or sub-menu items when focused |
| `Esc` | Back / close overlay / drop focus |
| `Backspace / b` | Back to the podcast list (episode list) |
| `t` | Theme selector |
| `?` | Keymap overlay |
| `q` | Quit (saves position) |

</details>

## Audiobooks

> **A note from me:** Pocket Casts is made for podcasts, and this is clearly not what it is for. Using its cloud files for audiobooks is my own twist, and it turned out to work really well: I upload a book once and my progress follows me between the terminal and my phone. That is why pocketcli has audiobook features. — Fofo

Uploading files needs **Pocket Casts Plus**.

```bash
pocketcli upload "Saga - 01 - Book title.m4b"     # one or more files
pocketcli files                                   # list them and the space used
```

The file name becomes the title, and a title you already have is skipped. `ffprobe` (part of ffmpeg) is used to send the length.

### How to name your books

Recommended:

```text
Saga - 01 - Book title.m4b
Saga - 02 - Another title.m4b
```

If the books have no title of their own, `Saga - 01` is enough. Named this way they sort in order, and when one ends the next starts on its own. `Book 01 - Author - Title` and `Name Part 1` also work. After the last one, the next file in Up Next plays. A book is never followed by a podcast.

## Control from the command line

With the player running, use these from another terminal, a key binding or a status bar:

```bash
pocketcli toggle          # also: play, pause
pocketcli next            # next item in Up Next
pocketcli seek 30         # or: seek -30
pocketcli status          # one line; add --json for JSON
pocketcli status --watch  # prints again on every change
```

`next` takes the current item out of Up Next, as the apps do. Media keys and desktop widgets work through [mpv-mpris](https://github.com/hoyon/mpv-mpris) when it is installed.

`pocketcli --logout` forgets the saved login. Your password is never stored, and the token in `~/.config/pocketcli/config.ini` is readable only by you.

## Themes

Press `t` to switch. Built in: ayu-mirage-dark, catppuccin, catppuccin-latte, dracula, ember, ethereal, everforest, flexoki-light, gruvbox, hackerman, kanagawa, matte-black, miasma, neon-blade-runner, nord, osaka-jade, ristretto, rose-pine, terminal, tokyo-night, vantablack.

`terminal` uses your terminal's own palette, so it works on light and dark backgrounds.

<details>
<summary><b>Add your own theme</b></summary>

To add your own, create a `.toml` file in `~/.config/pocketcli/themes/`:

```toml
accent    = "#89b4fa"
bright_fg = "#cdd6f4"
fg        = "#9399b2"
green     = "#a6e3a1"
yellow    = "#f9e2af"
red       = "#f38ba8"
```

A color can also be one of the terminal's own: `default`, `black`, `red`, `green`, `yellow`, `blue`, `magenta`, `cyan` or `white`.

User themes override built-ins with the same name.

</details>

## Notes

- Uses the unofficial Pocket Casts API (reverse-engineered). Works well in practice, but it is not officially supported.
- Episode listings come from each podcast's RSS feed via the iTunes Search API, then get matched against the Pocket Casts episode list so progress syncs under the right episode. An episode Pocket Casts does not list yet still plays, with a note that its progress will not sync.
- An episode is marked as played only when it plays to the end. If the stream fails, the position is kept and space resumes it.
- Spotify-exclusive podcasts have no public RSS feed and will not load episodes.
- Files (audiobooks) require Pocket Casts Plus.


## Inspired by CLIAMP

[CLIAMP](https://github.com/bjarneo/cliamp) is a terminal music player that proved you can have a great listening experience without sacrificing your RAM to the browser gods. Same philosophy here: less visual noise, more focus, and your computer actually stays cool.


## License

[MIT](LICENSE)
