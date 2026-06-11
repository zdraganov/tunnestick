#!/usr/bin/env python3
"""
Tunnestick – Car Music Manager
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Workflow:
  1. Add YouTube URLs to the playlist (no USB required).
  2. Download  – yt-dlp+ffmpeg pulls MP3s into <project>/downloads/  (staging).
  3. Connect USB & Sync – merges local playlist with USB playlist (by URL),
               copies new MP3s from downloads/ → USB/music/,
               writes merged playlist.json to USB as the final step.

Playlists
─────────
  Local:  <project>/playlist.json   – working copy, always present
  USB:    <usb>/playlist.json        – car's copy, may have extra songs

On Connect the two playlists are merged by URL (de-duplicated).
Songs present on USB but missing locally are added to the local list.
on_usb / downloaded flags are NEVER persisted – they are recomputed
from disk every time the UI refreshes.
"""

import subprocess
import json
import shutil
import plistlib
from pathlib import Path
from datetime import datetime

from textual.app import App, ComposeResult
from textual.containers import Container, Horizontal, Vertical
from textual.widgets import (
    Header, Footer, Button, Label, Input,
    ListView, ListItem, Log, ProgressBar,
)
from textual.reactive import reactive
from textual.screen import ModalScreen
from textual import work, on

# ── constants ──────────────────────────────────────────────────────────────────

PLAYLIST_FILENAME = "playlist.json"
MUSIC_DIRNAME     = "music"
PROJECT_DIR       = Path(__file__).parent
LIBRARY_DIR       = PROJECT_DIR / "library"
DOWNLOADS_DIR     = LIBRARY_DIR / "downloads"
LOCAL_PLAYLIST    = LIBRARY_DIR / PLAYLIST_FILENAME

# ── playlist helpers ───────────────────────────────────────────────────────────

def empty_playlist() -> dict:
    return {"version": 1, "songs": []}

def _strip_runtime_flags(playlist: dict) -> dict:
    """Return a copy of the playlist with on_usb/downloaded removed."""
    clean = dict(playlist)
    clean["songs"] = [
        {k: v for k, v in s.items() if k not in ("on_usb", "downloaded")}
        for s in playlist.get("songs", [])
    ]
    return clean

def load_playlist_file(path: Path) -> dict:
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return empty_playlist()

def save_playlist_file(path: Path, playlist: dict) -> None:
    """Persist playlist to *path*, stripping runtime-only flags."""
    path.write_text(
        json.dumps(_strip_runtime_flags(playlist), indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

def merge_playlists(base: dict, other: dict) -> dict:
    """
    Merge *other* into *base* by URL (URL is the unique key).
    Songs in *other* that are not in *base* are appended.
    Existing songs in *base* are never overwritten (local edits win).
    Returns a new playlist dict.
    """
    existing_urls = {s["url"] for s in base.get("songs", [])}
    merged_songs  = list(base.get("songs", []))
    added = 0
    for song in other.get("songs", []):
        if song["url"] not in existing_urls:
            merged_songs.append(song)
            existing_urls.add(song["url"])
            added += 1
    result = dict(base)
    result["songs"] = merged_songs
    return result, added

def music_dir(usb: Path) -> Path:
    d = usb / MUSIC_DIRNAME
    d.mkdir(exist_ok=True)
    return d

# ── helpers ────────────────────────────────────────────────────────────────────

def fetch_metadata(url: str) -> dict:
    """Return id, title, channel, duration from yt-dlp without downloading."""
    try:
        result = subprocess.run(
            ["yt-dlp", "--print", "%(id)s\t%(title)s\t%(channel)s\t%(duration_string)s",
             "--no-playlist", url],
            capture_output=True, text=True, timeout=20,
        )
        parts = result.stdout.strip().split("\t")
        return {
            "id":       parts[0] if len(parts) > 0 else "",
            "title":    parts[1] if len(parts) > 1 else url,
            "channel":  parts[2] if len(parts) > 2 else "",
            "duration": parts[3] if len(parts) > 3 else "",
        }
    except Exception:
        return {"id": "", "title": url, "channel": "", "duration": ""}

def get_usb_drives() -> list[dict]:
    """Return only real external/physical mounted volumes via diskutil."""
    drives = []
    try:
        result = subprocess.run(
            ["diskutil", "list", "-plist", "external"],
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode != 0:
            return drives
        data = plistlib.loads(result.stdout.encode())
        external_ids: set[str] = set()
        for disk in data.get("AllDisksAndPartitions", []):
            external_ids.add(disk.get("DeviceIdentifier", ""))
            for part in disk.get("Partitions", []):
                external_ids.add(part.get("DeviceIdentifier", ""))

        for dev_id in sorted(external_ids):
            info = subprocess.run(
                ["diskutil", "info", "-plist", dev_id],
                capture_output=True, text=True, timeout=10,
            )
            if info.returncode != 0:
                continue
            dinfo    = plistlib.loads(info.stdout.encode())
            protocol = dinfo.get("BusProtocol") or dinfo.get("Protocol", "")
            if protocol in ("Disk Image", "APFS", "CoreStorage"):
                continue
            mount = dinfo.get("MountPoint", "")
            if not mount or mount == "/":
                continue
            v = Path(mount)
            if not v.is_dir():
                continue
            try:
                stat     = shutil.disk_usage(v)
                free_gb  = stat.free  / 1024 ** 3
                total_gb = stat.total / 1024 ** 3
            except Exception:
                free_gb = total_gb = 0.0
            mp3_count    = len(list((v / MUSIC_DIRNAME).glob("*.mp3"))) if (v / MUSIC_DIRNAME).is_dir() else 0
            has_playlist = (v / PLAYLIST_FILENAME).exists()
            drives.append({
                "path": v, "name": v.name,
                "free_gb": free_gb, "total_gb": total_gb,
                "mp3_count": mp3_count, "has_playlist": has_playlist,
            })
    except Exception:
        pass
    return drives

# ── list item ──────────────────────────────────────────────────────────────────

class SongItem(ListItem):
    DEFAULT_CSS = """
    SongItem { height: 2; padding: 0 1; }
    """

    def __init__(self, song: dict) -> None:
        super().__init__()
        self.song = song

    def compose(self) -> ComposeResult:
        title    = self.song.get("title") or self.song.get("url", "")
        channel  = self.song.get("channel", "")
        duration = self.song.get("duration", "")

        # three-state badge: on USB / downloaded locally / pending
        on_usb   = self.song.get("on_usb", False)
        local_ok = self.song.get("downloaded", False)
        if on_usb:
            badge = "[green]💾[/green]"   # synced to USB
        elif local_ok:
            badge = "[cyan]⬇[/cyan]"      # downloaded, not yet synced
        else:
            badge = "[yellow]○[/yellow]"  # pending

        meta_parts = []
        if channel:  meta_parts.append(channel)
        if duration: meta_parts.append(duration)
        url = self.song.get("url", "")
        short_url = ("…" + url[-38:]) if len(url) > 40 else url
        meta_parts.append(short_url)

        title_short = (title[:62] + "…") if len(title) > 63 else title
        yield Label(
            f"{badge} [bold]{title_short}[/bold]\n"
            f"[dim]{'  ·  '.join(meta_parts)}[/dim]"
        )

# ── dialogs ────────────────────────────────────────────────────────────────────

class AddUrlDialog(ModalScreen[str | None]):
    CSS = """
    AddUrlDialog { align: center middle; }
    #dialog {
        background: $surface; border: thick $primary;
        padding: 1 2; width: 72; height: auto;
    }
    #dialog_title { text-align: center; color: $primary; margin-bottom: 1; }
    #url_input    { margin-bottom: 1; }
    #btn_row      { align: right middle; height: 3; }
    """
    def compose(self) -> ComposeResult:
        with Container(id="dialog"):
            yield Label("➕  Add YouTube URL", id="dialog_title")
            yield Input(placeholder="https://www.youtube.com/watch?v=…", id="url_input")
            with Horizontal(id="btn_row"):
                yield Button("Cancel", variant="default", id="btn_cancel")
                yield Button("Add", variant="primary", id="btn_add")

    @on(Button.Pressed, "#btn_cancel")
    def cancel(self, event: Button.Pressed) -> None:
        event.stop()
        self.dismiss(None)

    @on(Button.Pressed, "#btn_add")
    def add(self, event: Button.Pressed) -> None:
        event.stop()
        url = self.query_one("#url_input", Input).value.strip()
        self.dismiss(url or None)

    def on_key(self, event) -> None:
        if event.key == "escape":
            self.dismiss(None)


class UsbPickerDialog(ModalScreen[Path | None]):
    CSS = """
    UsbPickerDialog { align: center middle; }
    #dialog {
        background: $surface; border: thick $primary;
        padding: 1 2; width: 72; height: auto;
    }
    #dialog_title { text-align: center; color: $primary; text-style: bold; margin-bottom: 1; }
    #no_drives    { color: $warning; margin-bottom: 1; }
    .usb_btn      { width: 100%; margin-bottom: 1; }
    #btn_cancel   { width: 100%; margin-top: 1; }
    """

    def __init__(self, drives: list[dict]):
        super().__init__()
        self.drives = drives

    def compose(self) -> ComposeResult:
        with Container(id="dialog"):
            yield Label("💾  Select USB Drive", id="dialog_title")
            if not self.drives:
                yield Label("⚠  No USB drives detected. Insert one and try again.", id="no_drives")
            for i, d in enumerate(self.drives):
                playlist_tag = "  📋 has playlist" if d["has_playlist"] else "  ✨ new drive"
                label = (
                    f"📁  {d['name']}"
                    f"    {d['free_gb']:.1f}/{d['total_gb']:.1f} GB"
                    f"    🎵 {d['mp3_count']} mp3s"
                    f"{playlist_tag}"
                )
                yield Button(label, classes="usb_btn", id=f"usb__{i}")
            yield Button("Cancel", variant="default", id="btn_cancel")

    @on(Button.Pressed, "#btn_cancel")
    def cancel(self): self.dismiss(None)

    @on(Button.Pressed)
    def pick(self, event: Button.Pressed) -> None:
        if event.button.id and event.button.id.startswith("usb__"):
            self.dismiss(self.drives[int(event.button.id[5:])]["path"])

    def on_key(self, event) -> None:
        if event.key == "escape":
            self.dismiss(None)

# ── main app ───────────────────────────────────────────────────────────────────

class CarMusicApp(App):
    TITLE = "🎵  Tunnestick"
    CSS = """
    Screen { background: $background; }

    #main_layout { layout: horizontal; height: 1fr; }

    #left_panel {
        width: 5fr; border: round $primary;
        margin: 0 1 0 0; padding: 0;
    }
    #right_panel { width: 4fr; layout: vertical; }
    #log_panel {
        height: 1fr; border: round $primary; margin-bottom: 1;
    }
    #progress_panel {
        height: 5; border: round $primary; padding: 0 1;
    }

    .panel_header {
        background: $primary; color: $background;
        padding: 0 1; text-style: bold;
    }
    #url_list    { height: 1fr; }
    #url_buttons { height: 3; padding: 0 1; align: left middle; }
    #action_buttons { height: 3; padding: 0 1; align: left middle; }
    Button { margin-right: 1; }

    #status_bar {
        height: 1; background: $primary-darken-2;
        padding: 0 1; color: $text-muted;
    }
    #progress_label { height: 1; margin-bottom: 1; }
    ProgressBar { width: 100%; }

    #usb_banner {
        background: $warning; color: $background;
        text-align: center; padding: 0 1;
        text-style: bold;
    }

    /* legend */
    #legend {
        height: 1; padding: 0 1;
        background: $surface; color: $text-muted;
    }
    """

    BINDINGS = [
        ("q", "quit",         "Quit"),
        ("c", "connect_usb",  "Connect USB"),
        ("a", "add_url",      "Add URL"),
        ("d", "delete_url",   "Delete"),
        ("D", "download_all", "Download"),
        ("s", "sync_usb",     "Sync USB"),
    ]

    # ── state ──────────────────────────────────────────────────────────────────
    usb:      reactive[Path | None] = reactive(None)
    playlist: reactive[dict]        = reactive(default=empty_playlist)
    busy:     reactive[bool]        = reactive(False)

    @property
    def songs(self) -> list[dict]:
        return self.playlist.get("songs", [])

    def _save_local(self) -> None:
        """Always persist the working playlist locally."""
        save_playlist_file(LOCAL_PLAYLIST, self.playlist)

    def _save_usb(self) -> None:
        """Persist the working playlist to USB if one is connected."""
        if self.usb:
            save_playlist_file(self.usb / PLAYLIST_FILENAME, self.playlist)

    def _save_both(self) -> None:
        self._save_local()
        self._save_usb()

    # ── compose ────────────────────────────────────────────────────────────────

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        with Container(id="main_layout"):
            with Vertical(id="left_panel"):
                yield Label("📋  Playlist", classes="panel_header")
                yield Label(
                    "⚡  No USB drive connected — press C to connect",
                    id="usb_banner",
                )
                yield ListView(id="url_list")
                yield Label(
                    "[green]💾[/green] on USB  [cyan]⬇[/cyan] local only  [yellow]○[/yellow] pending",
                    id="legend",
                )
                with Horizontal(id="url_buttons"):
                    yield Button("➕ Add",      variant="primary", id="btn_add")
                    yield Button("🗑 Delete",   variant="error",   id="btn_delete")
                with Horizontal(id="action_buttons"):
                    yield Button("⬇ Download", variant="success", id="btn_download")
                    yield Button("🔄 Sync USB", variant="warning", id="btn_sync")
                    yield Button("💾 Connect",  variant="default", id="btn_connect")
            with Vertical(id="right_panel"):
                with Container(id="log_panel"):
                    yield Label("📜  Activity Log", classes="panel_header")
                    yield Log(id="log", auto_scroll=True)
                with Container(id="progress_panel"):
                    yield Label("", id="progress_label")
                    yield ProgressBar(total=100, show_eta=False, id="progress_bar")
        yield Label("No drive connected", id="status_bar")
        yield Footer()

    # ── mount ──────────────────────────────────────────────────────────────────

    def on_mount(self) -> None:
        # Ensure the library folder exists before any file access.
        LIBRARY_DIR.mkdir(exist_ok=True)
        # Load local playlist on startup — no USB required.
        self.playlist = load_playlist_file(LOCAL_PLAYLIST)
        self._log(
            f"Loaded local playlist ({len(self.songs)} songs). "
            "Press C to connect USB, A to add songs.",
            "info",
        )
        self._refresh_ui()
        missing = [s["url"] for s in self.songs if not s.get("id") or not s.get("title") or s["title"] == s["url"]]
        if missing:
            self._log(f"Fetching metadata for {len(missing)} song(s)…", "info")
            self._fetch_metadata_worker(missing)

    # ── reactive watchers ──────────────────────────────────────────────────────

    def watch_usb(self, usb: Path | None) -> None:
        self._refresh_ui()

    def watch_busy(self, busy: bool) -> None:
        for btn_id in ("btn_add", "btn_delete", "btn_download", "btn_sync", "btn_connect"):
            try:
                self.query_one(f"#{btn_id}", Button).disabled = busy
            except Exception:
                pass

    # ── UI helpers ─────────────────────────────────────────────────────────────

    def _log(self, text: str, level: str = "info") -> None:
        colours = {"info": "cyan", "ok": "green", "warn": "yellow", "error": "red"}
        ts = datetime.now().strftime("%H:%M:%S")
        self.query_one("#log", Log).write_line(
            f"[{colours.get(level,'white')}][{ts}][/{colours.get(level,'white')}] {text}"
        )

    def _set_progress(self, label: str, value: float, total: float) -> None:
        self.query_one("#progress_label", Label).update(label)
        pb = self.query_one("#progress_bar", ProgressBar)
        pb.total    = max(total, 1)
        pb.progress = value

    def _local_ids(self) -> set[str]:
        """IDs of MP3s present in the local downloads folder (stem = video ID)."""
        if DOWNLOADS_DIR.is_dir():
            return {f.stem for f in DOWNLOADS_DIR.glob("*.mp3")}
        return set()

    def _find_local_file(self, video_id: str) -> Path | None:
        """Return the local .mp3 Path for a video ID, or None."""
        if not video_id or not DOWNLOADS_DIR.is_dir():
            return None
        p = DOWNLOADS_DIR / f"{video_id}.mp3"
        return p if p.exists() else None

    def _usb_ids(self) -> set[str]:
        """IDs of MP3s present in the USB music folder (stem = video ID)."""
        if self.usb:
            md = self.usb / MUSIC_DIRNAME
            if md.is_dir():
                return {f.stem for f in md.glob("*.mp3")}
        return set()

    def _refresh_ui(self) -> None:
        has_drive = self.usb is not None
        banner = self.query_one("#usb_banner", Label)
        if has_drive:
            banner.display = False
        else:
            banner.update("⚡  No USB drive connected — press C to connect")
            banner.display = True

        drive_name = self.usb.name if self.usb else "local"
        self.query_one("#left_panel .panel_header", Label).update(
            f"📋  Playlist  —  {drive_name}"
        )

        usb_ids = self._usb_ids()

        lv = self.query_one("#url_list", ListView)
        lv.clear()
        for song in self.songs:
            vid = song.get("id", "")
            song["downloaded"] = bool(vid and self._find_local_file(vid) is not None)
            song["on_usb"]     = bool(vid and vid in usb_ids)
            lv.append(SongItem(song))

        n      = len(self.songs)
        on_usb = sum(1 for s in self.songs if s.get("on_usb"))
        local  = sum(1 for s in self.songs if s.get("downloaded") and not s.get("on_usb"))
        if self.usb:
            stat    = shutil.disk_usage(self.usb)
            free_gb = stat.free / 1024 ** 3
            self.query_one("#status_bar", Label).update(
                f"💾 {self.usb.name}  •  {on_usb}/{n} on USB  •  {local} local  •  {free_gb:.1f} GB free"
            )
        else:
            self.query_one("#status_bar", Label).update(
                f"💽 local  •  {n} songs  •  {local} downloaded  •  no USB"
            )

    # ── connect USB ────────────────────────────────────────────────────────────

    @on(Button.Pressed, "#btn_connect")
    def action_connect_usb(self) -> None:
        if self.busy:
            return
        drives = get_usb_drives()
        self.app.push_screen(UsbPickerDialog(drives), self._on_usb_picked)

    def _on_usb_picked(self, usb: Path | None) -> None:
        if not usb:
            return
        self.usb = usb
        self._log(f"Connected: {usb}", "ok")

        # Load USB playlist and merge into local (USB may have extra songs).
        usb_pl = load_playlist_file(usb / PLAYLIST_FILENAME)
        merged, added = merge_playlists(self.playlist, usb_pl)
        self.playlist = merged

        if added:
            self._log(f"  Merged {added} new song(s) from USB playlist.", "ok")
        else:
            self._log("  USB playlist is in sync with local — nothing new to merge.", "info")

        # Save the merged result to both sides.
        self._save_both()
        self._refresh_ui()

        missing = [s["url"] for s in self.songs if not s.get("id") or not s.get("title") or s["title"] == s["url"]]
        if missing:
            self._log(f"Fetching metadata for {len(missing)} song(s)…", "info")
            self._fetch_metadata_worker(missing)

    # ── add / delete ───────────────────────────────────────────────────────────

    @on(Button.Pressed, "#btn_add")
    def action_add_url(self) -> None:
        if self.busy:
            return
        self.app.push_screen(AddUrlDialog(), self._on_url_added)

    def _on_url_added(self, url: str | None) -> None:
        if not url:
            return
        if any(s["url"] == url for s in self.songs):
            self._log("URL already in playlist.", "warn")
            return
        song = {
            "url": url, "id": "", "title": url, "channel": "", "duration": "",
            "added_at": datetime.now().isoformat(timespec="seconds"),
        }
        new_pl = dict(self.playlist)
        new_pl["songs"] = self.songs + [song]
        self.playlist = new_pl
        self._save_both()
        self._refresh_ui()
        self._log(f"Added: {url}", "ok")
        self._fetch_metadata_worker([url])

    @on(Button.Pressed, "#btn_delete")
    def action_delete_url(self) -> None:
        if self.busy:
            return
        lv  = self.query_one("#url_list", ListView)
        idx = lv.index
        if idx is None or not (0 <= idx < len(self.songs)):
            self._log("Select a song first.", "warn")
            return
        removed = self.songs[idx]
        new_pl  = dict(self.playlist)
        new_pl["songs"] = self.songs[:idx] + self.songs[idx + 1:]
        self.playlist = new_pl
        self._save_both()
        self._refresh_ui()
        self._log(f"Removed: {removed.get('title', removed['url'])}", "warn")

    # ── download ───────────────────────────────────────────────────────────────

    @on(Button.Pressed, "#btn_download")
    def action_download_all(self) -> None:
        if self.busy:
            return
        pending = [s for s in self.songs if not s.get("downloaded") and not s.get("on_usb")]
        if not pending:
            self._log("Nothing to download — all songs already local or on USB.", "info")
            return
        self.busy = True
        self._log(f"Downloading {len(pending)} song(s) to local staging…", "info")
        self._download_worker(list(pending))

    # ── sync USB ───────────────────────────────────────────────────────────────

    @on(Button.Pressed, "#btn_sync")
    def action_sync_usb(self) -> None:
        if self.busy:
            return
        if not self.usb:
            self._log("Connect a USB drive first (press C).", "warn")
            return
        to_copy = [
            s for s in self.songs
            if not s.get("on_usb")
            and self._find_local_file(s.get("id", "")) is not None
        ]
        if not to_copy:
            self._log("Nothing to sync — no local MP3s waiting to be copied to USB.", "info")
            return
        self.busy = True
        self._log(f"Syncing {len(to_copy)} file(s) to USB…", "info")
        self._sync_worker(self.usb, to_copy)

    # ── workers ────────────────────────────────────────────────────────────────

    @work(thread=True)
    def _fetch_metadata_worker(self, urls: list[str]) -> None:
        for url in urls:
            info = fetch_metadata(url)
            self.call_from_thread(self._apply_metadata, url, info)

    def _apply_metadata(self, url: str, info: dict) -> None:
        new_pl    = dict(self.playlist)
        new_songs = []
        for s in new_pl.get("songs", []):
            if s["url"] == url:
                s = {**s, **info}
            new_songs.append(s)
        new_pl["songs"] = new_songs
        self.playlist   = new_pl
        self._save_both()
        self._refresh_ui()
        self._log(f"  📎 {info.get('title', url)[:60]}", "info")

    @work(thread=True)
    def _download_worker(self, songs: list[dict]) -> None:
        DOWNLOADS_DIR.mkdir(exist_ok=True)
        local_ids = self._local_ids()
        total  = len(songs)
        new_dl = skipped = errors = 0

        for i, song in enumerate(songs, 1):
            url   = song["url"]
            title = song.get("title") or ""
            vid   = song.get("id", "")

            self.call_from_thread(
                self._set_progress, f"[{i}/{total}] {title[:50] or url[:50]}", i - 1, total
            )

            # Fetch metadata (and ID) if still missing.
            if not vid or not title or title == url:
                self.call_from_thread(self._log, f"[{i}/{total}] Fetching info…", "info")
                info  = fetch_metadata(url)
                vid   = info.get("id", "")
                title = info.get("title", url)
                self.call_from_thread(self._apply_metadata, url, info)
            else:
                self.call_from_thread(self._log, f"[{i}/{total}] {title[:55]}", "info")

            if not vid:
                self.call_from_thread(self._log, "  ❌ Could not determine video ID, skipping.", "error")
                errors += 1
                continue

            if vid in local_ids:
                self.call_from_thread(self._log, f"  ↩ Already local: {vid}.mp3", "info")
                skipped += 1
                self.call_from_thread(self._set_progress, f"Skipped: {title}", i, total)
                continue

            self.call_from_thread(self._log, f"  ⬇ Downloading {title[:50]}…", "info")
            try:
                result = subprocess.run(
                    [
                        "yt-dlp",
                        "--extract-audio", "--audio-format", "mp3",
                        "--audio-quality", "0", "--no-playlist",
                        "--output", str(DOWNLOADS_DIR / "%(id)s.%(ext)s"),
                        url,
                    ],
                    capture_output=True, text=True, timeout=300,
                )
                if result.returncode == 0:
                    new_dl   += 1
                    local_ids = self._local_ids()
                    self.call_from_thread(self._log, f"  ✅ Done: {title}", "ok")
                    self.call_from_thread(self._refresh_ui)
                else:
                    errors += 1
                    self.call_from_thread(
                        self._log, f"  ❌ {result.stderr.strip()[:120]}", "error"
                    )
            except subprocess.TimeoutExpired:
                errors += 1
                self.call_from_thread(self._log, "  ❌ Timeout", "error")
            except Exception as e:
                errors += 1
                self.call_from_thread(self._log, f"  ❌ {e}", "error")

            self.call_from_thread(self._set_progress, f"Progress: {i}/{total}", i, total)

        summary = f"Download done — {new_dl} new, {skipped} skipped, {errors} errors."
        self.call_from_thread(self._log, summary, "ok" if errors == 0 else "warn")
        self.call_from_thread(self._set_progress, summary, total, total)
        self.call_from_thread(self._refresh_ui)
        self.call_from_thread(setattr, self, "busy", False)

    @work(thread=True)
    def _sync_worker(self, usb: Path, songs: list[dict]) -> None:
        out_dir = music_dir(usb)
        total   = len(songs)
        copied  = errors = 0

        for i, song in enumerate(songs, 1):
            title = song.get("title", "")
            vid   = song.get("id", "")
            src   = self._find_local_file(vid)

            self.call_from_thread(
                self._set_progress, f"[{i}/{total}] Syncing {title or vid}", i - 1, total
            )

            if src is None:
                self.call_from_thread(
                    self._log, f"  ⚠ Not found locally: {vid}.mp3 ({title})", "warn"
                )
                errors += 1
                continue

            dst = out_dir / src.name   # dst is e.g. USB/music/OoJoMlTMDjE.mp3
            try:
                self.call_from_thread(self._log, f"  📋 Copying {title or vid}…", "info")
                shutil.copy2(src, dst)
                copied += 1
                self.call_from_thread(self._log, f"  ✅ Copied: {title or vid}", "ok")
                self.call_from_thread(self._refresh_ui)
            except Exception as e:
                errors += 1
                self.call_from_thread(self._log, f"  ❌ {e}", "error")

            self.call_from_thread(self._set_progress, f"Sync progress: {i}/{total}", i, total)

        # Write playlist.json to USB as final step.
        if copied > 0:
            self.call_from_thread(self._log, "  💾 Writing playlist.json to USB…", "info")
            self.call_from_thread(self._save_usb)

        summary = f"Sync done — {copied} copied, {errors} errors."
        self.call_from_thread(self._log, summary, "ok" if errors == 0 else "warn")
        self.call_from_thread(self._set_progress, summary, total, total)
        self.call_from_thread(self._refresh_ui)
        self.call_from_thread(setattr, self, "busy", False)


# ── entry point ────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    CarMusicApp().run()
