---
name: comic-localizer
description: Translate white-balloon image comics into Simplified Chinese using an existing comic-localizer CLI job, reviewing archived OCR and rendering a corrected PDF. Use for image folders or image-based MOBI comics when the user wants translation, a panel-linked review, or live book progress.
---

Use the comic-localizer CLI for page discovery, OCR, storing translations, progress, and PDF rendering. The user can open the dashboard from the URL printed by `comic-localizer watch JOB` in a separate process. Start it before a long run when live progress is wanted.

- Use `pages SOURCE` to check input ordering, and `prepare SOURCE JOB` to create a new job. Add `--pages` when the user requests a subset. Retain the job directory so revisions reuse the same original images, masks, and region IDs.
- For text-only AI translation, export a batch with `text JOB --version ai --pages 1-5 -o PATCH.json`. Read the archived OCR and neighboring lines in page order. Use prior machine text when available. Keep names and register consistent and distinguish uncertain OCR from a translation decision. Open selected original panels when the user requests visual review.
- Write translations under the patch's `changes` object keyed by the original region ID. Preserve job ID, revision, version, and raw OCR. Apply the current batch with `apply JOB PATCH.json` before exporting another batch. The CLI updates progress from those operations. If a patch has a stale revision, export a fresh patch and carry the intended changes forward by region ID.
- For the machine version use a user-supplied `machine` patch or an explicitly requested translation provider. The Google web provider sends OCR text to a remote service.
- Use `review JOB` for the page-linked version comparison. Corrections saved as a `corrected` patch take priority while OCR, machine, and AI versions remain available. Use `render JOB` for the full effective version or `render JOB --pages PAGE -o PREVIEW.pdf` for a targeted proof. Report any layout failures by region ID.
