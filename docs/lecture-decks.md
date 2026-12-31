# Lecture decks

A TA turns a lecture's slides into accessible circuits for their students, and shares one page.

1. **Add the slides.** Upload a PDF, or give a link: Google Slides, Google Drive and Dropbox share
   links are turned into their PDF download, and any direct PDF link works. The slides are rendered
   before the request answers.
2. **Find the circuits.** One job per slide asks the model where the diagrams are and adds a draft
   box around each logic circuit (`POST /lecture-decks/<id>/slides/<n>/detect`). The frontend starts
   a few at a time. Every figure the model sees is kept in the slide's
   `regions` with a `diagram_type` (the list in `src/figures/figure_kinds.py`: circuit, flowchart, tree, bt, ll,
   chart, table, equation, other_diagram, illustration, photograph, decorative) and a `context` (the slide's own title,
   caption or nearby text that explains the figure, kept to describe it later);
   every figure that is not decorative gets a draft box, with the kind the model named (`kind`), a few
   words about it (`what`) and the slide's words (`context`). A decorative figure gets a box too, already
   set aside (`skipped`), so it can be listed and brought back. `PUT .../boxes` takes `kind` and `skipped`
   per box, so the TA can change a box's kind and set boxes aside. Finding again replaces only untouched
   found boxes: boxes the TA drew, moved, retyped or skipped, and boxes already read or reviewed, stay.
   Circuits are read (step 4); pictures, tables, equations and other diagrams are described (below); flowcharts,
   trees, binary trees and linked lists are read into shapes and links, and charts into a table (below).
3. **Fix the boxes.** The TA moves, adds and removes boxes and marks each slide checked
   (`PUT .../slides/<n>/boxes`).
4. **Read each box.** One job per box crops it and reads the circuit
   (`POST .../diagrams/<d>/process`), at most twice per box. When reading fails, the TA can enter
   the circuit by hand (`PATCH .../diagrams/<d>` with `json_data`).
5. **Review and confirm.** The TA corrects the title, short alt, long description and netlist
   (`PATCH .../diagrams/<d>`), then confirms (`POST .../diagrams/<d>/confirm`). Each confirmed
   diagram becomes its own circuit STEM image (see [circuits.md](circuits.md)), with its own `/p/`
   page, editor and long description.
6. **Share.** `PUT /lecture-decks/<id>/sharing` gives the deck a page at `/d/<slug>` listing each
   confirmed diagram with its title, short alt and a link to its `/p/` page.

Only the owner can use the `/lecture-decks` routes. Guests can't make decks.

## Describing figures (illustrations, photographs, tables, equations, other diagrams)

These are not read into structure; they get a title, short alt text and an optional long description.

- `POST .../diagrams/<d>/crop` makes the box's picture now if there is none (no model), so it can be
  shown beside its words and kept with its STEM image.
- `POST .../diagrams/<d>/describe` (a job) asks the model for `{short_alt, summary}` for the box's crop. It
  is given `what` (the finder's few words) and `context` (the slide's own words, quoted as content, not
  instructions). **Nothing is saved**: the TA reads and edits the words, and `PATCH .../diagrams/<d>` saves
  them. If the box moved or changed kind meanwhile the answer is dropped. It counts against the deck's hourly
  allowance (`DECK_AI_CALLS_PER_HOUR`) with finding and reading.
- `POST .../diagrams/<d>/confirm` makes a **described** STEM image (title, short alt, optional long
  description, its own copy of the crop) that follows the deck's sharing, as circuits do. 409 and nothing saved
  when the short alt is missing. Decorative boxes are set aside, never described or confirmed.

## Flowcharts, trees, binary trees and linked lists (migration 0010)

A box of kind `flowchart`, `tree`, `bt` or `ll` is read with the same pipeline as the Upload page (shape
detector, OCR, link finder; `src/diagrams/pipeline2.py`) through `POST .../diagrams/<d>/process`, with the same
two reads per box and the same hourly allowance as circuits. The pipeline is heavy, so at most
`DECK_STRUCTURE_READS_AT_ONCE` (default 2) run in one container at once; a read that waits more than four
minutes fails with "the server is busy" and is **not** counted against the box's two reads. A box where no
shapes are found fails with "No images or diagrams found. Add if missing." and saves nothing.

The words (title, alt text, long description) start from the draft the model wrote while it looked at the whole
slide (below); words the TA already saved are never overwritten by a read. `PATCH` refuses `json_data` for these
kinds: the shapes and links are corrected in the flowchart editor after confirming. `POST .../describe` also works
for these boxes. `.../confirm` saves a STEM image of the box's own type (`flowchart`, `tree`, `bt`, `ll`); it needs
the shapes and links (409 `missing: ["diagram"]`) and alt text; the long description is optional.

**Slide text and drafts.** When the PDF is rendered (in the child process; the PDF is still never stored) the
page's own text layer is kept in `lecture_slides.text`, and the exact edges of embedded pictures in
`lecture_slides.image_boxes_json`. Finding figures sends the model the slide image *and* its text (quoted, not
instructions), and asks it to write `short_alt` and `long_description` for each figure that is not a circuit or
decorative, using the ASSETS 2026 rules in `prompts/detect.md` (a copy of `src/figures/prompts/describe.md`: change
them together). The drafts are saved in `lecture_diagrams.draft_alt` / `draft_summary` and served as
`draft_short_alt` / `draft_summary`; they are a starting point, not saved words (`has_result` stays false).
`DECK_DRAFT_WORDS=0` turns drafting off. `describe` also gets the slide text as context.

**Snapping.** A found box that overlaps exactly one embedded picture (IoU over 0.4) is widened to include that
picture's edges, never shrunk and never merged across several pictures (`snap_to_images`). Rotated or cropped
pages, tiny pictures and full-slide backgrounds are ignored when the edges are recorded. Decks made before
migration 0010 have no text or edges and behave as before. Idea from PR #5 (Xunmei-liu).

## Charts

A box of kind `chart` is read into a table and settings (`json_data {dataset, config}`) by the AI model through
OpenRouter (`extract_chart(..., mode="llm")`). The deck already tells the TA that boxes go to the AI model, so
no per-box agreement is asked for, and the built-in reader (UniChart) used on the Visualizations page is not
used here. Two reads per box and the deck's hourly allowance, as for the others. The result also carries the
reader's `warnings` and `values_are_estimated` (true unless the chart printed its values), which the card shows
beside the table. A box where no table is found fails with "No data could be read from this chart…" and saves
nothing. Words start from the drafted ones and are kept across a re-read, as for flowcharts. `PATCH` refuses
`json_data` for charts (correct the data in Visualizations after confirming). `.../confirm` saves a `chart`
STEM image through `clean_chart_json`; it needs the table (409 `missing: ["data"]`) and alt text; the long
description is optional. No migration.

## Tables (migrations 0008, 0009 and 0010)

| Table | Holds |
|---|---|
| `lecture_decks` | Owner, title, source (`upload` or `link`, the link, a display name), the slide-hash of the last import, where the TA is (`stage`), sharing (`is_published`, `visibility`, `public_slug`), `image_public`, the last source check and any re-pulled version waiting to be applied |
| `lecture_slides` | One row per slide: page number, its PNG in `stem_images`, size, a content hash and a difference hash, and the finding status |
| `lecture_diagrams` | One row per box: page, `kind` (a figure kind), `skipped`, `what`, `context`, the box in 0 to 1000 slide coordinates, `origin` (found or drawn), status, `reviewed`, `attempts`, the crop in `stem_images`, what was read (`result_json`), and `flowchart_id` once confirmed |

On Supabase the tables get row-level security with no policies, like `stem_images`: only the API
reads them.

## Limits and safety

- **PDFs render in a child process** (`decks/pdf_render.py`) that sets its own address-space,
  CPU and file-size limits before it loads the PDF library, and is killed after a timeout. Pages
  are rendered at `DECK_SLIDE_WIDTH` (1600 px) wide and at most `DECK_SLIDE_MAX_HEIGHT` (2400 px)
  tall. A PDF that hits a limit gets a readable 400. The PDF itself is never stored.
- **Small jobs.** Each model call is one job for one slide or one box, so on Cloud Run's inline
  mode every job fits in one request, and on an always-on worker the same endpoints just queue.
  A failed job marks its slide or box `error` with a message. A slide or box left `finding` or
  `processing` longer than `JOB_TIMEOUT_SECONDS` can be started again.
- **Bounded cost.** Each box is read at most twice; moving the box starts again. Decks have their
  own hourly allowance of model calls per person (`DECK_AI_CALLS_PER_HOUR`, 120), adding or
  re-pulling decks has another (`DECK_CREATES_PER_HOUR`, 20), and so does checking a linked deck
  for changes (`DECK_CHECKS_PER_HOUR`, 30). Allowances are counted from recent rows in the jobs
  table (`jobs/quota.py`), so they hold across Cloud Run instances. Rendering and checking run
  inside the request, so each adds a finished row (`render_lecture_slides`,
  `check_lecture_slides`) just to be counted.
- **Nothing dropped silently.** Confirming answers 409 and saves nothing when the circuit, the
  short alt or the long description is missing, and lists which (`missing`).
- **Separate images.** A confirmed diagram's STEM image gets its own copy of the crop, so editing
  or deleting that image never touches the deck's crop.
- **Crops stay private by default.** Confirmed diagrams follow the deck's sharing (reachable by
  link while the deck is shared, private otherwise). Students see the crops only when the owner
  turns on `image_public`.
- **Links.** Every hop of a link is checked: http(s) on the standard ports only, no user names or
  passwords, and every address the host resolves to must be public. The connection goes to the
  address that was checked (the host name is sent for TLS and as `Host`), so a DNS answer that
  changes between the check and the connection can't reach an internal service. At most 5
  redirects, `DECK_MAX_BYTES`, and `DECK_LINK_TIMEOUT_S` (20) per read. Deck links are fetched
  directly, not through `HTTP(S)_PROXY`.
- **Delete.** `DELETE /lecture-decks/<id>` removes the deck's slide and crop images. Confirmed
  diagrams stay in the owner's STEM images and are made private, because the page that shared them
  is gone.

## When the slides change

- `GET /lecture-decks/<id>/check` (link decks) renders the linked slides again and reports which
  slides with boxes changed. Cached for `DECK_CHECK_MINUTES` (10); `?force=1` checks now.
- `POST /lecture-decks/<id>/resync` pulls the new version (an uploaded PDF, or the link) and
  suggests where each slide with boxes went: exact look-alikes first, then near look-alikes (an
  edited slide), then the same page number. Nothing changes yet.
- `POST /lecture-decks/<id>/resync/apply` with the (possibly corrected) mapping switches to the new
  slides. Boxes on unchanged slides keep everything, including confirmation. Boxes on a changed
  slide move with it and are read again. Boxes whose slide is gone are removed (their confirmed
  STEM images are kept). `find_on` lists new slides to look for circuits on.
  `DELETE /lecture-decks/<id>/resync` discards a pulled version.

## Relation to backend PR #5 (slide decks)

Backend PR #5 proposes slide decks for flowcharts: tables `slide_decks` and `deck_diagrams`, routes
under `/decks`, also as migration `0008`. Its frontend pages are already in `main`. Lecture decks
use their own names (`lecture_*`, `/lecture-decks`, `/d/<slug>`) so the two don't collide.

If the maintainers approve #5, the two can become one feature:

- `lecture_diagrams.kind` exists for this: flowchart boxes can be read with the existing image
  pipeline and confirmed into `flowchart` rows the same way circuits are.
- Whichever migration merges second is renumbered (`0009`, `down_revision = "0008"`).
- The frontend's slide-deck link on /create currently points to the lecture deck workspace; that is
  one line to switch back.
