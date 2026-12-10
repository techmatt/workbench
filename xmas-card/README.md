# xmas-card

Builds a shortlist of Christmas-card candidate photos from a
[photo-collector](../photo-collector/README.md) library and shows it in a picker, so Matt picks
the final four (the card takes 2 landscape + 2 portrait). The library is only read: every
output goes under `--work` or `--out`.

The judging is done by eye: the script makes contact sheets, a person (or a Claude session)
looks at every sheet and writes scores, and a shortlist CSV drives the picker. There are no
model calls and no face recognition.

## Run

```
uv run xmas-card/candidates.py filter --library "E:\Kids Photos" --work <work>
uv run xmas-card/candidates.py grid   --work <work>
uv run xmas-card/candidates.py refine --work <work> --ids <work>\refine_ids.txt
uv run xmas-card/candidates.py add    --library "E:\Kids Photos" --work <work> \
    "photos/undated/<name>.jpg=2026-12-01T10:27:58"
uv run xmas-card/candidates.py picker --library "E:\Kids Photos" --work <work> \
    --shortlist <shortlist.csv> --out picks/xmas_card_2026
```

1. **filter** takes stills (manifest `kind == "photo"`) under `photos/<year>*`, so
   `photos/undated` is left out. It drops photos whose short side is under `--min-side`,
   screenshots (the name says so, or a PNG, by format or by extension, with no camera make),
   and burst frames (keeping the sharpest). WebPs with no make are kept on purpose: they are
   photos shared through messaging apps, and in 2026 they include the only Halloween
   pictures of all four together. It writes `pool.csv` (ids `0001`…), `dropped.csv`, `counts.json`
   and a 640 px preview of each kept photo in `prev/`.
2. **grid** writes 5×5 sheets at 256 px to `grid/gNNN.jpg`, each cell captioned `id MM-DD`.
3. **refine** writes 3×3 sheets at 600 px to `refine/rNNN.jpg` for the listed ids.
4. **add** appends photos the filter can't date (`photos/undated`, no EXIF date) to
   `pool.csv` under the next free ids, each given as `<library path>=<date taken>`. The date
   comes from elsewhere, e.g. `taken` in the gphotos stage manifest. It skips the filter's size
   check, so check the size by eye.
5. **picker** reads a CSV with the columns `id,bucket,orient,note`. The buckets are `family`,
   `kids`, `julia`, `ellie` and `dads`. It writes `img/` (JPEGs copied byte for byte at full
   resolution; HEIC and others converted to JPEG q95, keeping the colour profile and EXIF),
   a conductor picker `manifest.json`
   (one `kind: "many"` row per photo, nothing preselected) and a stand-alone `index.html`
   with unchecked boxes. Click a photo to open it at full resolution; the ids you keep
   collect in a text box. JPEGs already in `img/` are not copied again. Unknown or repeated
   ids, or an unknown bucket, stop it with a message.

## Touch-up

`touchup.py` makes touched-up versions of the photos Matt kept, a picker manifest (one row per
photo, the original first, choose one, nothing preselected) and a stand-alone compare page:

```
uv run xmas-card/touchup.py --src picks/xmas_card_2026/img \
    --recipes xmas-card/touchup_2026.json --out picks/xmas_card_touchup
```

- `--src` is the first picker's `img/` folder (full-resolution copies; only read). Each id in
  the recipes must match exactly one `<id>_*.jpg` there.
- `--recipes` (JSON) gives the picker name, title and intro, and per photo id its row label,
  note and variants; a variant is a `key`, an optional `label` and a list of
  `[operation, {params}]` applied in order. Operations: `levels`, `wb` (grey-world on the
  midtones, `strength` 0–1, `warm` in Lab b units), `tone` (`ev`, `shadows`, `highlights`),
  `clahe` (local contrast), `sat` (vibrance), `denoise` (OpenCV non-local means),
  `sharpen` (unsharp mask on L), `crop` (`box` x0,y0,x1,y1 in source pixels), `upscale`
  (Lanczos, `factor`). Option labels are written from the operations.
- Classical processing only: nothing learned or generative, so faces are never altered.
- Writes `img/<id>_original.jpg` (byte copy) and `img/<id>_<key>.jpg` (JPEG q95, 4:4:4,
  source colour profile and EXIF kept), `manifest.json` (for conductor's picker, which is
  where choices are saved), the compare page `index.html`, and `sizes.csv`: file pixels, the source pixels behind each version (a crop's
  size, before any upscale), print sizes, and `largest_print`, the source pixels at 200 ppi,
  or at 150 ppi for an upscaled and sharpened version (the upscale hides the pixel
  structure but adds no detail).
- The compare page (`index.html`, open it from disk) shows per photo one large image and a
  button per version, labelled with what was done; a click, or the number key on the photo in
  focus (under the mouse, else the most on screen; ← / → step), swaps the image in the same
  spot at the same size. All versions are loaded stacked, so a swap is instant. A cropped
  version sits where its crop box lies in the original's frame, at the original's scale
  (1374: faces stay put, only the frame changes); a per-photo checkbox instead fits each crop
  to the frame, centred. Its *choose* buttons (none chosen at
  start, C chooses the shown one) only fill a copyable `photo:version` line; conductor's
  picker cannot lay a row out this way and a local page cannot post to it, so choices are
  saved there.
- A run with every version already made re-renders nothing: it only rewrites
  `manifest.json`, `sizes.csv` and `index.html` (under a minute).
- Missing versions are always made; existing ones are kept unless `--force` (limited to
  `--only <ids>` when given). The original is copied once and never replaced.
- 8 to 15 minutes for the 2026 set (9 photos, 20 versions) on a busy box; non-local means
  on the full-size photos is the slow part (the 24 MP one most).

## Settings

| flag | default | |
|---|---|---|
| `--year` | 2026 | which `photos/<year>*` folders form the pool |
| `--min-side` | 1200 | smallest short side, in pixels, that still prints |
| `--burst-s` | 4.0 | max gap in seconds between frames of one burst |
| `--burst-diff` | 12.0 | max mean difference (0–255) between 24×24 grey thumbs within a burst |
| `--workers` | 3 | decode threads for filter |
| `--cols`, `--cell` | 5, 256 (grid); 600 (refine) | sheet layout |
| `--name`, `--title` | `xmas_card_2026`, … | picker manifest name and title |

## On this machine

- The filter took about 3 minutes for 1,469 photos on `E:` with 3 workers. The other steps take
  seconds.
- The burst test is strict: it only drops frames that are almost pixel-identical (65 of
  1,435 in 2026). Runs of near-identical shots, such as dozens of balloon frames on one
  afternoon, get past it and were thinned by eye on the grid sheets. Raise `--burst-diff`
  to drop more.
- The picker lives in `picks/`, conductor's shared folder for workbench: git-ignored, linked
  into every worktree, so photos there are never committed. The 2026 one is
  `picks/xmas_card_2026/manifest.json` (open it through conductor's `pick:`, or open
  `index.html` beside it directly). Its old home, `E:\Kids Photos Picks\`, is obsolete (copies only) and
  can be deleted.
- Album photos with no EXIF date land in `photos/undated`; their `taken` time in the gphotos
  stage manifest is Google's, which can be the upload day rather than the day taken.
