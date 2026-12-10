# dramaexpress-downloader

Download episodes from [dramaexpress.net](https://dramaexpress.net) as MP4 files, with English subtitles embedded.

Two scripts:

| Script | Purpose |
|---|---|
| `extract_video.py` | Download a single episode |
| `download_series.py` | Batch-download a whole series (auto episode count, resume, merge) |

---

## Requirements

- Python 3.10+
- Google Chrome (the script launches it via Playwright — the bundled Chromium is blocked by the site's Cloudflare)
- `playwright` and `static-ffmpeg` Python packages

```bash
pip install --break-system-packages playwright static-ffmpeg
```

ffmpeg is provided by `static-ffmpeg` automatically (no system install needed).

---

## Single episode

```bash
python3 extract_video.py "https://dramaexpress.net/series/the-last-berserker/episode-1"
```

Output is named after the URL (`episode-1.mp4`) in the current directory.

```bash
python3 extract_video.py "<episode-url>" -o downloads/          # output directory
python3 extract_video.py "<episode-url>" -o my_episode.mp4      # explicit file name
```

### Options

| Option | Default | Description |
|---|---|---|
| `-o, --out` | URL-derived name | Output directory, or a file path if it has a media extension |
| `--quality` | `best` | `best`, or a target height such as `1080` / `720` |
| `--subs` | `both` | `both` (embedded track + `.vtt`), `embed`, `sidecar`, `none` |
| `--timeout` | `60` | Seconds to wait for the player / manifest |
| `--headed` | off | Show the browser window (debugging) |

---

## Whole series

```bash
python3 download_series.py --url "https://dramaexpress.net/series/tempest-the-last-mecha"
```

Just the series link is enough:

- The episode count is read from the series page (override with `--episodes N`).
- Output goes to `./<series-name>/` (override with `--out DIR`).
- Episodes already downloaded are skipped on re-runs.

### Merge into one file (default)

Merging is on by default: the episodes are concatenated losslessly (ffmpeg stream copy, subtitles preserved) into `<series-name>/<series-name>.mp4`, and the individual episode files are deleted afterwards, leaving only the merged video. If the merge fails, the episodes are kept.

Use `--no-merge` to keep separate episode files:

```bash
python3 download_series.py --url "https://dramaexpress.net/series/NAME" --no-merge
```

### Options

| Option | Default | Description |
|---|---|---|
| `--url` | required | Series URL (a trailing `/episode-N` is accepted) |
| `--episodes` | auto-detected | Number of episodes to fetch |
| `--out` | `./<series-name>` | Output directory |
| `--merge` / `--no-merge` | merge on | Concatenate into `<series>.mp4` and remove the parts |
| `--timeout` | `90` | Per-episode timeout in seconds |
| `--headed` | off | Show the browser window |

---

## How it works

1. Playwright opens the episode page in real Chrome (headless by default).
2. The player is started, and the script captures the HLS manifest (`.m3u8`) and subtitle (`.srt`) URLs from network responses.
3. One fixed-quality rendition is downloaded directly with ffmpeg — no screen recording, no playback races — and the subtitles are muxed in as a soft `mov_text` track.
4. Fallbacks: pages that expose a plain `blob:` video are fetched directly; a MediaSource capture path exists for anything else.

Typical speed: about 10 seconds per episode.

---

## Notes

- Subtitle handling: `--subs both` (default) embeds a soft English track and also writes `episode-N.en.vtt`. Use `--subs embed` for video only, `--subs none` to skip subtitles.
- Resume: an episode is considered downloaded when `episode-N.<media-ext>` exists.
- Some series are only served as 720×1280 by the site; `--quality best` picks the highest available rendition.
- This tool is for personal use. Respect the site's terms and local copyright law.
