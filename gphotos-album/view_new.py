# /// script
# requires-python = ">=3.11"
# dependencies = ["pillow>=10", "pillow-heif>=0.16", "imageio-ffmpeg>=0.5"]
# ///
"""A viewing page for the items a top-up added to a shared album.

    uv run view_new.py --stage "E:\\Kids Photos\\stage\\<album>" --library "E:\\Kids Photos" \\
        --since 2026-12-09T17:00 --out ..\\picks\\album_new_20261209

Picks the manifest's items first listed at or after --since (gphotos_album.py list stamps
`first_listed` on each new item), in album order, and writes <out>/index.html with its media
in <out>/media/: each photo's full-resolution file (a HEIC as a full-size JPEG, since browsers
can't show HEIC) opened on click, every video and motion clip playable (a Pixel motion photo's
clip cut out of its JPEG; a codec Chrome can't play re-encoded to H.264), each labeled with its
date, who added it and, for a file with no date of its own, the caveat that Google's date can be
the upload day. Files come from the library copy when reconcile found one, else the stage.
"""
from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import os
import re
import shutil
import subprocess
import sys

from PIL import Image, ImageOps
import pillow_heif
import imageio_ffmpeg

pillow_heif.register_heif_opener()
FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
WEB_IMAGE = {".jpg", ".jpeg", ".png", ".gif", ".webp"}
WEB_VIDEO = {"h264", "vp8", "vp9", "av1"}
WEB_AUDIO = {"aac", "mp3", "opus", "vorbis"}
THUMB = 720


def when(iso: str) -> str:
    t = dt.datetime.fromisoformat(iso)
    return f"{t:%a %b} {t.day}, {t.year}, {t.hour % 12 or 12}:{t:%M}{'am' if t.hour < 12 else 'pm'}"


def source(stage: str, library: str, f: dict) -> str | None:
    """The library copy reconcile found, else the stage file."""
    for base, rel in ((library, f.get("library_path")), (stage, f.get("path"))):
        if rel:
            p = os.path.join(base, rel.replace("/", os.sep))
            if os.path.exists(p):
                return p
    return None


def probe(path: str) -> tuple[str | None, str | None]:
    """(video codec, audio codec) from ffmpeg's own report."""
    r = subprocess.run([FFMPEG, "-hide_banner", "-i", path], capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    v = re.search(r"Stream #.*?Video: (\w+)", r.stderr)
    a = re.search(r"Stream #.*?Audio: (\w+)", r.stderr)
    return (v.group(1) if v else None), (a.group(1) if a else None)


def ffmpeg(*args: str):
    subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", *args], check=True)


def web_video(src: str, dst_stem: str) -> tuple[str, str]:
    """A copy the browser can play (<stem>.mp4) and a poster frame (<stem>.poster.jpg)."""
    vcodec, acodec = probe(src)
    out = dst_stem + ".mp4"
    # only the first audio track: iPhones add a spatial one (apple_apac) ffmpeg can't decode
    v = ["-c:v", "copy"] if vcodec in WEB_VIDEO else [
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p"]
    au = ["-c:a", "copy"] if acodec in WEB_AUDIO else ["-c:a", "aac", "-b:a", "160k"]
    if src.lower().endswith(".mp4") and vcodec in WEB_VIDEO and (acodec is None or acodec in WEB_AUDIO):
        shutil.copyfile(src, out)
    else:
        ffmpeg("-threads", "3", "-i", src, "-map", "0:v:0", "-map", "0:a:0?", *v, *au,
               "-threads", "3", "-movflags", "+faststart", out)
    poster = dst_stem + ".poster.jpg"
    ffmpeg("-i", out, "-frames:v", "1", "-vf", f"scale='min({THUMB},iw)':-2", poster)
    return out, poster


def embedded_clip(path: str) -> bytes | None:
    """The MP4 a Pixel/Samsung motion photo carries after its JPEG (located by its XMP)."""
    with open(path, "rb") as f:
        data = f.read()
    head = data[:512 * 1024]
    n = None
    m = re.search(rb'Item:Semantic="MotionPhoto"[^>]*?Item:Length="(\d+)"', head) or \
        re.search(rb'Item:Length="(\d+)"[^>]*?Item:Semantic="MotionPhoto"', head) or \
        re.search(rb'MicroVideoOffset="(\d+)"', head)
    if m:
        n = int(m.group(1))
    if n and 0 < n < len(data) and data[len(data) - n + 4:len(data) - n + 8] == b"ftyp":
        return data[len(data) - n:]
    i = data.rfind(b"ftyp")
    return data[i - 4:] if i > 4 else None


def still(src: str, dst_stem: str) -> tuple[str, str, int, int]:
    """(full-resolution file, thumbnail, width, height) for a photo."""
    ext = os.path.splitext(src)[1].lower()
    with Image.open(src) as im:
        im = ImageOps.exif_transpose(im)
        w, h = im.size
        if ext in WEB_IMAGE:
            full = dst_stem + ext
            shutil.copyfile(src, full)
        else:
            full = dst_stem + ".full.jpg"
            im.convert("RGB").save(full, quality=92)
        thumb = dst_stem + ".thumb.jpg"
        t = im.convert("RGB")
        t.thumbnail((THUMB, THUMB))
        t.save(thumb, quality=85)
    return full, thumb, w, h


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--stage", required=True)
    ap.add_argument("--library", required=True, help="photo-collector library root")
    ap.add_argument("--since", required=True, help="items first listed at or after this local time (ISO)")
    ap.add_argument("--out", required=True, help="page folder (index.html, media/)")
    ap.add_argument("--title", help="page title (default: the album's, with the date)")
    a = ap.parse_args()

    with open(os.path.join(a.stage, "_gphotos", "manifest.json"), encoding="utf-8") as f:
        m = json.load(f)
    since = dt.datetime.fromisoformat(a.since).replace(tzinfo=None)   # local wall time, as stamped
    items = sorted((r for r in m["items"].values()
                    if r.get("first_listed") and dt.datetime.fromisoformat(r["first_listed"]) >= since
                    and not r.get("removed_from_album")),
                   key=lambda r: r["album_index"])
    if not items:
        print(f"nothing first listed since {a.since}: no page written")
        return
    media = os.path.join(a.out, "media")
    os.makedirs(media, exist_ok=True)
    rel = lambda p: os.path.relpath(p, a.out).replace(os.sep, "/")

    cards, problems = [], []
    for n, r in enumerate(items, 1):
        stem = os.path.join(media, f"{n:03}_{re.sub(r'[^A-Za-z0-9_.-]', '_', os.path.splitext(r.get('filename') or r['id'])[0])}")
        src = source(a.stage, a.library, r)
        lib = r.get("library_path") or ""
        notes = []
        # collect found no date in the file (photos/undated/, videos/undated-2/): `taken` is Google's
        if re.search(r"(^|/)undated(-\d+)?/", lib):
            notes.append("No date in the file itself: this is Google's date, which can be the day it "
                         "was uploaded rather than taken.")
        if r.get("outcome") == "exact-duplicate":
            notes.append("The library already had these exact bytes.")
        elif r.get("outcome") == "near-duplicate":
            notes.append("The library already had a near copy; that copy is kept.")
        elif r.get("outcome") == "failed" or r["status"] in ("failed", "listed"):
            notes.append("Download failed" + (f": {r['error']}" if r.get("error") else "") + ".")
        body = ""
        try:
            if not src:
                body = f'<div class="missing">no file ({html.escape(r["status"])})</div>'
            elif r["kind"] == "video":
                v, poster = web_video(src, stem)
                body = (f'<video controls preload="metadata" poster="{rel(poster)}" src="{rel(v)}"></video>')
            else:
                full, thumb, w, h = still(src, stem)
                body = (f'<a class="full" href="{rel(full)}" data-w="{w}" data-h="{h}">'
                        f'<img loading="lazy" src="{rel(thumb)}" alt=""></a>')
                clip_src = source(a.stage, a.library, r["clip"]) if r.get("clip") else None
                clip_path = None
                if clip_src:
                    clip_path, _ = web_video(clip_src, stem + ".clip")
                elif r["kind"] == "motion-photo":
                    b = embedded_clip(src)
                    if b:
                        raw = stem + ".embedded.mp4"
                        with open(raw, "wb") as f:
                            f.write(b)
                        clip_path, _ = web_video(raw, stem + ".clip")
                        os.remove(raw)
                    else:
                        notes.append("Motion photo, but its clip didn't download.")
                if clip_path:
                    body += (f'<div class="cliplabel">motion clip</div>'
                             f'<video class="clip" controls loop muted playsinline preload="metadata" '
                             f'src="{rel(clip_path)}"></video>')
        except Exception as e:  # noqa: BLE001 - one bad file shouldn't lose the page
            problems.append(f"{r['id']}: {e}")
            body += f'<div class="missing">could not prepare: {html.escape(str(e))}</div>'
        kind = {"photo": "photo", "video": "video", "motion-photo": "motion photo"}[r["kind"]]
        length = f", {r['video_ms'] / 1000:.0f} s" if r.get("video_ms") else ""
        cards.append(
            f'<div class="card">{body}<div class="lab">'
            f'<div class="date">{when(r["taken"])}</div>'
            f'<div>added by <b>{html.escape(r.get("owner") or "?")}</b></div>'
            f'<div class="meta">#{r["album_index"] + 1} in album · {kind}{length} · '
            f'{html.escape(r.get("filename") or "")}</div>'
            + "".join(f'<div class="note">{html.escape(t)}</div>' for t in notes)
            + "</div></div>")

    title = a.title or f"{m['album']['title']}: new since {when(a.since)}"
    page = PAGE.replace("{{title}}", html.escape(title)).replace(
        "{{sub}}", html.escape(f"{len(items)} new item{'s' if len(items) != 1 else ''}, in album order "
                               f"(newest first). Album listed {when(m['album']['listed_at'])}.")
    ).replace("{{cards}}", "\n".join(cards))
    with open(os.path.join(a.out, "index.html"), "w", encoding="utf-8", newline="\n") as f:
        f.write(page)
    print(f"{len(items)} items -> {os.path.join(a.out, 'index.html')}")
    for p in problems:
        print("PROBLEM", p)
    if problems:
        sys.exit(1)


PAGE = """<!doctype html><meta charset="utf-8"><title>{{title}}</title>
<style>
body{font-family:sans-serif;margin:0 16px 40px;background:#1d1d1d;color:#eee}
h2{margin:14px 0 2px}.sub{color:#bbb;font-size:13px;margin-bottom:12px}
#grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(340px,1fr));gap:14px}
.card{background:#2a2a2a;border-radius:6px;padding:8px}
.card img,.card video{display:block;width:100%;max-height:70vh;object-fit:contain;background:#111}
.card a.full{cursor:zoom-in}
.cliplabel{font-size:11px;color:#bbb;margin:6px 0 2px}
.lab{font-size:13px;margin-top:6px;line-height:1.45}.date{font-size:15px;color:#f5c400}
.meta{color:#aaa;font-size:12px;word-break:break-all}
.note{color:#ffb36b;font-size:12px;margin-top:3px;overflow-wrap:anywhere}
.missing{padding:40px 10px;text-align:center;color:#f77;background:#111}
#box{position:fixed;inset:0;background:rgba(0,0,0,.94);display:none;z-index:9;overflow:auto}
#box.on{display:block}#box img{display:block;margin:auto;max-width:100vw;max-height:100vh;cursor:zoom-in}
#box.px img{max-width:none;max-height:none;cursor:zoom-out}
#boxbar{position:fixed;top:6px;right:10px;font-size:13px;color:#ccc;background:#000a;padding:4px 8px;z-index:10}
</style>
<h2>{{title}}</h2>
<div class="sub">{{sub}} Click a photo for its full-resolution file (fit to the window; click
again for actual pixels; ← / → step, Esc closes).</div>
<div id="grid">
{{cards}}
</div>
<div id="box"><div id="boxbar"></div><img alt=""></div>
<script>
const links=[...document.querySelectorAll('a.full')],box=document.getElementById('box'),
img=box.querySelector('img'),bar=document.getElementById('boxbar');let at=-1;
function show(i){at=(i+links.length)%links.length;const l=links[at];img.src=l.href;
box.className='on';bar.textContent=`${at+1} / ${links.length} · ${l.dataset.w}×${l.dataset.h} px`;}
links.forEach((l,i)=>l.addEventListener('click',e=>{e.preventDefault();show(i)}));
img.addEventListener('click',e=>{e.stopPropagation();box.classList.toggle('px')});
box.addEventListener('click',()=>{box.className='';img.src='';at=-1});
addEventListener('keydown',e=>{if(at<0)return;if(e.key=='Escape')box.click();
else if(e.key=='ArrowRight')show(at+1);else if(e.key=='ArrowLeft')show(at-1)});
</script>
"""

if __name__ == "__main__":
    main()
