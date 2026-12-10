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
