#!/usr/bin/env python3
"""Batch-download a dramaexpress series by delegating each episode to
extract_video.py (which does the actual browser/blob extraction).

Usage:
    python download_series.py --url https://dramaexpress.net/series/NAME \
        --episodes 5 --out ~/Videos/NAME [--merge] [--headed]

Builds <url>/episode-1 .. <url>/episode-N, downloads each into --out as
episode-N.mp4, keeps going if an episode fails, prints a summary, and (with
--merge) concatenates all downloaded episodes into <series-name>.mp4 using
ffmpeg stream copy (no re-encode) and then deletes the per-episode files,
leaving only the merged video.
"""

import argparse
import re
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

DEFAULT_TIMEOUT = 90


def download_one(downloader: Path, ep_url: str, out_dir: Path,
                 timeout_s: int, headed: bool) -> tuple[bool, float, str]:
    """Run extract_video.py for one episode. Returns (ok, seconds, detail)."""
    cmd = [sys.executable, str(downloader), ep_url, "-o", str(out_dir),
           "--timeout", str(timeout_s)]
    if headed:
        cmd.append("--headed")
    t0 = time.time()
    proc = subprocess.run(cmd, capture_output=True, text=True)
    secs = time.time() - t0
    if proc.returncode == 0:
        return True, secs, ""
    # Prefer the final stderr line (extract_video.py reports the actual
    # failure there); stdout's last line is often just a progress note.
    err = [l.strip() for l in proc.stderr.splitlines() if l.strip()]
    out = [l.strip() for l in proc.stdout.splitlines() if l.strip()]
    detail = err[-1] if err else (out[-1] if out else f"exit {proc.returncode}")
    return False, secs, detail


MEDIA_EXTS = {".mp4", ".mkv", ".webm", ".m4v", ".mov", ".ts", ".avi",
              ".flac", ".bin"}


def episode_file(out_dir: Path, n: int) -> Path | None:
    """The file extract_video.py wrote for episode n (ext is sniffed).

    Only media files count: subtitle sidecars (`episode-N.en.vtt`) share the
    same stem glob and must not be mistaken for (or merged as) episodes.
    """
    for p in sorted(out_dir.glob(f"episode-{n}.*")):
        if p.suffix.lower() in MEDIA_EXTS:
            return p
    return None


def series_name(url: str) -> str:
    """File-name-safe series slug from the series URL's last path segment."""
    segs = [s for s in urlparse(url).path.split("/") if s]
    if segs and re.fullmatch(r"episode-\d+", segs[-1]):
        segs = segs[:-1]
    slug = segs[-1] if segs else ""
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", slug).strip("-._")
    return slug or "merged"


def merge_episodes(files: list[Path], out_path: Path) -> tuple[bool, str]:
    """Concatenate episodes losslessly with ffmpeg's concat demuxer."""
    try:
        from static_ffmpeg import run as ff
        ffmpeg, _ = ff.get_or_fetch_platform_executables_else_raise()
    except Exception as e:  # noqa: BLE001 - report any import/fetch failure
        return False, f"ffmpeg unavailable: {e}"

    # concat demuxer needs a list file with quoted absolute paths.
    list_path = out_path.with_suffix(".concat.txt")
    list_path.write_text(
        "".join(f"file '{f.resolve().as_posix()}'\n" for f in files),
        encoding="utf-8",
    )
    try:
        proc = subprocess.run(
            [ffmpeg, "-y", "-f", "concat", "-safe", "0",
             # -map 0 keeps ALL streams: default stream selection drops the
             # mov_text subtitle tracks during concat.
             "-i", str(list_path), "-map", "0", "-c", "copy", str(out_path)],
            capture_output=True, text=True,
        )
    finally:
        list_path.unlink(missing_ok=True)
    if proc.returncode != 0 or not out_path.exists() or out_path.stat().st_size == 0:
        tail = [l for l in proc.stderr.splitlines() if l.strip()][-1:]
        return False, "ffmpeg failed: " + (tail[0] if tail else "unknown error")
    total = sum(f.stat().st_size for f in files)
    return True, (f"merged {len(files)} episodes -> {out_path} "
                  f"({out_path.stat().st_size} bytes, inputs {total} bytes)")


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Download N episodes of a series (wraps extract_video.py)")
    ap.add_argument("--url", required=True,
                    help="series root URL, without /episode-N "
                         "(e.g. https://dramaexpress.net/series/NAME)")
    ap.add_argument("--episodes", type=int, required=True,
                    help="number of episodes to download (episode-1 .. episode-N)")
    ap.add_argument("--out", required=True, help="output directory (created if missing)")
    ap.add_argument("--merge", action="store_true",
                    help="concatenate downloaded episodes into <series>.mp4, "
                         "then delete the episode files (ffmpeg stream copy)")
    ap.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT,
                    help=f"per-episode timeout in seconds (default {DEFAULT_TIMEOUT})")
    ap.add_argument("--headed", action="store_true",
                    help="show browser windows (fallback if headless fails)")
    args = ap.parse_args()

    if args.episodes < 1:
        ap.error("--episodes must be >= 1")

    base = args.url.rstrip("/")
    out_dir = Path(args.out).expanduser()
    out_dir.mkdir(parents=True, exist_ok=True)
    downloader = Path(__file__).resolve().parent / "extract_video.py"
    if not downloader.exists():
        print(f"error: extract_video.py not found next to this script "
              f"({downloader})", file=sys.stderr)
        return 2

    print(f"[*] series: {base}")
    print(f"[*] episodes: {args.episodes} -> {out_dir}")

    ok_eps: list[int] = []
    fail_eps: list[tuple[int, str]] = []
    t_start = time.time()

    for n in range(1, args.episodes + 1):
        ep_url = f"{base}/episode-{n}"
        print(f"\n[{n}/{args.episodes}] {ep_url}", flush=True)

        # Skip if a file for this episode already exists (resume support).
        existing = episode_file(out_dir, n)
        if existing:
            print(f"[=] already have {existing.name} -- skipping")
            ok_eps.append(n)
            continue

        ok, secs, detail = download_one(downloader, ep_url, out_dir,
                                        args.timeout, args.headed)
        if ok:
            f = episode_file(out_dir, n)
            size = f.stat().st_size if f else 0
            print(f"[+] episode-{n} downloaded ({size} bytes, {secs:.0f}s)")
            ok_eps.append(n)
        else:
            print(f"[-] episode-{n} FAILED: {detail}", file=sys.stderr)
            fail_eps.append((n, detail))

    # Summary
    total = time.time() - t_start
    print(f"\n[*] done in {total:.0f}s: {len(ok_eps)}/{args.episodes} succeeded")
    if fail_eps:
        print("[*] failed episodes:", file=sys.stderr)
        for n, why in fail_eps:
            print(f"    episode-{n}: {why}", file=sys.stderr)

    # Merge (needs at least 2 files)
    if args.merge:
        files = [f for n in ok_eps if (f := episode_file(out_dir, n))]
        if len(files) < 2:
            print("[!] --merge: fewer than 2 episodes available, skipping merge",
                  file=sys.stderr)
        else:
            merged = out_dir / f"{series_name(base)}.mp4"
            print(f"[*] merging {len(files)} episodes...")
            good, msg = merge_episodes(files, merged)
            print(("[+] " if good else "[-] ") + msg,
                  file=sys.stderr if not good else sys.stdout)
            if good:
                # Keep only the merged file: drop episode media + sidecars.
                removed = 0
                for n in ok_eps:
                    f = episode_file(out_dir, n)
                    if f and f.resolve() != merged.resolve():
                        f.unlink(missing_ok=True)
                        removed += 1
                    for side in out_dir.glob(f"episode-{n}.*"):
                        if side.suffix.lower() not in MEDIA_EXTS:
                            side.unlink(missing_ok=True)
                if removed:
                    print(f"[+] removed {removed} episode files, "
                          f"kept {merged.name}")

    return 0 if not fail_eps else 1


if __name__ == "__main__":
    sys.exit(main())
