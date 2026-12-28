#!/usr/bin/env bash
# pocketcli installer for Linux and macOS.
#
#   curl -fsSL https://raw.githubusercontent.com/foforivera/pocketcli/main/install.sh | bash
#   bash install.sh              # from a clone: installs the copy next to this file
#   bash install.sh --uninstall
#
# Nothing runs until the last line, so a half-downloaded script does nothing.
set -euo pipefail

RAW="https://raw.githubusercontent.com/foforivera/pocketcli/main"
BIN_DIR="$HOME/.local/bin"
APP_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/pocketcli"
TARGET="$BIN_DIR/pocketcli"
# Empty when piped into bash. Read here: inside a function bash reports "main"
SELF="${BASH_SOURCE[0]:-}"

say()  { printf '==> %s\n' "$*"; }
die()  { printf 'error: %s\n' "$*" >&2; exit 1; }
have() { command -v "$1" >/dev/null 2>&1; }

# The first Python that is 3.10 or newer
find_python() {
    local py
    for py in python3 python3.14 python3.13 python3.12 python3.11 python3.10 \
              /opt/homebrew/bin/python3 /usr/local/bin/python3; do
        if have "$py" && "$py" -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null; then
            command -v "$py"
            return 0
        fi
    done
    return 1
}

has_httpx() { "$1" -c 'import httpx' >/dev/null 2>&1; }

# Package managers ask questions: read the answers from the keyboard, not from
# the pipe this script may be arriving through
ask() {
    if { true </dev/tty; } 2>/dev/null; then "$@" </dev/tty; else "$@"; fi
}

install_packages() {
    local root=""
    [ "$(id -u)" -eq 0 ] || root="sudo"
    if   [ "$(uname)" = Darwin ]; then
        have brew || die "install Homebrew first (https://brew.sh), then run this again"
        ask brew install mpv python
    elif have pacman;  then ask $root pacman -S --needed mpv python python-httpx
    elif have apt-get; then ask $root apt-get install mpv python3 python3-httpx python3-venv
    elif have dnf;     then ask $root dnf install mpv python3 python3-httpx
    elif have zypper;  then ask $root zypper install mpv python3
    else die "install mpv and Python 3.10+ with your package manager, then run this again"
    fi
}

uninstall() {
    rm -f "$TARGET"
    rm -rf "$APP_DIR"
    say "Removed pocketcli. Your login and themes are still in ~/.config/pocketcli"
}

add_to_path() {
    case ":$PATH:" in *":$BIN_DIR:"*) return 0 ;; esac
    local rc added=""
    for rc in "$HOME/.bashrc" "$HOME/.zshrc"; do
        # macOS starts with no ~/.zshrc at all
        [ -f "$rc" ] || { [ "$(uname)" = Darwin ] && [ "$rc" = "$HOME/.zshrc" ]; } || continue
        if ! grep -qs '\.local/bin' "$rc"; then
            echo 'export PATH="$HOME/.local/bin:$PATH"' >> "$rc"
            added="$added $rc"
        fi
    done
    rc="$HOME/.config/fish/config.fish"
    if [ -f "$rc" ] && ! grep -qs '\.local/bin' "$rc"; then
        echo 'fish_add_path $HOME/.local/bin' >> "$rc"
        added="$added $rc"
    fi
    [ -z "$added" ] || say "Added ~/.local/bin to PATH in:$added"
    say "Open a new terminal so it finds the command"
}

install_pocketcli() {
    local python src=""
    python="$(find_python || true)"

    # Only call the package manager (and sudo) when something is missing
    if ! have mpv || [ -z "$python" ] ||
       { [ "$(uname)" != Darwin ] && ! has_httpx "$python"; }; then
        say "Installing what is missing (mpv, Python, httpx)"
        install_packages
        hash -r
        python="$(find_python || true)"
    fi
    have mpv || die "mpv is not installed"
    [ -n "$python" ] || die "Python 3.10 or newer is not installed"

    # Use the script next to this file when run from a clone, else download it
    if [ -n "$SELF" ] && [ -f "$(dirname "$SELF")/pocketcli.py" ]; then
        src="$(dirname "$SELF")/pocketcli.py"
    fi
    TMP="$(mktemp)"            # not local: the trap runs after this function
    trap 'rm -f "$TMP"' EXIT
    if [ -n "$src" ]; then
        cp "$src" "$TMP"
    else
        say "Downloading pocketcli"
        curl -fsSL "${POCKETCLI_URL:-$RAW/pocketcli.py}" -o "$TMP"
    fi
    "$python" -c 'import ast, sys; ast.parse(open(sys.argv[1], "rb").read())' "$TMP" 2>/dev/null ||
        die "the downloaded file is not a working pocketcli.py"

    mkdir -p "$BIN_DIR"
    # A private environment on macOS, and wherever httpx is not packaged.
    # It never touches the system's Python packages.
    if [ "$(uname)" = Darwin ] || [ -n "${POCKETCLI_VENV:-}" ] || ! has_httpx "$python"; then
        say "Creating a private Python environment in $APP_DIR"
        "$python" -m venv --clear "$APP_DIR/venv"
        "$APP_DIR/venv/bin/python" -m pip install --quiet httpx
        install -m 644 "$TMP" "$APP_DIR/pocketcli.py"
        rm -f "$TARGET"
        printf '#!/bin/sh\nexec "%s" "%s" "$@"\n' \
            "$APP_DIR/venv/bin/python" "$APP_DIR/pocketcli.py" > "$TARGET"
        chmod 755 "$TARGET"
    else
        rm -rf "$APP_DIR"
        rm -f "$TARGET"
        install -m 755 "$TMP" "$TARGET"
    fi

    say "Installed $("$TARGET" --version) in $TARGET"
    have ffprobe || say "Optional: install ffmpeg so uploaded files show their length"
    add_to_path
    say "Run: pocketcli"
}

main() {
    case "${1:-}" in
        --uninstall) uninstall ;;
        "")          install_pocketcli ;;
        *)           die "unknown option: $1 (the only one is --uninstall)" ;;
    esac
}

main "$@"
