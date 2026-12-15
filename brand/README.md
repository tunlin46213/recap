# Branding for recap.py

- `brand.json`
  - `channel`: channel name shown on the outro card (yellow). Leave empty to hide it.
  - `outro_text`: Like/Subscribe line on the outro card.
  - `corner_logo`: show the logo small in the top-right corner during the story.
- `logo.png` (optional, transparent PNG works best): shown in the corner, big on the outro card, and on the thumbnail.
- `logo_old.png`: the raster badge used until 2026-12-15, kept in case the new one is not wanted.

The corner watermark is drawn at 10% of the frame width - 128px at 720p - so whatever lives in
`logo.png` has to survive that. A wordmark does not. `new/` holds the vector source the current
logo is exported from, and `new/README.md` says which file goes where.
