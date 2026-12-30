"""One-time copy of the older `charts` and `long_descriptions` tables into STEM image rows.

A chart becomes a `chart` row and a long description a `described` row in the `flowchart` table, so
they have the same page (/p/<slug>), dashboard card, sharing and image handling as every other STEM
image. The old rows are never changed or removed: the old pages and links keep working until they are
retired.

Rules (docs/stem-image-types.md has the same list):
  * Sharing is never widened. A chart keeps exactly its own flags. A long description has no flags;
    anyone with its link could read it, so it becomes link-shared (published, not listed in Browse).
  * Public slugs are kept, so /p/<slug> works for every old link. A slug that a flowchart row already
    uses is not migrated and is reported, for the maintainer to settle by hand.
  * Owners are copied as they are, including the placeholder owner of open /ld saves.
  * A long description's image is copied into a new `stem_images` row, so deleting one row can never
    delete the other's picture.
  * Safe to run again. Each new row gets an id worked out from the old row, so a row that has been
    copied is recognised and skipped; a repeat run only picks up rows made since.
  * A row that is edited after it was copied is not updated. Run it for real when the pages stop
    writing to the old tables.

Never commits when `dry_run` is true. The caller's session is rolled back on any error.
"""
import json
import uuid

from backend.charts.chart_validation import ChartValidationError, clean_chart_json
from backend.db import db
from backend.figures.image_types import CHART_TYPE, DESCRIBED_TYPE
from backend.image_store import ImageError, get_store, parse_data_url
from backend.models import Chart, Flowchart, LongDescription

BATCH = 50


def chart_row_id(chart_id: str) -> str:
    """The flowchart_id a chart is copied to. Worked out from the old id, so a second run finds it."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"stem-accessibility:chart:{chart_id}"))


def long_description_row_id(slug: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"stem-accessibility:long-description:{slug}"))


def _empty(kind):
    return {"kind": kind, "seen": 0, "migrated": 0, "already": 0, "invalid": [], "slug_clash": [], "public": 0}


def _slug_taken(slug, new_id):
    if not slug:
        return False
    other = Flowchart.query.filter_by(public_slug=slug).first()
    return other is not None and other.flowchart_id != new_id


def _chart_json(c):
    spec = json.loads(c.spec_json) if c.spec_json else None
    return json.dumps(
        clean_chart_json({"dataset": json.loads(c.dataset_json), "config": json.loads(c.config_json), "spec": spec})
    )


def migrate_charts(dry_run=False):
    out = _empty("chart")
    pending = 0
    for c in Chart.query.order_by(Chart.id).all():
        out["seen"] += 1
        new_id = chart_row_id(c.chart_id)
        if Flowchart.query.filter_by(flowchart_id=new_id).first():
            out["already"] += 1
            continue
        try:
            json_data = _chart_json(c)
        except (ChartValidationError, ValueError, TypeError) as e:
            out["invalid"].append(f"{c.chart_id}: {e}")
            continue
        if _slug_taken(c.public_slug, new_id):
            out["slug_clash"].append(f"{c.chart_id}: {c.public_slug}")
            continue
        out["migrated"] += 1
        if c.visibility == "public" and c.is_published and not c.deleted_at:
            out["public"] += 1
        if dry_run:
            continue
        db.session.add(Flowchart(
            flowchart_id=new_id, owner_id=c.owner_id, json_data=json_data, summary=None, title=c.title,
            short_alt=None, flowchart_type=CHART_TYPE, version=1, is_published=bool(c.is_published),
            visibility=c.visibility or "private", public_slug=c.public_slug, published_at=c.published_at,
            deleted_at=c.deleted_at, created_at=c.created_at,
        ))
        pending += 1
        if pending >= BATCH:
            db.session.commit()
            pending = 0
    if not dry_run:
        db.session.commit()
    return out


def _description_image(r):
    """(bytes, mime) of a long description's picture, or None if it has none. Raises ImageError."""
    if r.image_id:
        got = get_store().get(r.image_id)
        if got:
            return got
    if r.image_data_url:
        return parse_data_url(r.image_data_url)
    return None


def migrate_long_descriptions(dry_run=False):
    out = _empty("long description")
    store = get_store()
    pending = 0
    for r in LongDescription.query.order_by(LongDescription.id).all():
        out["seen"] += 1
        new_id = long_description_row_id(r.slug)
        if Flowchart.query.filter_by(flowchart_id=new_id).first():
            out["already"] += 1
            continue
        if _slug_taken(r.slug, new_id):
            out["slug_clash"].append(r.slug)
            continue
        try:
            image = _description_image(r)
        except ImageError as e:
            out["invalid"].append(f"{r.slug}: its picture cannot be read ({e})")
            continue
        out["migrated"] += 1
        if dry_run:
            continue
        image_id = store.put(r.owner_id, image[0], image[1]) if image else None
        db.session.add(Flowchart(
            flowchart_id=new_id, owner_id=r.owner_id, json_data="{}", summary=r.long_markdown, title=r.title,
            short_alt=r.alt_text, flowchart_type=DESCRIBED_TYPE, version=1, is_published=True,
            visibility="private", public_slug=r.slug, published_at=r.created_at, created_at=r.created_at,
            image_id=image_id, image_mime=image[1] if image else None, image_public=bool(r.image_public),
        ))
        pending += 1
        if pending >= BATCH:
            db.session.commit()
            pending = 0
    if not dry_run:
        db.session.commit()
    return out


def migrate_legacy(dry_run=False):
    """Both tables. Returns a list of per-kind result dicts (see _empty)."""
    try:
        return [migrate_charts(dry_run), migrate_long_descriptions(dry_run)]
    except Exception:
        db.session.rollback()
        raise


def report_lines(results, dry_run):
    verb = "would copy" if dry_run else "copied"
    lines = []
    for r in results:
        lines.append(
            f"{r['kind']}s: {r['seen']} found, {verb} {r['migrated']}, {r['already']} already copied, "
            f"{len(r['invalid'])} could not be read, {len(r['slug_clash'])} link clashes"
        )
        if r["kind"] == "chart":
            lines.append(f"  of the charts {verb}, {r['public']} are public (they will be listed in Browse)")
        lines += [f"  could not read: {x}" for x in r["invalid"]]
        lines += [f"  link already used by another STEM image: {x}" for x in r["slug_clash"]]
    return lines
