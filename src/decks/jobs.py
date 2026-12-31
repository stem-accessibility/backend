"""The work behind lecture decks: rendering slides, finding circuits on a slide, reading one box.

Rendering runs inside the request that uploads or re-pulls the slides (one sandboxed subprocess,
see src/decks/pdf_render.py). Finding and reading call the AI model, so each runs as its own
small job (one slide or one box): on Cloud Run's inline mode every job fits in one request, and an
always-on worker just picks them up. Nothing here commits half-done work: a failure leaves the
slide or diagram marked "error" with a message, never stuck in "finding" or "processing".
"""
import io
import json
import os

from PIL import Image

from src.decks.slides import DeckError, clean_box, crop_box, deck_hash, iou
from src.db import db
from src.figures.figure_kinds import needs_description
from src.image_store import get_store
from src.models import LectureDeck, LectureDiagram, LectureSlide

DETECT_ASK = "Find every diagram on this slide and say which ones are logic gate circuits."
MAX_ATTEMPTS = 2  # model reads per box; moving the box starts again
SAME_BOX_IOU = 0.5


class DeckJobError(Exception):
    """A deck job could not finish; the message is safe to show to the person."""


def _int_env(name, default):
    try:
        return int(os.environ.get(name, str(default)))
    except ValueError:
        return default


# --- slides ----------------------------------------------------------------------------------


def store_rendered(owner_id, rendered) -> list[dict]:
    """Put rendered slides in the image store. Returns [{page, image_id, width, height, hash, dhash}]."""
    store = get_store()
    return [
        {"page": s.page, "image_id": store.put(owner_id, s.png, "image/png"), "width": s.width,
         "height": s.height, "hash": s.hash, "dhash": s.dhash}
        for s in rendered
    ]


def add_slides(deck: LectureDeck, stored: list[dict], status="new") -> None:
    for s in stored:
        db.session.add(LectureSlide(
            deck_id=deck.deck_id, page=s["page"], image_id=s["image_id"], width=s["width"], height=s["height"],
            content_hash=s["hash"], dhash=s["dhash"], status=status,
        ))
    deck.source_hash = deck_hash([s["hash"] for s in stored])


def slide_image(slide: LectureSlide) -> Image.Image:
    got = get_store().get(slide.image_id)
    if not got:
        raise DeckJobError("The slide image is missing. Upload the slides again.")
    return Image.open(io.BytesIO(got[0])).convert("RGB")


def _png(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


# --- finding circuits on one slide -------------------------------------------------------------


def detect_slide(deck: LectureDeck, slide: LectureSlide) -> dict:
    """Ask the model where the figures are, and add a draft box for each one that is not decorative.

    Every kind of figure gets a box, with the kind the model named (the TA can change it). A decorative
    figure gets a box too, already set aside, so it can be listed and brought back. Boxes the TA drew,
    moved, retyped, skipped or reviewed are kept; earlier untouched found boxes are replaced; a found
    box that overlaps a kept one is not added again. Raises DeckJobError.
    """
    from src.circuits.model import ProviderError, get_provider
    from src.circuits.pipeline import MAX_IMAGE_SIDE
    from src.decks.prompts import load_prompt

    try:
        img = slide_image(slide)
        img.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE), Image.Resampling.LANCZOS)
        found = get_provider().detect_circuits(_png(img), "image/png", load_prompt("detect"), DETECT_ASK)
    except (ProviderError, DeckJobError) as e:
        slide.status = "error"
        slide.detect_error = str(e) if "by hand" in str(e) else f"{e} Draw the boxes by hand."
        db.session.commit()
        raise DeckJobError(slide.detect_error) from e

    regions = []
    for r in found.regions:
        try:
            box = clean_box([r.x_min, r.y_min, r.x_max, r.y_max])
        except ValueError:
            continue
        regions.append({"box": box, "in_scope": r.in_scope, "diagram_type": r.diagram_type, "kind": r.kind,
                        "what": r.what[:200], "context": (r.context or "").strip()[:300]})

    existing = LectureDiagram.query.filter_by(deck_id=deck.deck_id, page=slide.page).all()
    kept = []
    for d in existing:
        if d.origin == "found" and d.status == "draft" and not d.reviewed:
            db.session.delete(d)
        else:
            kept.append(json.loads(d.box_json))
    added = 0
    set_aside = 0
    for r in regions:
        if all(iou(r["box"], k) < SAME_BOX_IOU for k in kept):
            d = new_diagram(deck, slide.page, r["box"], "found", kind=r["diagram_type"] or "other_diagram")
            d.skipped = not needs_description(d.kind)
            d.what = r["what"] or None
            d.context = r["context"] or None
            db.session.add(d)
            kept.append(r["box"])
            if d.skipped:
                set_aside += 1
            else:
                added += 1
    slide.status = "found"
    slide.detect_error = None
    slide.detect_json = json.dumps(regions)
    db.session.commit()
    return {"deck_id": deck.deck_id, "page": slide.page, "found": added, "skipped": set_aside, "regions": regions}


def new_diagram(deck: LectureDeck, page: int, box, origin: str, kind: str = "circuit") -> LectureDiagram:
    import uuid

    return LectureDiagram(diagram_id=str(uuid.uuid4()), deck_id=deck.deck_id, page=page,
                          box_json=json.dumps(clean_box(box)), origin=origin, status="draft", kind=kind)


# --- reading one box -----------------------------------------------------------------------------


def process_diagram(deck: LectureDeck, diagram: LectureDiagram) -> dict:
    """Crop the box from its slide and read the circuit in it. Raises DeckJobError.

    The crop is kept (owned by the deck) so the TA can compare. If the box was moved or deleted
    while the model was working, the result is dropped.
    """
    from src.circuits.jobs import CircuitJobError, read_circuit_image

    box_then = diagram.box_json
    slide = LectureSlide.query.filter_by(deck_id=deck.deck_id, page=diagram.page).first()
    try:
        if slide is None:
            raise DeckJobError("The slide for this box is gone.")
        crop = _png(crop_box(slide_image(slide), json.loads(diagram.box_json)))
        store = get_store()
        old_crop = diagram.crop_image_id
        diagram.crop_image_id = store.put(deck.owner_id, crop, "image/png")
        if old_crop:
            store.delete(old_crop)
        db.session.commit()
        result = read_circuit_image(crop)
    except (CircuitJobError, DeckJobError) as e:
        db.session.rollback()
        latest = db.session.get(LectureDiagram, diagram.id)
        if latest is not None and latest.status == "processing":
            latest.status = "error"
            latest.error = str(e)
            db.session.commit()
        raise DeckJobError(str(e)) from e

    latest = db.session.get(LectureDiagram, diagram.id)
    if latest is None or latest.status != "processing" or latest.box_json != box_then:
        return {"diagram_id": diagram.diagram_id, "dropped": True}
    latest.result_json = json.dumps(result)
    latest.status = "done"
    latest.error = None
    latest.reviewed = False
    latest.slide_hash = slide.content_hash
    db.session.commit()
    return {"diagram_id": latest.diagram_id, "title": result["title"]}


def crop_bytes(deck: LectureDeck, diagram: LectureDiagram) -> bytes:
    """The picture inside the box: the kept crop, or made now (and kept) when there is none yet.
    Does not commit when it only reads. Raises DeckJobError."""
    store = get_store()
    if diagram.crop_image_id:
        got = store.get(diagram.crop_image_id, owner_id=deck.owner_id)
        if got:
            return got[0]
    slide = LectureSlide.query.filter_by(deck_id=deck.deck_id, page=diagram.page).first()
    if slide is None:
        raise DeckJobError("The slide for this box is gone.")
    crop = _png(crop_box(slide_image(slide), json.loads(diagram.box_json)))
    diagram.crop_image_id = store.put(deck.owner_id, crop, "image/png")
    db.session.commit()
    return crop


def describe_diagram(deck: LectureDeck, diagram: LectureDiagram) -> dict:
    """Write alt text and a long description for the figure in one box. Nothing is saved: the TA reads
    and edits the words first (they are saved with PATCH). If the box was moved or retyped while the
    model was working, the answer is dropped. Raises DeckJobError."""
    from src.figures.describe import DescribeError, describe_image

    box_then, kind_then = diagram.box_json, diagram.kind
    crop = crop_bytes(deck, diagram)
    try:
        out = describe_image(crop, "image/png", what=diagram.what, context=diagram.context)
    except DescribeError as e:
        raise DeckJobError(str(e)) from e
    latest = db.session.get(LectureDiagram, diagram.id)
    if latest is None or latest.box_json != box_then or latest.kind != kind_then:
        return {"diagram_id": diagram.diagram_id, "dropped": True}
    return {"diagram_id": diagram.diagram_id, "short_alt": out["short_alt"], "summary": out["summary"]}


def mark_failed(diagram_id: str, message: str) -> None:
    """Used by the job runner when something unexpected stops a diagram job."""
    d = LectureDiagram.query.filter_by(diagram_id=diagram_id).first()
    if d is not None and d.status == "processing":
        d.status = "error"
        d.error = message
        db.session.commit()


def mark_slide_failed(deck_id: str, page: int, message: str) -> None:
    s = LectureSlide.query.filter_by(deck_id=deck_id, page=page).first()
    if s is not None and s.status == "finding":
        s.status = "error"
        s.detect_error = message
        db.session.commit()


# --- deleting images --------------------------------------------------------------------------


def purge_deck_images(deck: LectureDeck) -> int:
    """Remove every slide, crop and pending-slide image the deck owns. Does not commit."""
    store = get_store()
    n = 0
    for s in LectureSlide.query.filter_by(deck_id=deck.deck_id).all():
        n += store.delete(s.image_id)
    for d in LectureDiagram.query.filter_by(deck_id=deck.deck_id).all():
        n += store.delete(d.crop_image_id)
    n += discard_pending(deck)
    return n


def discard_pending(deck: LectureDeck) -> int:
    """Drop a re-pulled version that was never applied. Does not commit."""
    if not deck.pending_json:
        return 0
    store = get_store()
    n = 0
    for s in json.loads(deck.pending_json).get("slides", []):
        n += store.delete(s.get("image_id"))
    deck.pending_json = None
    return n


__all__ = [
    "DeckError", "DeckJobError", "MAX_ATTEMPTS", "add_slides", "crop_bytes", "describe_diagram", "detect_slide",
    "discard_pending",
    "mark_failed", "mark_slide_failed", "new_diagram", "process_diagram", "purge_deck_images",
    "store_rendered",
]
