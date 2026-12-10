#!/usr/bin/env python3
"""Extract the video behind a <video src="blob:..."> element on a page.

Usage:
    python extract_video.py <page-url> [-o out_dir] [--timeout 60] [--headed]

Output path (when -o is not given): current directory, filename derived from
the URL's last path segment (e.g. .../episode-2 -> episode-2.mp4), with the
extension sniffed from the downloaded bytes (mp4/webm/mov/ts/avi).
-o <dir> saves into that directory (created if missing).

How it works:
    1. Opens the URL in real Chrome (Playwright channel="chrome"; Cloudflare
       blocks Playwright's bundled Chromium), headless by default (--headed
       shows the window as a fallback).
    2. Waits for a <video> whose src is a blob: URL, kicking the player
       (play()/click) while it waits.
    3. Tries fetch(blobUrl) inside the page (works when the blob is a plain
       Blob built from downloaded bytes -- the common case).
    4. If that fails (the blob is a MediaSource), hooks SourceBuffer.appendBuffer
       before navigation, plays the video through, and concatenates the captured
       fMP4 segments.
"""

import argparse
import base64
import os
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import sync_playwright

# Injected before any page script runs: records every appendBuffer() call so we
# can reconstruct the stream later if the blob turns out to be a MediaSource.
INIT_SCRIPT = r"""
(() => {
  if (window.__extractInstalled) return;
  window.__extractInstalled = true;
  window.__extractParts = [];   // [{ mime, data: Uint8Array }]
  window.__extractPartsByMime = {};

  const origAppend = window.SourceBuffer && SourceBuffer.prototype.appendBuffer;
  if (origAppend) {
    SourceBuffer.prototype.appendBuffer = function (data) {
      try {
        let bytes;
        if (data instanceof ArrayBuffer) bytes = new Uint8Array(data.slice(0));
        else if (ArrayBuffer.isView(data))
          bytes = new Uint8Array(data.buffer.slice(data.byteOffset, data.byteOffset + data.byteLength));
        else bytes = null;
        if (bytes) {
          const mime = this.__extractMime || "application/octet-stream";
          const part = { mime, data: bytes };
          window.__extractParts.push(part);
          (window.__extractPartsByMime[mime] =
            window.__extractPartsByMime[mime] || []).push(bytes);
        }
      } catch (e) {}
      return origAppend.apply(this, arguments);
    };
  }

  const origAdd = window.MediaSource && MediaSource.prototype.addSourceBuffer;
  if (origAdd) {
    MediaSource.prototype.addSourceBuffer = function (mimeType) {
      const sb = origAdd.call(this, mimeType);
      try { Object.defineProperty(sb, "__extractMime", { value: mimeType }); } catch (e) {}
      return sb;
    };
  }
})();
"""

# Read window.__extractPartsByMime[mime] as base64 chunks.
READ_MSE_JS = r"""
async ([mime, chunkSize]) => {
  const parts = window.__extractPartsByMime[mime] || [];
  const total = parts.reduce((n, p) => n + p.length, 0);
  const joined = new Uint8Array(total);
  let off = 0;
  for (const p of parts) { joined.set(p, off); off += p.length; }
  const b64 = [];
  for (let i = 0; i < joined.length; i += chunkSize) {
    const slice = joined.subarray(i, i + chunkSize);
    let bin = "";
    for (let j = 0; j < slice.length; j += 0x8000)
      bin += String.fromCharCode.apply(null, slice.subarray(j, j + 0x8000));
    b64.push(btoa(bin));
  }
  return { total, b64 };
}
"""

FETCH_BLOB_JS = r"""
async (url) => {
  try {
    const resp = await fetch(url);
    if (!resp.ok) return { ok: false, error: "HTTP " + resp.status };
    const buf = new Uint8Array(await resp.arrayBuffer());
    const b64 = [];
    const CS = 3 * 1024 * 1024;
    for (let i = 0; i < buf.length; i += CS) {
      const slice = buf.subarray(i, i + CS);
      let bin = "";
      for (let j = 0; j < slice.length; j += 0x8000)
        bin += String.fromCharCode.apply(null, slice.subarray(j, j + 0x8000));
      b64.push(btoa(bin));
    }
    return { ok: true, total: buf.length, b64 };
  } catch (e) {
    return { ok: false, error: String(e) };
  }
}
"""

# Fetch blob: <track> subtitles (plain WebVTT blobs, not MediaSource).
FETCH_SUBS_JS = r"""
async () => {
  const out = [];
  for (const t of document.querySelectorAll("track")) {
    const src = t.src || t.getAttribute("src") || "";
    if (!src.startsWith("blob:")) continue;
    try {
      const resp = await fetch(src);
      out.push({ lang: t.srclang || "", label: t.label || "",
                 text: await resp.text() });
    } catch (e) {
      out.push({ lang: t.srclang || "", label: t.label || "",
                 error: String(e) });
    }
  }
  return out;
}
"""

WAIT_FOR_BLOB_JS = r"""
() => {
  const v = document.querySelector("video");
  if (!v) return null;
  const src = v.currentSrc || v.src || "";
  if (src.startsWith("blob:")) return { src, readyState: v.readyState };
  return null;
}
"""

# Called while waiting: get the player going. The site sometimes renders a
# <video> with no src yet, and sometimes just a poster with a Play overlay
# and NO <video> at all -- so we must click Play even when no video exists.
KICK_PLAYER_JS = r"""
() => {
  const v = document.querySelector("video");
  if (v) {
    const src = v.currentSrc || v.src || "";
    if (src.startsWith("blob:")) return "have-blob";
    try { v.muted = true; if (v.paused) v.play().catch(() => {}); } catch (e) {}
  }
  const isVis = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    return r.width > 8 && r.height > 8 && s.visibility !== "hidden" &&
           s.display !== "none" && s.pointerEvents !== "none" && s.opacity !== "0";
  };
  const clicked = (el) => { try { el.click(); return true; } catch (e) { return false; } };
  // 1) Explicit Play button (aria-label="Play") -- dramaexpress renders this
  //    full-size over the poster before the <video> exists.
  for (const el of document.querySelectorAll(
      "button[aria-label*='lay' i], [role=button][aria-label*='lay' i]")) {
    if (isVis(el) && clicked(el)) return "clicked-play";
  }
  // 2) Buttons whose CLASS TOKEN is "play"-ish. Match whole tokens only:
  //    [class*='play'] would also match Tailwind "display-*" classes.
  for (const el of document.querySelectorAll("button, [role=button]")) {
    const cls = "" + (el.className || "");
    if (/(^|[\s_-])play([\s_-]|$)/i.test(cls) && isVis(el) && clicked(el))
      return "clicked-play-class";
  }
  return v ? "waiting" : "no-video";
}
"""


def write_b64_file(b64_chunks, total, out_path: Path) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    written = 0
    with open(out_path, "wb") as f:
        for chunk in b64_chunks:
            data = base64.b64decode(chunk)
            f.write(data)
            written += len(data)
    if written != total:
        print(f"warning: expected {total} bytes, wrote {written}", file=sys.stderr)


def mux_parts(parts, out_path: Path) -> bool:
    """Combine separate audio/video fMP4 parts into one file (stream copy).

    parts: list of (kind, path, total_bytes). Returns True on success, in
    which case the intermediate part files are removed.
    """
    inputs: list[str] = []
    for _kind, path, _total in parts:
        inputs += ["-i", str(path)]
    try:
        from static_ffmpeg import run as ff
        ffmpeg, _ffprobe = ff.get_or_fetch_platform_executables_else_raise()
    except Exception as exc:  # noqa: BLE001 - report, never crash the run
        print(f"[!] ffmpeg unavailable ({exc}); leaving parts separate",
              file=sys.stderr)
        return False
    proc = subprocess.run(
        [ffmpeg, "-y", *inputs, "-c", "copy", str(out_path)],
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        tail = (proc.stderr or "").strip().splitlines()[-1:]
        print(f"[!] ffmpeg mux failed: {' '.join(tail) or proc.returncode}",
              file=sys.stderr)
        return False
    keep = bool(os.environ.get("RS_KEEP_PARTS"))
    if keep:
        print("[!] RS_KEEP_PARTS set: keeping intermediate part files")
    for _kind, path, _total in parts:
        if keep:
            continue
        try:
            path.unlink()
        except OSError:
            pass
    print(f"[+] muxed {len(parts)} tracks -> {out_path} "
          f"({out_path.stat().st_size} bytes)")
    return True


def trim_to_duration(path: Path, after_ts: float) -> Path:
    """Drop segments the player appended AFTER the episode ended.

    Once playback finishes the site buffers the NEXT episode into the same
    MediaSource (tfdt continues just past the episode's end), so those
    fragments land in our captured part. Removing whole top-level boxes is
    byte-exact -- no re-encode needed.

    `after_ts` is a timestamp in seconds (media timeline): the first moof
    whose tfdt starts beyond it is considered foreign and gets cut, together
    with any init (ftyp/moov/free/skip) directly before it.
    """
    if after_ts <= 0:
        if os.environ.get("RS_TRIM_DEBUG"):
            print(f"[trimdbg] skip: after_ts={after_ts!r}", file=sys.stderr)
        return path
    import struct as _st
    dbg = bool(os.environ.get("RS_TRIM_DEBUG"))
    try:
        data = path.read_bytes()
        size = len(data)
        boxes = []  # (type, offset, size)
        pos = 0
        while pos + 8 <= size:
            bsize, btype = _st.unpack(">I4s", data[pos:pos + 8])
            hdr = 8
            if bsize == 1:
                if pos + 16 > size:
                    break
                bsize = _st.unpack(">Q", data[pos + 8:pos + 16])[0]
                hdr = 16
            elif bsize == 0:
                bsize = size - pos
            if bsize < hdr or pos + bsize > size:
                if dbg:
                    print(f"[trimdbg] box walk STOPPED at pos={pos} "
                          f"type={btype!r} bsize={bsize} (file size {size}); "
                          f"{len(boxes)} boxes parsed so far", file=sys.stderr)
                break
            boxes.append((btype, pos, bsize))
            pos += bsize
        if dbg:
            kinds = [t.decode("latin1", "replace") for t, _p, _s in boxes]
            print(f"[trimdbg] file={path.name} size={size} boxes={len(boxes)} "
                  f"first={kinds[:6]} last={kinds[-6:]} "
                  f"ftyp={kinds.count('ftyp')} moov={kinds.count('moov')} "
                  f"moof={kinds.count('moof')}", file=sys.stderr)

        def _timescale(moov: bytes):
            # mdhd (media) timescale is what tfdt ticks in; fall back to mvhd.
            for tag in (b"mdhd", b"mvhd"):
                j = moov.find(tag)
                if j >= 0 and j + 8 <= len(moov):
                    ver = moov[j + 4]
                    off = j + 16 if ver == 0 else j + 24
                    if off + 4 <= len(moov):
                        v = _st.unpack(">I", moov[off:off + 4])[0]
                        if 1000 <= v <= 1_000_000:
                            return v
            return None

        cur_ts = None
        cut = None
        ratios = []
        prev_base = None
        for idx, (btype, st, sz) in enumerate(boxes):
            if btype == b"moov":
                t = _timescale(data[st:st + sz])
                if dbg:
                    print(f"[trimdbg] moov@{st}: timescale={t}", file=sys.stderr)
                if t:
                    cur_ts = t
            elif btype == b"moof" and cur_ts:
                d = data[st:st + sz]
                i = d.find(b"tfdt")
                if i < 0 or i + 12 > len(d):
                    if dbg:
                        print(f"[trimdbg] moof@{st}: NO tfdt", file=sys.stderr)
                    continue
                if d[i + 4] == 1:
                    base = _st.unpack(">Q", d[i + 8:i + 16])[0]
                else:
                    base = _st.unpack(">I", d[i + 8:i + 12])[0]
                ts_sec = base / cur_ts
                ratios.append(ts_sec)
                # Foreign content shows up two ways: timestamps past our
                # episode, or -- far more common -- a RESTART: the next
                # episode is buffered from t=0, so tfdt jumps backwards.
                restart = prev_base is not None and ts_sec < prev_base - 0.5
                if dbg and restart:
                    print(f"[trimdbg] moof@{st}: timeline RESTART "
                          f"{prev_base} -> {ts_sec}", file=sys.stderr)
                prev_base = ts_sec
                if ts_sec > after_ts or restart:
                    # Cut at the start of that fragment's segment (a fresh
                    # ftyp/moov init usually precedes it), not mid-segment.
                    k = idx
                    while k > 0 and boxes[k - 1][0] in (
                        b"ftyp", b"moov", b"free", b"skip"
                    ):
                        k -= 1
                    cut = boxes[k][1]
                    break
        if dbg:
            print(f"[trimdbg] moofs with ts: {len(ratios)}; "
                  f"first={ratios[:3]} last={ratios[-3:]}; "
                  f"max={max(ratios) if ratios else None}; "
                  f"threshold={after_ts}",
                  file=sys.stderr)
        if cut:
            path.write_bytes(data[:cut])
            print(f"[+] trimmed {size - cut} bytes appended after the "
                  f"episode ended (next-episode prefetch)")
    except Exception as exc:  # noqa: BLE001 - report, never crash the run
        print(f"[!] trim skipped ({exc})", file=sys.stderr)
    return path


def normalize_renditions(path: Path) -> Path:
    """Fix streams that switch quality mid-play (resolution changes).

    The site's player may re-init its SourceBuffer with a different
    rendition part-way through (e.g. 1080x1920 -> 720x1280 at t=5s).
    Chrome handles that re-init natively, but a single MP4 track cannot
    describe two resolutions, so a plain mux decodes to garbage.
    Split the part at init (ftyp) boundaries, re-encode minority-resolution
    segments to the dominant resolution, and concat with stream copy.
    Same-config re-inits (typical for audio) return unchanged -- a plain
    mux already handles those.
    """
    import struct as _st

    try:
        size = path.stat().st_size
        boxes: list[tuple[int, int, str]] = []
        with open(path, "rb") as f:
            pos = 0
            while pos + 8 <= size:
                f.seek(pos)
                hdr = f.read(8)
                if len(hdr) < 8:
                    break
                bsize, btype = _st.unpack(">I4s", hdr)
                if bsize == 1:
                    more = f.read(8)
                    if len(more) < 8:
                        break
                    bsize = _st.unpack(">Q", more)[0]
                elif bsize == 0:
                    bsize = size - pos
                if bsize < 8 or pos + bsize > size:
                    break
                boxes.append((pos, bsize, btype.decode("latin1", "replace")))
                pos += bsize

        ftyps = [p for p, _s, t in boxes if t == "ftyp"]
        if len(ftyps) <= 1:
            return path

        def moov_info(st: int, en: int):
            """(width, height) from tkhd, mvhd timescale of the segment's moov."""
            for (p, s, t) in boxes:
                if t != "moov" or not (st <= p < en):
                    continue
                with open(path, "rb") as f:
                    f.seek(p)
                    d = f.read(s)
                dims = None
                i = d.find(b"tkhd")
                if i >= 4:
                    bsz = _st.unpack(">I", d[i - 4:i])[0]
                    end = i - 4 + bsz
                    if 8 <= end <= len(d):
                        w, h = _st.unpack(">ii", d[end - 8:end])
                        if w > 0 and h > 0:
                            dims = (w >> 16, h >> 16)  # tkhd is 16.16 fixed
                ts = None
                j = d.find(b"mvhd")
                if j >= 0 and j + 20 <= len(d):
                    ts = _st.unpack(">I", d[j + 16:j + 20])[0] or None
                return dims, ts
            return None, None

        segs = []
        for st, en in zip(ftyps, ftyps[1:] + [size]):
            dims, ts = moov_info(st, en)
            segs.append({"st": st, "sz": en - st, "dims": dims, "ts": ts})

        present = [s["dims"] for s in segs if s["dims"]]
        if not present or len(set(present)) == 1:
            return path  # same-config re-init: plain mux copes

        totals: dict[tuple[int, int], int] = {}
        for s in segs:
            if s["dims"]:
                totals[s["dims"]] = totals.get(s["dims"], 0) + s["sz"]
        dom = max(totals, key=totals.get)
        w, h = dom
        ts = next((s["ts"] for s in segs if s["dims"] == dom and s["ts"]), 25000)

        try:
            from static_ffmpeg import run as ff
            ffmpeg, _ffprobe = ff.get_or_fetch_platform_executables_else_raise()
        except Exception as exc:  # noqa: BLE001 - report, never crash the run
            print(f"[!] resolution switch detected but ffmpeg unavailable "
                  f"({exc}); output may not play", file=sys.stderr)
            return path

        seen = ", ".join(f"{d[0]}x{d[1]} ({b // 1024} KB)"
                         for d, b in sorted(totals.items()))
        print(f"[!] stream switches resolution mid-play [{seen}]; "
              f"re-encoding minority segment(s) to {w}x{h}", file=sys.stderr)

        prepared: list[Path] = []
        for idx, s in enumerate(segs):
            raw = Path(f"{path}.seg{idx}.bin")
            with open(path, "rb") as f, open(raw, "wb") as g:
                f.seek(s["st"])
                g.write(f.read(s["sz"]))
            if s["dims"] == dom:
                prepared.append(raw)
                continue
            fixed = Path(f"{path}.seg{idx}.mp4")
            proc = subprocess.run(
                [ffmpeg, "-y", "-v", "error", "-i", str(raw),
                 "-vf", f"scale={w}:{h}", "-c:v", "libx264",
                 "-preset", "veryfast", "-crf", "18", "-an",
                 "-video_track_timescale", str(ts), str(fixed)],
                capture_output=True, text=True,
            )
            if proc.returncode != 0 or not fixed.exists():
                tail = (proc.stderr or "").strip().splitlines()[-1:]
                print(f"[!] segment {idx} re-encode failed: "
                      f"{' '.join(tail) or proc.returncode}", file=sys.stderr)
                prepared.append(raw)  # best effort
                try:
                    fixed.unlink()
                except OSError:
                    pass
            else:
                raw.unlink()
                prepared.append(fixed)

        cat = Path(f"{path}.concat.txt")
        # Absolute paths REQUIRED: the concat demuxer resolves relative
        # entries against the LIST file's directory, not the cwd -- with a
        # relative -o dir like "out/" the paths would get a double prefix
        # ("out/out/file.seg0") and every input goes missing.
        cat.write_text("".join(f"file '{p.resolve()}'\n" for p in prepared))
        merged = Path(f"{path}.normalized.mp4")
        proc = subprocess.run(
            [ffmpeg, "-y", "-v", "error", "-f", "concat", "-safe", "0",
             "-i", str(cat), "-c", "copy", str(merged)],
            capture_output=True, text=True,
        )
        if proc.returncode != 0 or not merged.exists():
            tail = (proc.stderr or "").strip().splitlines()[-1:]
            print(f"[!] normalization concat failed: "
                  f"{' '.join(tail) or proc.returncode}", file=sys.stderr)
        else:
            if os.environ.get("RS_KEEP_PARTS"):
                # Keep an untouched copy of the pre-normalize capture for
                # forensics (normalize replaces the file in place).
                import shutil
                raw_keep = Path(f"{path}.rawcapture")
                shutil.copyfile(path, raw_keep)
                print(f"[!] RS_KEEP_PARTS set: raw capture kept at {raw_keep}",
                      file=sys.stderr)
            merged.replace(path)
            print(f"[+] normalized resolution switch -> {path.name}")
        for p in list(prepared) + [cat]:
            try:
                p.unlink()
            except OSError:
                pass
        if merged.exists():
            try:
                merged.unlink()
            except OSError:
                pass
        return path
    except Exception as exc:  # noqa: BLE001 - never break the main run
        print(f"[!] normalization skipped ({exc})", file=sys.stderr)
        return path


def save_subs(page, out_path: Path) -> None:
    """Fetch blob: <track> subtitles and save one file next to the video.

    Prefers English (srclang=en / label mentions English), otherwise saves
    the first usable track. Output name: <video stem>.en.vtt (or .<lang>.vtt).
    """
    try:
        tracks = page.evaluate(FETCH_SUBS_JS)
    except Exception as exc:  # noqa: BLE001 - never fail the download over subs
        print(f"[!] subtitle fetch failed: {exc}", file=sys.stderr)
        return
    if not tracks:
        return

    def is_en(t: dict) -> bool:
        return ((t.get("lang") or "").lower().startswith("en")
                or "english" in (t.get("label") or "").lower())

    usable = [t for t in tracks
              if "text" in t and (t.get("text") or "").strip()]
    if not usable:
        errs = "; ".join(t.get("error", "empty") for t in tracks)
        print(f"[!] subtitle blob unusable: {errs}", file=sys.stderr)
        return
    chosen = sorted(usable, key=lambda t: 0 if is_en(t) else 1)[0]
    lang = (chosen.get("lang") or "").strip()
    suffix = ".en.vtt" if is_en(chosen) else (
        "." + re.sub(r"[^\w.-]", "", lang or "sub") + ".vtt")
    sub_path = out_path.with_name(out_path.stem + suffix)
    sub_path.write_text(chosen["text"], encoding="utf-8")
    print(f"[+] saved subtitles {sub_path} "
          f"({sub_path.stat().st_size} bytes)")


def name_from_url(url: str) -> str:
    """Derive an output filename stem from the URL's last path segment.

    https://dramaexpress.net/series/kneel-.../episode-2 -> episode-2
    """
    path = urlparse(url).path.rstrip("/")
    stem = path.rsplit("/", 1)[-1] if path else ""
    # Strip a trailing media extension if the URL already has one.
    stem = re.sub(r"\.(mp4|mkv|webm|m4v|mov|ts|avi)$", "", stem, flags=re.I)
    # Make it filesystem-safe.
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", stem).strip(" .")
    return stem or "video"


def sniff_ext(head: bytes) -> str:
    """Guess the container extension from the first bytes of the file."""
    if len(head) >= 12 and head[4:8] == b"ftyp":
        return ".mp4"
    if head[:4] == b"\x1a\x45\xdf\xa3":  # EBML
        return ".webm"
    if head[:4] == b"RIFF" and head[8:12] == b"AVI ":
        return ".avi"
    if head[:4] == b"fLaC":
        return ".flac"
    if len(head) >= 188 and head[0] == 0x47:  # MPEG-TS sync byte
        return ".ts"
    return ".mp4"


def resolve_out(out_arg: str | None, url: str, head: bytes) -> Path:
    """Resolve the output file path.

    -o takes an output DIRECTORY (created on save); the filename is derived
    from the URL plus the sniffed extension. Exception: if the value has a
    media-file extension (e.g. -o clip.mp4), treat it as a full file path.
    """
    filename = name_from_url(url) + sniff_ext(head)
    if not out_arg:
        return Path(filename)
    p = Path(out_arg)
    if p.suffix.lower() in {".mp4", ".mkv", ".webm", ".m4v", ".mov",
                            ".ts", ".avi", ".flac", ".bin"}:
        return p
    return p / filename


def first_bytes(b64_chunks, n: int = 64) -> bytes:
    if not b64_chunks:
        return b""
    raw = base64.b64decode(b64_chunks[0][: 4 * ((n + 2) // 3 + 4)])
    return raw[:n]


def _ffmpeg_exe() -> str | None:
    try:
        from static_ffmpeg import run as ff
        ffmpeg, _ffprobe = ff.get_or_fetch_platform_executables_else_raise()
        return ffmpeg
    except Exception:  # noqa: BLE001 - report, never crash the run
        return None


def parse_master(text: str) -> tuple[list[dict], str | None]:
    """Parse an HLS playlist. Returns (variants, audio_url).

    Each variant is {width, height, bandwidth, url}. Works for master
    playlists (multiple #EXT-X-STREAM-INF renditions) and, when the page
    loads a media playlist directly, returns an empty variant list.
    """
    variants: list[dict] = []
    audio = None
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        ln = lines[i].strip()
        if ln.startswith("#EXT-X-STREAM-INF"):
            res = re.search(r"RESOLUTION=(\d+)x(\d+)", ln)
            bw = re.search(r"BANDWIDTH=(\d+)", ln)
            j = i + 1
            while j < len(lines) and (not lines[j].strip()
                                      or lines[j].lstrip().startswith("#")):
                j += 1
            if j < len(lines):
                variants.append({
                    "width": int(res.group(1)) if res else 0,
                    "height": int(res.group(2)) if res else 0,
                    "bandwidth": int(bw.group(1)) if bw else 0,
                    "url": lines[j].strip(),
                })
            i = j
        elif ln.startswith("#EXT-X-MEDIA") and "TYPE=AUDIO" in ln:
            m = re.search(r'URI="([^"]+)"', ln)
            if m and audio is None:
                audio = m.group(1)
        i += 1
    return variants, audio


def pick_variant(variants: list[dict], quality: str) -> dict | None:
    """Choose a rendition: 'best' (default) or a target height like '720'."""
    if not variants:
        return None
    best = max(variants, key=lambda v: (v["height"], v["bandwidth"]))
    if quality in ("", "best"):
        return best
    try:
        want = int(str(quality).rstrip("pP"))
    except ValueError:
        return best
    pool = [v for v in variants if v["height"] <= want] or variants
    return max(pool, key=lambda v: (v["height"], v["bandwidth"]))


def _http_get_text(url: str, referer: str, ua: str) -> str | None:
    try:
        req = urllib.request.Request(
            url, headers={"User-Agent": ua, "Referer": referer})
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.read().decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        return None


def srt_to_vtt(text: str) -> str:
    body = text.replace("\ufeff", "").replace("\r\n", "\n").strip()
    body = re.sub(r"(\d{2}:\d{2}:\d{2}),(\d{3})", r"\1.\2", body)
    return "WEBVTT\n\n" + body + "\n"


def save_subs_from_srt(srt_url: str, out_path: Path, referer: str,
                       ua: str) -> None:
    try:
        text = fetch_srt_text(srt_url, referer, ua)
        if text:
            write_vtt(text, out_path)
    except Exception as exc:  # noqa: BLE001 - never fail over subs
        print(f"[!] subtitle save failed: {exc}", file=sys.stderr)


def fetch_srt_text(srt_url: str, referer: str, ua: str) -> str | None:
    """Download an SRT file; None unless it actually looks like subtitles."""
    text = _http_get_text(srt_url, referer, ua)
    if not text or "-->" not in text:
        return None
    return text


def write_vtt(text: str, out_path: Path) -> Path:
    """Save a WebVTT sidecar next to the video (episode-1.en.vtt)."""
    sub_path = out_path.with_name(out_path.stem + ".en.vtt")
    sub_path.write_text(srt_to_vtt(text), encoding="utf-8")
    print(f"[+] saved subtitles {sub_path} "
          f"({sub_path.stat().st_size} bytes)")
    return sub_path


def embed_subs(path: Path, srt_text: str) -> bool:
    """Mux the SRT into an existing MP4 as a soft mov_text track (lossless)."""
    ffmpeg = _ffmpeg_exe()
    if not ffmpeg:
        print("[!] ffmpeg unavailable; cannot embed subtitles", file=sys.stderr)
        return False
    tmp_srt = path.with_name(path.stem + ".embed.srt")
    tmp_out = path.with_name(path.stem + ".embed.mp4")
    try:
        tmp_srt.write_text(srt_text, encoding="utf-8")
        proc = subprocess.run(
            [ffmpeg, "-y", "-loglevel", "warning",
             "-i", str(path), "-f", "srt", "-i", str(tmp_srt),
             "-map", "0", "-map", "1:0", "-c", "copy",
             "-c:s", "mov_text", "-metadata:s:s:0", "language=eng",
             str(tmp_out)],
            capture_output=True, text=True,
        )
        if (proc.returncode != 0 or not tmp_out.exists()
                or tmp_out.stat().st_size == 0):
            tail = (proc.stderr or "").strip().splitlines()[-2:]
            print(f"[!] subtitle embed failed: {' | '.join(tail)}",
                  file=sys.stderr)
            return False
        tmp_out.replace(path)
        print(f"[+] embedded subtitles into {path.name}")
        return True
    except Exception as exc:  # noqa: BLE001 - never fail over subs
        print(f"[!] subtitle embed failed: {exc}", file=sys.stderr)
        return False
    finally:
        tmp_srt.unlink(missing_ok=True)
        if tmp_out.exists():
            tmp_out.unlink(missing_ok=True)


def download_hls(video_url: str, audio_url: str | None, out_path: Path,
                 referer: str, ua: str) -> bool:
    """Download one HLS rendition (plus its audio track) with ffmpeg."""
    ffmpeg = _ffmpeg_exe()
    if not ffmpeg:
        print("[!] ffmpeg unavailable (pip install static-ffmpeg)",
              file=sys.stderr)
        return False
    # The CDN answers "451 origin not allowed" unless a Referer from the
    # site is sent; ffmpeg needs it per input (options bind to the next -i).
    headers = f"Referer: {referer}\r\n"
    args = [ffmpeg, "-y", "-loglevel", "warning",
            "-user_agent", ua, "-headers", headers, "-i", video_url]
    if audio_url:
        args += ["-user_agent", ua, "-headers", headers, "-i", audio_url]
    args += ["-map", "0:v:0"]
    if audio_url:
        args += ["-map", "1:a:0"]
    else:
        # Some packs (e.g. crazymaplestudios TS playlists) carry muxed audio
        # inside the video variant; map it when present, ignore when absent.
        args += ["-map", "0:a:0?"]
    args += ["-c", "copy", str(out_path)]
    out_path.parent.mkdir(parents=True, exist_ok=True)
    print(f"[*] downloading HLS stream -> {out_path}")
    proc = subprocess.run(args, capture_output=True, text=True)
    if proc.returncode != 0:
        tail = (proc.stderr or "").strip().splitlines()[-3:]
        print(f"[!] ffmpeg download failed: {' | '.join(tail) or proc.returncode}",
              file=sys.stderr)
        return False
    print(f"[+] saved {out_path} ({out_path.stat().st_size} bytes)")
    return True


def run(url: str, out_arg: str | None, timeout_s: int, headed: bool,
        play_through: bool, quality: str = "best",
        subs_mode: str = "both") -> int:
    with sync_playwright() as pw:
        # Use the real installed Chrome (channel="chrome"): Cloudflare blocks
        # Playwright's bundled Chromium (TLS/fingerprint based, HTTP 403) even
        # headed, while real Chrome passes. Headless real Chrome works too
        # (verified byte-identical output); pass --headed if a site balks.
        browser = pw.chromium.launch(
            channel="chrome",
            headless=not headed,
            args=[
                "--autoplay-policy=no-user-gesture-required",
                # NOTE: do NOT add --disable-blink-features=AutomationControlled
                # here: tested against dramaexpress.net it makes the page load
                # (HTTP 200) but the player never creates the <video> element.
            ],
        )
        # No UA override: real Chrome's own UA/UA-CH is consistent with its
        # TLS fingerprint; a spoofed older UA would be an easy mismatch.
        context = browser.new_context(viewport={"width": 1280, "height": 720})
        context.add_init_script(INIT_SCRIPT)
        page = context.new_page()

        # The player is fed by a standard HLS pack (master playlist with
        # fixed renditions + separate audio). Capturing the manifest URL
        # lets us download ONE rendition directly with ffmpeg: no playback,
        # no MSE reassembly, no mid-stream rendition switching, no
        # next-episode prefetch. Subtitle (.srt) URLs are also requested.
        found: dict = {"masters": [], "srt": []}

        def on_response(resp):
            u = resp.url
            if u.endswith(".srt"):
                if u not in found["srt"]:
                    found["srt"].append(u)
                return
            if ".m3u8" not in u:
                return
            if any(m["url"] == u for m in found["masters"]):
                return
            try:
                text = resp.text()
            except Exception:  # noqa: BLE001 - body may be gone
                return
            if "#EXT-X-STREAM-INF" in text or "#EXT-X-TARGETDURATION" in text:
                found["masters"].append({"url": u, "text": text})

        page.on("response", on_response)

        print(f"[*] opening {url}")
        page.goto(url, wait_until="domcontentloaded", timeout=timeout_s * 1000)

        # Wait for an HLS manifest (preferred) or a <video> with a blob: src,
        # kicking the player if it waits for a click before starting.
        print("[*] looking for HLS manifest / <video blob:...>")
        blob = None
        deadline = time.time() + timeout_s
        last_note = 0.0
        while time.time() < deadline:
            if found["masters"]:
                break
            blob = page.evaluate(WAIT_FOR_BLOB_JS)
            if blob:
                # Plain-Blob sites expose no manifest; give a possible HLS
                # manifest a short grace period before falling back.
                for _ in range(6):
                    if found["masters"]:
                        break
                    page.wait_for_timeout(500)
                break
            state = page.evaluate(KICK_PLAYER_JS)
            now = time.time()
            if now - last_note >= 10:
                print(f"    ... still waiting ({state})")
                last_note = now
            page.wait_for_timeout(500)

        if found["masters"]:
            master = found["masters"][0]
            variants, audio_url = parse_master(master["text"])
            if not variants:
                # A media playlist was loaded directly: it is the rendition.
                variants = [{"width": 0, "height": 0, "bandwidth": 0,
                             "url": master["url"]}]
            chosen = pick_variant(variants, quality)
            if not chosen:
                print("error: could not parse the HLS playlist",
                      file=sys.stderr)
                browser.close()
                return 6
            sizes = ", ".join(f"{v['width']}x{v['height']}"
                              for v in variants if v["height"])
            if sizes:
                print(f"[+] renditions: {sizes}")
            print(f"[+] using {chosen['width']}x{chosen['height']} "
                  f"(audio: {'separate playlist' if audio_url else 'in stream'})")
            page_url = urlparse(url)
            referer = f"{page_url.scheme}://{page_url.netloc}/"
            try:
                ua = page.evaluate("() => navigator.userAgent")
            except Exception:  # noqa: BLE001
                ua = ""
            out_path = resolve_out(out_arg, url, b"")
            srt_text = None
            if found["srt"] and subs_mode != "none":
                srt_text = fetch_srt_text(found["srt"][0], referer, ua)
            if not found["srt"] and blob and subs_mode in ("both", "sidecar"):
                save_subs(page, out_path)  # blob <track> fallback
            browser.close()
            if download_hls(chosen["url"], audio_url, out_path,
                            referer, ua):
                if srt_text:
                    if subs_mode in ("both", "embed"):
                        embed_subs(out_path, srt_text)
                    if subs_mode in ("both", "sidecar"):
                        write_vtt(srt_text, out_path)
                return 0
            return 7

        if not blob:
            print("error: no HLS manifest or <video> with a blob: src "
                  f"found within {timeout_s}s", file=sys.stderr)
            browser.close()
            return 2

        print(f"[+] found video blob: {blob['src']}")

        # Path 1: fetch the blob directly (plain Blob case).
        print("[*] trying fetch(blobUrl) in page context...")
        result = page.evaluate(FETCH_BLOB_JS, blob["src"])
        if result.get("ok"):
            print(f"[+] fetched {result['total']} bytes")
            out_path = resolve_out(out_arg, url, first_bytes(result["b64"]))
            write_b64_file(result["b64"], result["total"], out_path)
            print(f"[+] saved {out_path} ({out_path.stat().st_size} bytes)")
            if subs_mode != "none":
                page_url = urlparse(url)
                referer = f"{page_url.scheme}://{page_url.netloc}/"
                try:
                    ua = page.evaluate("() => navigator.userAgent")
                except Exception:  # noqa: BLE001
                    ua = ""
                srt_text = (fetch_srt_text(found["srt"][0], referer, ua)
                            if found["srt"] else None)
                if srt_text:
                    if subs_mode in ("both", "embed"):
                        embed_subs(out_path, srt_text)
                    if subs_mode in ("both", "sidecar"):
                        write_vtt(srt_text, out_path)
                elif subs_mode in ("both", "sidecar"):
                    save_subs(page, out_path)
            browser.close()
            return 0
        print(f"[-] fetch failed ({result.get('error')}) -- "
              "blob is likely a MediaSource, falling back to capture")

        # Path 2: MediaSource capture -- play through and collect segments.
        if not play_through:
            browser.close()
            return 3

        print("[*] muting and playing video to capture appended segments...")
        page.evaluate(
            """() => {
                 const v = document.querySelector("video");
                 v.muted = true; v.volume = 0;
                 v.play().catch(() => {});
               }"""
        )
        # Wait for playback to finish. The deadline is derived from the media
        # duration -- reusing --timeout here would abort mid-episode (a 149s
        # episode with --timeout 90 captures only the first ~90s). Duration is
        # often unknown until metadata loads, so it is re-read every iteration.
        start = time.time()
        duration = 0.0
        deadline = start + timeout_s
        last_pos = None
        stalled_since = time.time()
        last_note = 0.0
        finished = False
        max_pos = 0.0
        while time.time() < deadline:
            st = page.evaluate(
                """() => {
                     const v = document.querySelector("video");
                     if (!v) return { gone: true };
                     const d = v.duration;
                     return { ended: !!v.ended, err: !!v.error,
                              t: v.currentTime || 0, paused: !!v.paused,
                              dur: (d && isFinite(d)) ? d : 0 };
                   }"""
            )
            if st.get("gone") or st.get("ended") or st.get("err"):
                finished = True
                break
            dur = st.get("dur") or 0
            if dur > duration:  # metadata became known (or duration grew)
                duration = dur
                deadline = start + max(timeout_s, duration * 2 + 60)
            if st.get("paused"):
                page.evaluate(KICK_PLAYER_JS)
            pos = st.get("t") or 0
            if pos > max_pos:
                max_pos = pos
            # Stop at the first full pass: a large backward jump means the
            # player looped (further appends would duplicate the stream and
            # corrupt timestamps), and reaching the end means capture is done.
            if last_pos is not None and (
                pos < last_pos - 5
                or (duration > 0 and pos >= duration - 0.5)
            ):
                finished = True
                break
            if last_pos is None or pos > last_pos:
                last_pos, stalled_since = pos, time.time()
            now = time.time()
            if now - last_note >= 15:
                print(f"    ... playing {pos:.0f}/{duration:.0f}s")
                last_note = now
            if now - stalled_since > 60:
                print("warning: playback stalled for 60s; "
                      "capturing what was appended", file=sys.stderr)
                break
            page.wait_for_timeout(1000)
        else:
            print("warning: playback deadline reached; "
                  "capturing what was appended", file=sys.stderr)
        if finished:
            print("[+] playback finished")
            # Stop the player at once: after the end it starts buffering the
            # NEXT episode into the same MediaSource (caught by
            # trim_to_duration, but no reason to let it append at all).
            try:
                page.evaluate(
                    "() => { const v = document.querySelector('video');"
                    " if (v) v.pause(); }"
                )
            except Exception:
                pass
        page.wait_for_timeout(1500)

        # Timestamp after which captured fragments are NOT ours anymore.
        # v.duration is unreliable for this: buffering the next episode into
        # the same MediaSource inflates it (149s episode reports 204s), which
        # silently disabled trimming (threshold grew with the junk). Anchor
        # on how far playback actually reached instead; the half-duration
        # guard keeps an early `gone`/removed element from cutting real
        # content short.
        if finished and max_pos > 0 and (
            duration <= 0 or max_pos >= duration * 0.5
        ):
            trim_at = max_pos - 1.0
        else:
            trim_at = duration + 1.0
        if os.environ.get("RS_TRIM_DEBUG"):
            print(f"[trimdbg] finished={finished} max_pos={max_pos} "
                  f"duration={duration} -> trim_at={trim_at}",
                  file=sys.stderr)

        mimes = page.evaluate(
            "() => Object.keys(window.__extractPartsByMime)"
        )
        if not mimes:
            print("error: no MediaSource segments were captured", file=sys.stderr)
            browser.close()
            return 4

        print(f"[+] captured segments for: {', '.join(mimes)}")
        if len(mimes) > 1:
            # Separate audio/video buffers: write each with a UNIQUE suffix
            # (video/mp4 and audio/mp4 both used to sanitize to "_mp4", so
            # the second buffer silently overwrote the first), then mux them
            # into a single file.
            first = page.evaluate(READ_MSE_JS, [mimes[0], 3 * 1024 * 1024])
            out_path = resolve_out(out_arg, url, first_bytes(first["b64"]))
            base = out_path.with_suffix("")
            parts = []
            for i, mime in enumerate(mimes):
                kind = mime.split("/")[0].strip()  # 'video' | 'audio'
                ext = ".mp4" if "mp4" in mime else ".m4s"
                part_path = Path(f"{base}_{kind}{ext}")
                res = first if i == 0 else page.evaluate(
                    READ_MSE_JS, [mime, 3 * 1024 * 1024])
                write_b64_file(res["b64"], res["total"], part_path)
                part_path = trim_to_duration(part_path, trim_at)
                part_path = normalize_renditions(part_path)
                parts.append((kind, part_path, part_path.stat().st_size))
                print(f"[+] saved {part_path} ({res['total']} bytes)")
            if mux_parts(parts, out_path):
                save_subs(page, out_path)
                browser.close()
                return 0
            names = ", ".join(str(p) for _k, p, _n in parts)
            print("[!] could not mux automatically; combine the parts "
                  f"yourself:\n    ffmpeg -i <video> -i <audio> -c copy "
                  f"{out_path}\n    parts: {names}", file=sys.stderr)
            browser.close()
            return 5

        mime = mimes[0]
        res = page.evaluate(READ_MSE_JS, [mime, 3 * 1024 * 1024])
        out_path = resolve_out(out_arg, url, first_bytes(res["b64"]))
        write_b64_file(res["b64"], res["total"], out_path)
        trim_to_duration(out_path, trim_at)
        normalize_renditions(out_path)
        print(f"[+] saved {out_path} ({out_path.stat().st_size} bytes)")
        save_subs(page, out_path)
        browser.close()
        return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Extract blob: video from a page")
    ap.add_argument("url", help="page URL containing the <video> element")
    ap.add_argument("-o", "--out", default=None,
                    help="output directory (created if missing); the filename "
                         "comes from the URL, e.g. -o ~/Videos -> "
                         "~/Videos/episode-2.mp4 (a value with a media "
                         "extension like -o clip.mp4 is used as the file "
                         "path directly)")
    ap.add_argument("--timeout", type=int, default=60,
                    help="seconds to wait for the manifest / blob element")
    ap.add_argument("--headed", action="store_true",
                    help="show the browser window (fallback if a site "
                         "misbehaves in headless mode)")
    ap.add_argument("--no-playthrough", action="store_true",
                    help="skip the MediaSource play-through fallback")
    ap.add_argument("--quality", default="best",
                    help="HLS rendition: 'best' (default) or a height, "
                         "e.g. 1080, 720, 540")
    ap.add_argument("--subs", choices=["both", "embed", "sidecar", "none"],
                    default="both",
                    help="subtitles: 'both' (default) = soft track inside "
                         "the mp4 + .en.vtt sidecar; 'embed' = only the "
                         "mp4 track; 'sidecar' = only the .vtt file; "
                         "'none' = skip subtitles")
    args = ap.parse_args()
    return run(args.url, args.out, args.timeout, args.headed,
               not args.no_playthrough, args.quality, args.subs)


if __name__ == "__main__":
    sys.exit(main())
