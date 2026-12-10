# /// script
# requires-python = ">=3.11"
# dependencies = ["pillow", "pillow-heif", "numpy"]
# ///
"""Christmas-card photo candidates from a photo-collector library (read only).

  filter   pool -> cheap filter (size, screenshots, bursts) + previews
  grid     5x5 contact sheets of the filtered pool
  refine   3x3 sheets of the ids listed in a scores file
  picker   full-res images + picker manifest + index.html from a shortlist

The library is never written. Work files go under --work.
"""
import argparse
import csv
import html
import json
import os
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont, ImageOps
from pillow_heif import register_heif_opener

register_heif_opener()
Image.MAX_IMAGE_PIXELS = None


def font(size):
    for name in ("arialbd.ttf", "arial.ttf", "DejaVuSans-Bold.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            pass
    return ImageFont.load_default()


def stamp(s):
    return datetime.fromisoformat(s) if s else None


# ---------------------------------------------------------------- filter

def load_pool(lib, year):
    man = json.loads((lib / "_metadata" / "manifest.json").read_text(encoding="utf-8"))
    feat_p = lib / "_metadata" / "dedup" / "features.json"
    feats = json.loads(feat_p.read_text(encoding="utf-8")) if feat_p.exists() else {}
    pool = []
    for h, v in man["files"].items():
        p = v["path"]
        if v.get("kind") != "photo":
            continue  # videos, large videos and Live clips stay out
        parts = p.split("/")
        if parts[0] != "photos" or not parts[1].split("-")[0] == str(year):
            continue
        pool.append({"hash": h, "path": p, "date": v.get("date") or "", "size": v["size"],
                     "feat": feats.get(h, {})})
    pool.sort(key=lambda r: (r["date"], r["path"]))
    return pool


def analyse(lib, work, rec):
    """Decode once: oriented size, sharpness, small grey thumb, a 640 px preview."""
    prev = work / "prev" / (rec["hash"][:16] + ".jpg")
    with Image.open(lib / rec["path"]) as im:
        w, h = im.size
        if im.getexif().get(0x0112, 1) in (5, 6, 7, 8):
            w, h = h, w
        im.draft("RGB", (2048, 2048))  # JPEG: decode at reduced scale
        small = ImageOps.exif_transpose(im).convert("RGB")
        small.thumbnail((1024, 1024), Image.LANCZOS)
    g = np.asarray(small.convert("L"), dtype=np.float32)
    lap = (-4 * g[1:-1, 1:-1] + g[:-2, 1:-1] + g[2:, 1:-1] + g[1:-1, :-2] + g[1:-1, 2:])
    sharp = float(lap.var())
    thumb = np.asarray(small.convert("L").resize((24, 24), Image.BILINEAR), dtype=np.float32)
    if not prev.exists():
        p = small.copy()
        p.thumbnail((640, 640), Image.LANCZOS)
        p.save(prev, quality=88)
    return {"w": w, "h": h, "sharp": sharp, "thumb": thumb}


def is_screenshot(rec):
    name = rec["path"].rsplit("/", 1)[-1].lower()
    f = rec["feat"]
    if "screenshot" in name or "screen_shot" in name or "screen shot" in name:
        return True
    # Phone screenshots are PNGs with no camera make, though some are JPEG bytes under a
    # .png name, so the extension counts as well as the format. WebP is left alone: photos
    # shared through messaging apps arrive as WebP with their metadata stripped.
    png = f.get("format") == "PNG" or name.endswith(".png")
    return png and not f.get("make")


def cmd_filter(a):
    lib, work = Path(a.library), Path(a.work)
    (work / "prev").mkdir(parents=True, exist_ok=True)
    pool = load_pool(lib, a.year)
    counts = {"pool": len(pool)}
    print(f"pool {len(pool)}", flush=True)

    keep, dropped = [], []
    for r in pool:
        f = r["feat"]
        if f.get("w") and min(f["w"], f["h"]) < a.min_side:
            dropped.append((r, f"small {f['w']}x{f['h']}"))
        elif is_screenshot(r):
            dropped.append((r, "screenshot"))
        else:
            keep.append(r)
    counts["after size+screenshot"] = len(keep)
    print(f"after size+screenshot {len(keep)}", flush=True)

    def work_one(r):
        try:
            r.update(analyse(lib, work, r))
        except Exception as e:  # unreadable: report, drop
            r["error"] = repr(e)
        return r

    done = 0
    with ThreadPoolExecutor(a.workers) as ex:
        for _ in ex.map(work_one, keep):
            done += 1
            if done % 100 == 0:
                print(f"analysed {done}/{len(keep)}", flush=True)
    for r in [r for r in keep if "error" in r]:
        dropped.append((r, "unreadable " + r["error"]))
    keep = [r for r in keep if "error" not in r]
    # oriented size can differ from the raw one; re-check the print size
    for r in [r for r in keep if min(r["w"], r["h"]) < a.min_side]:
        dropped.append((r, f"small {r['w']}x{r['h']}"))
    keep = [r for r in keep if min(r["w"], r["h"]) >= a.min_side]

    # bursts: time-adjacent (gap <= burst_s) and near-identical small thumbs
    groups, cur = [], []
    for r in keep:
        t = stamp(r["date"])
        if cur:
            last = cur[-1]
            lt = stamp(last["date"])
            close = t and lt and abs((t - lt).total_seconds()) <= a.burst_s
            same_shape = (r["w"] > r["h"]) == (last["w"] > last["h"])
            diff = float(np.abs(r["thumb"] - last["thumb"]).mean()) if same_shape else 999
            if close and diff <= a.burst_diff:
                cur.append(r)
                continue
            groups.append(cur)
        cur = [r]
    if cur:
        groups.append(cur)
    final = []
    for gi, g in enumerate(groups):
        best = max(g, key=lambda r: r["sharp"])
        best["burst"] = len(g)
        final.append(best)
        for r in g:
            if r is not best:
                dropped.append((r, f"burst of {len(g)}, kept {best['hash'][:16]}"))
    counts["after bursts"] = len(final)
    print(f"after bursts {len(final)} (from {len(groups)} groups)", flush=True)

    with open(work / "pool.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["id", "hash", "path", "date", "w", "h", "sharp", "burst"])
        for i, r in enumerate(final, 1):
            r["id"] = f"{i:04d}"
            w.writerow([r["id"], r["hash"], r["path"], r["date"], r["w"], r["h"],
                        round(r["sharp"], 1), r["burst"]])
    with open(work / "dropped.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["path", "reason"])
        for r, why in dropped:
            w.writerow([r["path"], why])
    (work / "counts.json").write_text(json.dumps(counts, indent=1))
    print("counts", json.dumps(counts), flush=True)
    print("FILTER DONE", flush=True)


# ---------------------------------------------------------------- sheets

def read_pool(work):
    with open(work / "pool.csv", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def sheet(work, rows, cols, cell, out, label_of):
    cap = max(18, cell // 12)
    f = font(cap)
    pad = 6
    W = cols * (cell + pad) + pad
    n_rows = (len(rows) + cols - 1) // cols
    H = n_rows * (cell + cap + 8 + pad) + pad
    img = Image.new("RGB", (W, H), (40, 40, 40))
    d = ImageDraw.Draw(img)
    for i, r in enumerate(rows):
        x = pad + (i % cols) * (cell + pad)
        y = pad + (i // cols) * (cell + cap + 8 + pad)
        with Image.open(work / "prev" / (r["hash"][:16] + ".jpg")) as p:
            p = p.convert("RGB")
            p.thumbnail((cell, cell), Image.LANCZOS)
            img.paste(p, (x + (cell - p.width) // 2, y + (cell - p.height) // 2))
        d.text((x + 2, y + cell + 2), label_of(r), fill=(255, 230, 0), font=f)
    img.save(out, quality=85)


def cmd_grid(a):
    work = Path(a.work)
    pool = read_pool(work)
    (work / "grid").mkdir(exist_ok=True)
    per = a.cols * a.cols
    for s in range(0, len(pool), per):
        chunk = pool[s:s + per]
        n = s // per + 1
        sheet(work, chunk, a.cols, a.cell, work / "grid" / f"g{n:03d}.jpg",
              lambda r: f"{r['id']} {r['date'][5:10]}")
    print(f"{(len(pool) + per - 1) // per} sheets")


def cmd_refine(a):
    work = Path(a.work)
    pool = {r["id"]: r for r in read_pool(work)}
    ids = [l.strip() for l in Path(a.ids).read_text().split() if l.strip()]
    (work / "refine").mkdir(exist_ok=True)
    for s in range(0, len(ids), 9):
        chunk = [pool[i] for i in ids[s:s + 9]]
        sheet(work, chunk, 3, a.cell, work / "refine" / f"r{s // 9 + 1:03d}.jpg",
              lambda r: f"{r['id']} {r['date'][:10]}")
    print(f"{(len(ids) + 8) // 9} sheets")


def cmd_add(a):
    """Append library photos the filter can't date (photos/undated) to pool.csv."""
    import hashlib
    lib, work = Path(a.library), Path(a.work)
    pool = read_pool(work)
    known = {r["path"] for r in pool}
    hashes = {r["hash"] for r in pool}
    nxt = max((int(r["id"]) for r in pool), default=0) + 1
    (work / "prev").mkdir(exist_ok=True)
    added = []
    for spec in a.photo:
        path, _, date = spec.rpartition("=")
        path = path.replace("\\", "/")
        if path in known:
            print(f"already in pool: {path}")
            continue
        datetime.fromisoformat(date)  # must be a real date: the picker labels rows by it
        h = hashlib.sha256((lib / path).read_bytes()).hexdigest()
        if h in hashes:
            print(f"same bytes already in pool: {path}")
            continue
        rec = {"path": path, "date": date, "hash": h}
        rec.update(analyse(lib, work, rec))
        rec["id"] = f"{nxt:04d}"
        nxt += 1
        added.append(rec)
        known.add(path)
        hashes.add(h)
    with open(work / "pool.csv", "a", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        for r in added:
            w.writerow([r["id"], r["hash"], r["path"], r["date"], r["w"], r["h"],
                        round(r["sharp"], 1), 1])
            print(f"{r['id']} {r['date']} {r['w']}x{r['h']} {r['path']}")


# ---------------------------------------------------------------- picker

BUCKETS = {"family": "Whole family", "kids": "Both kids", "julia": "Julia",
           "ellie": "Ellie", "dads": "With a dad"}


def cmd_picker(a):
    lib, work, out = Path(a.library), Path(a.work), Path(a.out)
    pool = {r["id"]: r for r in read_pool(work)}
    with open(a.shortlist, encoding="utf-8") as fh:
        short = list(csv.DictReader(fh))
    ids = [s["id"] for s in short]
    if bad := [i for i in ids if i not in pool]:
        sys.exit(f"shortlist ids not in pool.csv: {' '.join(bad)}")
    if dup := sorted({i for i in ids if ids.count(i) > 1}):
        sys.exit(f"shortlist ids repeated: {' '.join(dup)}")
    if bad := [f"{s['id']}:{s.get('bucket') or '?'}" for s in short
               if s.get("bucket") not in BUCKETS]:
        sys.exit(f"unknown buckets: {' '.join(bad)} (use {', '.join(BUCKETS)})")
    (out / "img").mkdir(parents=True, exist_ok=True)
    rows = []
    for s in short:
        r = pool[s["id"]]
        src = lib / r["path"]
        ext = src.suffix.lower()
        dst = out / "img" / f"{s['id']}_{Path(r['path']).stem}.jpg"
        if ext in (".jpg", ".jpeg"):
            if not dst.exists():
                shutil.copyfile(src, dst)  # full resolution, bytes as they are
        else:  # HEIC, PNG, WebP: full-res JPEG keeping the colour profile and EXIF
            with Image.open(src) as im:
                icc = im.info.get("icc_profile")
                im = ImageOps.exif_transpose(im)
                exif = im.getexif()
                im.convert("RGB").save(dst, quality=95, icc_profile=icc,
                                       exif=exif.tobytes() if exif else b"")
        d = datetime.fromisoformat(r["date"])
        when = d.strftime("%b %-d, %Y") if os.name != "nt" else d.strftime("%b %#d, %Y")
        label = f"{BUCKETS[s['bucket']]} · {s['orient']} · {when}"
        rows.append({"id": f"p{s['id']}", "label": label, "kind": "many",
                     "note": s.get("note", ""),
                     "options": [{"key": s["id"], "image": f"img/{dst.name}",
                                  "label": s.get("note", "") or Path(r["path"]).name}],
                     "_path": r["path"], "_w": r["w"], "_h": r["h"]})
    manifest = {"name": a.name, "title": a.title,
                "intro": "One photo per row; nothing is kept to start. Keep the ones you "
                         "like (the card takes 2 landscape + 2 portrait). The magnifier "
                         "opens the photo at full resolution.",
                "rows": [{k: v for k, v in r.items() if not k.startswith("_")}
                         for r in rows]}
    (out / "manifest.json").write_text(json.dumps(manifest, indent=1, ensure_ascii=False),
                                       encoding="utf-8")
    # stand-alone page: same rows, unchecked boxes, full-res links
    items = []
    for r in rows:
        o = r["options"][0]
        items.append(
            f'<div class="row"><label><input type="checkbox" value="{html.escape(o["key"])}"> '
            f'<b>{html.escape(r["label"])}</b></label><div class="note">'
            f'{html.escape(r["note"])} · {html.escape(r["_path"])} ({r["_w"]}×{r["_h"]})</div>'
            f'<a href="{html.escape(o["image"])}" target="_blank">'
            f'<img loading="lazy" src="{html.escape(o["image"])}"></a></div>')
    page = PAGE.replace("@TITLE@", html.escape(a.title)).replace("@ROWS@", "\n".join(items))
    (out / "index.html").write_text(page, encoding="utf-8")
    print(f"{len(rows)} rows -> {out}")


PAGE = """<!doctype html><meta charset="utf-8"><title>@TITLE@</title>
<style>
body{font-family:sans-serif;margin:16px;background:#1d1d1d;color:#eee}
.row{display:inline-block;vertical-align:top;margin:8px;padding:8px;background:#2a2a2a;
border:3px solid transparent;border-radius:6px;max-width:440px}
.row:has(input:checked){border-color:#f5c400}
.row img{height:300px;max-width:420px;object-fit:contain;display:block;margin-top:6px}
.note{font-size:12px;color:#bbb;margin-top:4px}
#bar{position:sticky;top:0;background:#111;padding:8px;z-index:1}
textarea{width:100%;height:3em}
</style>
<h2>@TITLE@</h2>
<div id="bar">Kept: <span id="n">0</span> &nbsp; Click a photo to open it at full resolution.
<textarea id="out" readonly placeholder="kept ids appear here"></textarea></div>
@ROWS@
<script>
const boxes=[...document.querySelectorAll('input[type=checkbox]')];
boxes.forEach(b=>b.checked=false);
function upd(){const k=boxes.filter(b=>b.checked).map(b=>b.value);
document.getElementById('n').textContent=k.length;
document.getElementById('out').value=k.join(' ');}
boxes.forEach(b=>b.addEventListener('change',upd));upd();
</script>
"""


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("filter")
    s.add_argument("--library", required=True)
    s.add_argument("--work", required=True)
    s.add_argument("--year", type=int, default=2026)
    s.add_argument("--min-side", type=int, default=1200)
    s.add_argument("--burst-s", type=float, default=4.0)
    s.add_argument("--burst-diff", type=float, default=12.0)
    s.add_argument("--workers", type=int, default=3)
    s.set_defaults(fn=cmd_filter)
    s = sub.add_parser("grid")
    s.add_argument("--work", required=True)
    s.add_argument("--cols", type=int, default=5)
    s.add_argument("--cell", type=int, default=256)
    s.set_defaults(fn=cmd_grid)
    s = sub.add_parser("refine")
    s.add_argument("--work", required=True)
    s.add_argument("--ids", required=True, help="file of pool ids, whitespace separated")
    s.add_argument("--cell", type=int, default=600)
    s.set_defaults(fn=cmd_refine)
    s = sub.add_parser("add")
    s.add_argument("--library", required=True)
    s.add_argument("--work", required=True)
    s.add_argument("photo", nargs="+",
                   help="<library-relative path>=<ISO date taken>, e.g. "
                        "photos/undated/x.jpg=2026-12-01T10:27:58")
    s.set_defaults(fn=cmd_add)
    s = sub.add_parser("picker")
    s.add_argument("--library", required=True)
    s.add_argument("--work", required=True)
    s.add_argument("--shortlist", required=True, help="csv: id,bucket,orient,note")
    s.add_argument("--out", required=True)
    s.add_argument("--name", default="xmas_card_2026")
    s.add_argument("--title", default="Christmas card 2026: candidate photos")
    s.set_defaults(fn=cmd_picker)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
