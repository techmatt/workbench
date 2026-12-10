# /// script
# requires-python = ">=3.11"
# dependencies = ["pillow", "numpy", "opencv-python-headless"]
# ///
"""Touch up picked Christmas-card photos and show originals beside the results in a picker.

Classical image processing only: levels, white balance, tone curve, local contrast (CLAHE),
saturation, non-local-means denoise, unsharp mask, crop and Lanczos resampling. Nothing
learned or generative, so nothing can change how anyone looks.

  uv run xmas-card/touchup.py --src picks/xmas_card_2026/img \
      --recipes xmas-card/touchup_2026.json --out picks/xmas_card_touchup

The recipes file names, per photo id, the variants to make and the operations of each.
Every option is written at full resolution (JPEG q95, the source's colour profile and EXIF
kept). The sources are only read.
"""
import argparse
import csv
import html
import json
import shutil
import sys
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

cv2.setNumThreads(3)


# ---------- operations: float32 RGB in 0..1 (the file's own encoding) ----------

def to_lab(a):
    return cv2.cvtColor(a, cv2.COLOR_RGB2Lab)  # L 0..100, a/b about -128..127


def from_lab(lab):
    return np.clip(cv2.cvtColor(lab, cv2.COLOR_Lab2RGB), 0, 1)


def luma(a):
    return a @ np.array([0.2126, 0.7152, 0.0722], np.float32)


def op_levels(a, lo=0.3, hi=99.7, strength=1.0):
    """Stretch luminance so its lo/hi percentiles land on black/white (same gain on R, G, B)."""
    y = luma(a)
    p0, p1 = (np.float32(v) for v in np.percentile(y[::4, ::4], [lo, hi]))
    b = np.clip((a - p0) / max(p1 - p0, 1e-3), 0, 1)
    return a + strength * (b - a)


def op_wb(a, strength=0.5, warm=0.0):
    """Grey-world on the midtones: move the mean a/b of mid-luminance pixels toward neutral
    by `strength`; `warm` then adds b (yellow) in Lab units (negative cools)."""
    lab = to_lab(a)
    L = lab[..., 0]
    m = (L > 25) & (L < 85)
    if m.sum() < 1000:
        m = np.ones_like(L, bool)
    da, db = lab[..., 1][m].mean(), lab[..., 2][m].mean()
    lab[..., 1] -= strength * da
    lab[..., 2] -= strength * db - warm
    return from_lab(lab)


def op_tone(a, ev=0.0, shadows=0.0, highlights=0.0):
    """Exposure in stops on linearised values (gain g with a highlight roll-off,
    x*g / (1 + (g-1)*x), so white stays white and nothing clips), then a shadow lift /
    highlight pull on L."""
    if ev:
        lin = np.where(a <= 0.04045, a / 12.92, ((a + 0.055) / 1.055) ** 2.4)
        g = 2.0 ** ev
        lin = np.clip(lin * g / (1 + (g - 1) * lin), 0, 1)
        a = np.where(lin <= 0.0031308, lin * 12.92, 1.055 * lin ** (1 / 2.4) - 0.055)
        a = a.astype(np.float32)
    if shadows or highlights:
        lab = to_lab(a)
        x = lab[..., 0] / 100
        x = x + shadows * x * (1 - x) ** 2 * 2.5 - highlights * x ** 2 * (1 - x) * 2.5
        lab[..., 0] = np.clip(x, 0, 1) * 100
        a = from_lab(lab)
    return a


def op_clahe(a, clip=1.5, tiles=8, strength=0.6):
    """Local contrast: CLAHE on L, blended in at `strength`."""
    lab = to_lab(a)
    L8 = np.clip(lab[..., 0] * 2.55, 0, 255).astype(np.uint8)
    c = cv2.createCLAHE(clipLimit=clip, tileGridSize=(tiles, tiles)).apply(L8)
    lab[..., 0] += strength * (c.astype(np.float32) / 2.55 - lab[..., 0])
    return from_lab(lab)


def op_sat(a, amount=0.1):
    """Vibrance: chroma gain that fades out as chroma rises (muted colours gain most)."""
    lab = to_lab(a)
    ch = np.hypot(lab[..., 1], lab[..., 2])
    g = 1 + amount * np.clip(1 - ch / 60, 0.2, 1)
    lab[..., 1] *= g
    lab[..., 2] *= g
    return from_lab(lab)


def op_denoise(a, h=4, hc=4):
    """Non-local means (OpenCV fastNlMeansDenoisingColored)."""
    u8 = np.ascontiguousarray((np.clip(a, 0, 1) * 255 + 0.5).astype(np.uint8)[..., ::-1])
    d = cv2.fastNlMeansDenoisingColored(u8, None, h, hc, 7, 21)  # expects BGR
    return d[..., ::-1].astype(np.float32) / 255


def op_sharpen(a, radius=1.2, amount=0.6, threshold=0.01):
    """Unsharp mask on L only (no colour fringes), skipping differences under `threshold`."""
    lab = to_lab(a)
    L = lab[..., 0] / 100
    blur = cv2.GaussianBlur(L, (0, 0), radius)
    d = L - blur
    d = np.where(np.abs(d) < threshold, 0, d)
    lab[..., 0] = np.clip(L + amount * d, 0, 1) * 100
    return from_lab(lab)


def op_crop(a, box):
    x0, y0, x1, y1 = box
    h, w = a.shape[:2]
    if not (0 <= x0 < x1 <= w and 0 <= y0 < y1 <= h):
        sys.exit(f"crop box {box} is outside the {w}x{h} image")
    return a[y0:y1, x0:x1].copy()


def detail_size(w, h, ops):
    """Source pixels behind the result: crops shrink it (in the scale they apply at),
    upscales do not add any."""
    scale = 1.0
    for op, p in ops:
        if op == "crop":
            x0, y0, x1, y1 = p["box"]
            w, h = (x1 - x0) / scale, (y1 - y0) / scale
        elif op == "upscale":
            scale *= p.get("factor", 3.0)
    return round(w), round(h)


def op_upscale(a, factor=3.0):
    """Lanczos resampling (Pillow's, per channel in float)."""
    h, w = a.shape[:2]
    size = (round(w * factor), round(h * factor))
    chans = [np.asarray(Image.fromarray(np.ascontiguousarray(a[..., i]), "F")
                        .resize(size, Image.LANCZOS), np.float32) for i in range(3)]
    return np.clip(np.dstack(chans), 0, 1)


OPS = {"levels": op_levels, "wb": op_wb, "tone": op_tone, "clahe": op_clahe, "sat": op_sat,
       "denoise": op_denoise, "sharpen": op_sharpen, "crop": op_crop, "upscale": op_upscale}


def describe(op, p):
    """Plain words for an option label."""
    if op == "levels":
        return "levels"
    if op == "wb":
        w = p.get("warm", 0)
        return ("white balance" + (" (more neutral)" if p.get("strength", 0.5) >= 0.5 else "")
                + (" (warmer)" if w > 0 else " (cooler)" if w < 0 else ""))
    if op == "tone":
        bits = []
        if p.get("ev"):
            bits.append(f"exposure {p['ev']:+g} EV")
        if p.get("shadows"):
            bits.append("shadows lifted")
        if p.get("highlights"):
            bits.append("highlights pulled")
        return ", ".join(bits)
    if op == "clahe":
        return "local contrast" + (" (strong)" if p.get("strength", 0.6) >= 0.8 else "")
    if op == "sat":
        return "vibrance"
    if op == "denoise":
        return "noise reduction"
    if op == "sharpen":
        return "sharpen" + (" (strong)" if p.get("amount", 0.6) >= 1.0 else "")
    if op == "crop":
        return None  # the crop is named in the variant's own label
    if op == "upscale":
        return f"Lanczos ×{p.get('factor', 3):g}"
    return op


# ---------- running ----------

def find_src(src, pid):
    hits = sorted(src.glob(f"{pid}_*.jpg"))
    if len(hits) != 1:
        sys.exit(f"{pid}: expected one {pid}_*.jpg in {src}, found {len(hits)}")
    return hits[0]


def print_size(w, h, ppi):
    return f"{w / ppi:.1f}×{h / ppi:.1f} in"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--src", required=True, help="folder of <id>_*.jpg originals (only read)")
    ap.add_argument("--recipes", required=True, help="JSON recipes file")
    ap.add_argument("--out", required=True, help="picker folder to write")
    ap.add_argument("--force", action="store_true",
                    help="remake versions that already exist (missing ones are always made)")
    ap.add_argument("--only", nargs="*", help="with --force: remake only these ids")
    a = ap.parse_args()
    src, out = Path(a.src), Path(a.out)
    rec = json.loads(Path(a.recipes).read_text(encoding="utf-8"))
    if bad := [i for i in a.only or [] if i not in rec["photos"]]:
        sys.exit(f"--only ids not in the recipes: {' '.join(bad)}")
    (out / "img").mkdir(parents=True, exist_ok=True)
    rows, sizes = [], []
    for pid, ph in rec["photos"].items():
        f = find_src(src, pid)
        with Image.open(f) as im:
            icc, exif = im.info.get("icc_profile"), im.info.get("exif", b"")
            if im.getexif().get(274, 1) != 1:
                sys.exit(f"{pid}: EXIF orientation not 1; rotate first")
            w0, h0 = im.size
            base = None
        orig = out / "img" / f"{pid}_original.jpg"
        if not orig.exists():
            shutil.copyfile(f, orig)  # bytes as they are
        opts = [{"key": "original", "image": f"img/{orig.name}",
                 "label": f"original, {w0}×{h0}"}]
        sizes.append([pid, "original", w0, h0, w0, h0, False])
        for v in ph["variants"]:
            dst = out / "img" / f"{pid}_{v['key']}.jpg"
            detail = detail_size(w0, h0, v["ops"])
            upscaled = any(op == "upscale" for op, _ in v["ops"])
            if not dst.exists() or (a.force and (not a.only or pid in a.only)):
                if base is None:
                    with Image.open(f) as im:
                        base = np.asarray(im.convert("RGB"), np.float32) / 255
                img = base
                for op, p in v["ops"]:
                    img = np.ascontiguousarray(OPS[op](img, **p), np.float32)
                u8 = (np.clip(img, 0, 1) * 255 + 0.5).astype(np.uint8)
                Image.fromarray(u8).save(dst, quality=95, subsampling=0, icc_profile=icc,
                                         exif=exif)
                print(f"{pid} {v['key']}: {u8.shape[1]}x{u8.shape[0]}", flush=True)
            with Image.open(dst) as im:
                w, h = im.size
            words = [d for d in (describe(op, p) for op, p in v["ops"]) if d]
            label = (v.get("label") or v["key"]) + ": " + ", ".join(words)
            opts.append({"key": v["key"], "image": f"img/{dst.name}",
                         "label": f"{label} ({w}×{h})"})
            sizes.append([pid, v["key"], w, h, *detail, upscaled])
        rows.append({"id": f"p{pid}", "label": ph["label"], "note": ph.get("note", ""),
                     "options": opts})
    manifest = {"name": rec["name"], "title": rec["title"], "intro": rec["intro"],
                "rows": [{k: v for k, v in r.items() if v != ""} for r in rows]}
    (out / "manifest.json").write_text(json.dumps(manifest, indent=1, ensure_ascii=False),
                                       encoding="utf-8")
    with open(out / "sizes.csv", "w", newline="", encoding="utf-8") as fh:
        wr = csv.writer(fh)
        # largest_print: the source pixels at 200 ppi, or at 150 ppi when the version is
        # Lanczos-upscaled and sharpened (that hides the pixel structure, adds no detail)
        wr.writerow(["id", "key", "file_w", "file_h", "source_w", "source_h",
                     "file_at_300ppi", "source_at_200ppi", "source_at_150ppi", "largest_print"])
        for pid, k, w, h, dw, dh, up in sizes:
            wr.writerow([pid, k, w, h, dw, dh, print_size(w, h, 300), print_size(dw, dh, 200),
                         print_size(dw, dh, 150), print_size(dw, dh, 150 if up else 200)])
    items = []
    for r in rows:
        cells = "".join(
            f'<label class="opt"><input type="radio" name="{html.escape(r["id"])}" '
            f'value="{html.escape(o["key"])}"> {html.escape(o["label"])}<br>'
            f'<a href="{html.escape(o["image"])}" target="_blank">'
            f'<img loading="lazy" src="{html.escape(o["image"])}"></a></label>'
            for o in r["options"])
        items.append(f'<div class="row"><b>{html.escape(r["label"])}</b> '
                     f'<span class="note">{html.escape(r["note"])}</span><div>{cells}</div></div>')
    page = PAGE.replace("@TITLE@", html.escape(rec["title"])).replace("@ROWS@", "\n".join(items))
    (out / "index.html").write_text(page, encoding="utf-8")
    print(f"{len(rows)} rows -> {out}")


PAGE = """<!doctype html><meta charset="utf-8"><title>@TITLE@</title>
<style>
body{font-family:sans-serif;margin:16px;background:#1d1d1d;color:#eee}
.row{margin:10px 0;padding:8px;background:#2a2a2a;border-radius:6px}
.opt{display:inline-block;vertical-align:top;margin:6px;padding:6px;font-size:12px;
border:3px solid transparent;border-radius:6px;max-width:380px}
.opt:has(input:checked){border-color:#f5c400}
.opt img{height:300px;max-width:370px;object-fit:contain;display:block;margin-top:4px}
.note{font-size:12px;color:#bbb}
#bar{position:sticky;top:0;background:#111;padding:8px;z-index:1}
textarea{width:100%;height:3em}
</style>
<h2>@TITLE@</h2>
<div id="bar">Chosen: <span id="n">0</span> &nbsp; Click a photo to open it at full resolution.
<textarea id="out" readonly placeholder="row:choice pairs appear here"></textarea></div>
@ROWS@
<script>
const boxes=[...document.querySelectorAll('input[type=radio]')];
boxes.forEach(b=>b.checked=false);
function upd(){const k=boxes.filter(b=>b.checked).map(b=>b.name+':'+b.value);
document.getElementById('n').textContent=k.length;
document.getElementById('out').value=k.join(' ');}
boxes.forEach(b=>b.addEventListener('change',upd));upd();
</script>
"""

if __name__ == "__main__":
    main()
