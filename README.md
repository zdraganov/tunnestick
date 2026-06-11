# Tunnestick – Car Music Manager

A TUI utility to manage a car music playlist on a USB flash drive.

## How it works

```
YouTube URL
    │
    ▼
[Download]  ──  yt-dlp + ffmpeg on the host machine
    │            MP3s land in  <project>/downloads/  (staging)
    ▼
[Sync USB]  ──  copies new MP3s from downloads/ → USB/music/
                writes playlist.json to USB as the final step
```

`downloads/` is ephemeral staging — if you delete it, the next sync
will just re-download what's missing on the USB.

## Requirements

```bash
# macOS – ffmpeg (required for MP3 conversion)
brew install ffmpeg

# yt-dlp
pip3 install yt-dlp

# Textual TUI framework
pip3 install textual
```

## Usage

```bash
python3 tunnestick.py
```

A USB drive must be connected before you can do anything.

## Controls

| Key / Button   | Action                                           |
|----------------|--------------------------------------------------|
| `c` / Connect  | Pick a USB drive                                 |
| `a` / ➕ Add   | Add a YouTube URL to the playlist                |
| `d` / 🗑 Delete | Remove selected URL from the playlist            |
| `D` / ⬇ Download | Download pending songs to local staging        |
| `s` / 🔄 Sync USB | Copy staged MP3s to USB, then write playlist  |
| `q`            | Quit                                             |

## Song status badges

| Badge | Meaning                          |
|-------|----------------------------------|
| 💾    | On the USB drive                 |
| ⬇     | Downloaded locally, not yet synced |
| ○     | Pending download                 |
