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


def frame_box(w0, h0, ops):
    """Where a version sits in its source's frame, as fractions [left, top, width, height]:
    crops keep their place (followed through any upscale before them), so faces stay put
    when versions are swapped on the compare page; an uncropped version fills the frame."""
    x, y, w, h, scale = 0.0, 0.0, float(w0), float(h0), 1.0
    for op, p in ops:
        if op == "crop":
            x0, y0, x1, y1 = p["box"]
            x, y = x + x0 / scale, y + y0 / scale
            w, h = (x1 - x0) / scale, (y1 - y0) / scale
        elif op == "upscale":
            scale *= p.get("factor", 3.0)
    return [x / w0, y / h0, w / w0, h / h0]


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
    rows, sizes, compare = [], [], []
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
        # for the compare page: what each version did, and where it sits in the source frame
        views = [{"key": "original", "image": opts[0]["image"], "did": f"as taken ({w0}×{h0})",
                  "box": [0, 0, 1, 1]}]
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
            views.append({"key": v["key"], "image": f"img/{dst.name}",
                          "did": (v["label"] + ": " if v.get("label") else "")
                          + ", ".join(words) + f" ({w}×{h})",
                          "box": frame_box(w0, h0, v["ops"])})
        rows.append({"id": f"p{pid}", "label": ph["label"], "note": ph.get("note", ""),
                     "options": opts})
        compare.append({"id": f"p{pid}", "label": ph["label"], "note": ph.get("note", ""),
                        "aspect": w0 / h0, "views": views})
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
    data = json.dumps(compare, ensure_ascii=False).replace("</", "<\\/")
    page = (PAGE.replace("@TITLE@", html.escape(rec["title"]))
            .replace("@NAME@", html.escape(rec["name"])).replace("@DATA@", data))
    (out / "index.html").write_text(page, encoding="utf-8")
    print(f"{len(rows)} rows -> {out}")


# The compare page: per photo one large stage holding every version stacked in the same
# spot (all loaded, only the shown one visible, so a swap is instant) and a button per
# version. The page never alters how an image looks: no filter, opacity or overlay.
PAGE = r"""<!doctype html><meta charset="utf-8"><title>@TITLE@</title>
<style>
body{font-family:sans-serif;margin:0 16px 40vh;background:#1d1d1d;color:#eee}
#bar{position:sticky;top:0;background:#111;padding:8px 10px;z-index:2;font-size:13px;
display:flex;gap:12px;align-items:center;flex-wrap:wrap;border-bottom:1px solid #333}
#bar input{flex:1;min-width:280px;background:#222;color:#eee;border:1px solid #444;padding:4px}
.help{font-size:13px;color:#bbb;max-width:1100px}
.photo{margin:14px 0;padding:10px;background:#2a2a2a;border-radius:6px;
border:2px solid transparent;display:flex;gap:14px;align-items:flex-start}
.photo.focus{border-color:#5a8dee}
.view{flex:1;min-width:0}
.stage{position:relative;aspect-ratio:var(--a);width:min(100%,calc(84vh * var(--a)));
background:#111;margin:0 auto}
.stage img{position:absolute;visibility:hidden;display:block}
.stage img.on{visibility:visible}
.now{text-align:center;font-size:14px;margin-top:6px}
.now b{color:#f5c400}
.side{width:330px;flex:none}
.side h3{margin:0 0 2px;font-size:16px}
.note{font-size:12px;color:#bbb;margin-bottom:8px}
.ver{display:flex;gap:6px;margin:6px 0;align-items:stretch}
.show{flex:1;text-align:left;background:#333;color:#eee;border:2px solid #444;
border-radius:6px;padding:6px 8px;cursor:pointer;font-size:13px}
.show small{display:block;color:#bbb;font-size:11.5px;margin-top:2px}
.show.on{border-color:#f5c400;background:#3d3a2a}
.pick{display:flex;align-items:center;gap:4px;font-size:12px;padding:0 8px;
border:2px solid #444;border-radius:6px;cursor:pointer;white-space:nowrap}
.pick:has(input:checked){border-color:#3fbf5f;background:#253d2b;font-weight:bold}
.chosen{font-size:12px;color:#3fbf5f;min-height:1.2em}
</style>
<div id="bar"><span>Chosen <b id="n">0</b> of <span id="m">0</span></span>
<input id="out" readonly placeholder="your choices appear here as photo:version pairs">
<button id="copy">copy</button></div>
<h2>@TITLE@</h2>
<p class="help">Each photo shows one version at a time, always in the same place and at the
same size: click a version's button, or press its number key (1, 2, …) on the photo in focus
(blue outline: the one under the mouse, else the one most on screen); ← / → step through the
versions, C chooses the one shown. Choose one version per photo with its <i>choose</i> button;
nothing is chosen to start. 1374's crops sit where they were cut from the original, at the
original's scale, so the people stay put and only the frame changes. Choices here are only
copyable text: to save them, choose the same in conductor's picker <code>@NAME@</code>
(or paste the line above to the planner).</p>
<div id="photos"></div>
<script>
const DATA = @DATA@;
const pct = x => (100 * x).toFixed(4) + "%";
const blocks = [];
let cur = null, pointer = null;
function setFocus(b) {
  if (cur === b) return;
  if (cur) cur.el.classList.remove("focus");
  cur = b;
  if (cur) cur.el.classList.add("focus");
}
function show(b, i) {
  b.shown = i;
  b.imgs.forEach((im, j) => im.classList.toggle("on", j === i));
  b.btns.forEach((bt, j) => bt.classList.toggle("on", j === i));
  const v = b.p.views[i];
  b.now.innerHTML = "";
  const k = document.createElement("b");
  k.textContent = (i + 1) + " " + v.key;
  b.now.append(k, " " + v.did);
}
function place(b) {
  // box: [left, top, width, height] in the original's frame; fit: largest centred box of
  // the version's own aspect (crops only; full-frame versions are the same either way)
  const A = b.p.aspect;
  b.p.views.forEach((v, i) => {
    let [l, t, w, h] = v.box;
    if (b.fit) {
      const a = (w / h) * A;
      if (a <= A) { h = 1; w = a / A; l = (1 - w) / 2; t = 0; }
      else { w = 1; h = A / a; l = 0; t = (1 - h) / 2; }
    }
    Object.assign(b.imgs[i].style, {left: pct(l), top: pct(t), width: pct(w), height: pct(h)});
  });
}
function update() {
  const k = blocks.filter(b => b.chosen !== null).map(b => b.p.id + ":" + b.p.views[b.chosen].key);
  document.getElementById("n").textContent = k.length;
  document.getElementById("out").value = k.join(" ");
  blocks.forEach(b => b.ch.textContent =
    b.chosen === null ? "" : "chosen: " + b.p.views[b.chosen].key);
}
function choose(b, i) {
  b.chosen = i;
  b.radios[i].checked = true;
  update();
}
for (const p of DATA) {
  const el = document.createElement("div");
  el.className = "photo";
  const view = document.createElement("div");
  view.className = "view";
  const stage = document.createElement("div");
  stage.className = "stage";
  stage.style.setProperty("--a", p.aspect);
  const side = document.createElement("div");
  side.className = "side";
  const h = document.createElement("h3");
  h.textContent = p.id.slice(1) + " · " + p.label;
  const note = document.createElement("div");
  note.className = "note";
  note.textContent = p.note || "";
  const ch = document.createElement("div");
  ch.className = "chosen";
  side.append(h, note);
  const b = {p, el, imgs: [], btns: [], radios: [], chosen: null, shown: 0, ch};
  p.views.forEach((v, i) => {
    const im = document.createElement("img");
    im.src = v.image;
    im.alt = p.id + " " + v.key;
    im.loading = "lazy";
    stage.append(im);
    b.imgs.push(im);
    const row = document.createElement("div");
    row.className = "ver";
    const bt = document.createElement("button");
    bt.className = "show";
    bt.type = "button";
    bt.textContent = (i + 1) + "  " + v.key;
    const sm = document.createElement("small");
    sm.textContent = v.did;
    bt.append(sm);
    bt.addEventListener("click", () => { setFocus(b); show(b, i); });
    const lab = document.createElement("label");
    lab.className = "pick";
    const r = document.createElement("input");
    r.type = "radio";
    r.name = p.id;
    r.checked = false;
    r.addEventListener("change", () => { setFocus(b); show(b, i); choose(b, i); });
    lab.append(r, "choose");
    row.append(bt, lab);
    side.append(row);
    b.btns.push(bt);
    b.radios.push(r);
  });
  side.append(ch);
  b.fit = false;
  if (p.views.some(v => v.box.join() !== "0,0,1,1")) {
    const fl = document.createElement("label");
    fl.className = "note";
    const fb = document.createElement("input");
    fb.type = "checkbox";
    fb.checked = false;
    fb.addEventListener("change", () => { b.fit = fb.checked; place(b); });
    fl.append(fb, " fit each crop to the frame, centred (off: crops sit where they were cut," +
              " at the original's scale)");
    side.append(fl);
  }
  place(b);
  b.now = document.createElement("div");
  b.now.className = "now";
  view.append(stage, b.now);
  el.append(view, side);
  el.addEventListener("mouseenter", () => { pointer = b; setFocus(b); });
  el.addEventListener("mouseleave", () => { if (pointer === b) pointer = null; });
  document.getElementById("photos").append(el);
  blocks.push(b);
  show(b, 0);
}
document.getElementById("m").textContent = blocks.length;
function mostOnScreen() {
  let best = null, area = 0;
  for (const b of blocks) {
    const r = b.el.getBoundingClientRect();
    const seen = Math.min(r.bottom, innerHeight) - Math.max(r.top, 0);
    if (seen > area) { area = seen; best = b; }
  }
  return best;
}
addEventListener("scroll", () => { if (!pointer) setFocus(mostOnScreen()); }, {passive: true});
setFocus(mostOnScreen());
document.addEventListener("keydown", e => {
  if (e.ctrlKey || e.metaKey || e.altKey || !cur) return;
  const n = cur.p.views.length;
  if (/^[1-9]$/.test(e.key) && +e.key <= n) { show(cur, +e.key - 1); e.preventDefault(); }
  else if (e.key === "ArrowRight") { show(cur, (cur.shown + 1) % n); e.preventDefault(); }
  else if (e.key === "ArrowLeft") { show(cur, (cur.shown + n - 1) % n); e.preventDefault(); }
  else if (e.key === "c" || e.key === "C") { choose(cur, cur.shown); e.preventDefault(); }
});
document.getElementById("copy").addEventListener("click", () => {
  const o = document.getElementById("out");
  o.select();
  navigator.clipboard ? navigator.clipboard.writeText(o.value) : document.execCommand("copy");
});
update();
</script>
"""

if __name__ == "__main__":
    main()
