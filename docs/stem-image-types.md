# STEM image kinds

Every STEM image is one `flowchart` row, and `flowchart_type` says what kind it is. Most kinds
(`flowchart`, `tree`, `bt`, `ll`, `arr`, `2arr`) keep the nodes and edges the editors write. Three
kinds have a `json_data` shape of their own, checked on every save, and a saved image can never change
into or out of one of them:

| `flowchart_type` | `json_data` | Checked by |
|---|---|---|
| `circuit` | a netlist; every derived view is rebuilt on the server | `backend/circuits/storage.py` (see `docs/circuits.md`) |
| `chart` | `{"dataset": {columns, rows, name}, "config": {...}, "spec"?: {...}}` | `chart_validation.clean_chart_json` |
| `described` | always `{}`: only the title, short alt text and long description | nothing to check |

They all use the same fields as any STEM image: `title`, `short_alt`, `summary` (the long
description), the original picture and `image_public`, and `sharing` (`public`, `link`, `private`).
So the same `/p/<slug>` page, sharing rules and Browse listing apply.

The code is in `backend/figures/image_types.py` (the kinds) and `json_data_for_type` and `type_change_error`
in `backend/routes/api.py`. Guests can save only the ordinary kinds.

The older `charts` table and `/charts` routes still exist and are unchanged; so do long descriptions.

## Copying the older charts and long descriptions

`flask migrate-to-stem-images` (`backend/legacy_migration.py`) copies them into STEM image rows. Run
`--dry-run` first: it prints how many it would copy, how many could not be read, how many links clash
with an existing STEM image, and how many charts are public (those will appear in Browse).

- A chart becomes a `chart` row, a long description a `described` row (`alt_text` is the short
  description, `long_markdown` the long one). Titles, owners, dates and public links are kept, so
  `/p/<slug>` works for every old link.
- Sharing is never widened: a chart keeps its own flags; a long description is reachable by its link
  and becomes link-shared, not listed.
- A long description's picture is copied to its own `stem_images` row.
- The old rows are not changed or removed. Safe to run again: each copy gets an id worked out from the
  old row, so copied rows are skipped. A row edited after it was copied is not updated, so run it for
  real when the pages stop writing to the old tables.
- A link already used by another STEM image, or a chart that fails validation, is reported and not
  copied. Settle those by hand and run it again.
