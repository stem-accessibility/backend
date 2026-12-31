from flask import Flask, request, jsonify, Blueprint
from openai import OpenAI
from openai import RateLimitError, APIError, Timeout
from typing import Optional
import xml.etree.ElementTree as ET
import json
import re
import time
import os
import base64    
import traceback
from src.db import db
from dotenv import load_dotenv
from src.diagrams.mermaid_parser import parse_mermaid_flowchart_td
from src.auth import optional_user, require_auth
from src.guest import client_ip, is_guest_owner, limiter
from flask import g
import uuid
# Import models after initializing db to avoid circular imports
from src.models import Flowchart, LongDescription, StudentNote, StudentPreference
from src.image_store import (
    ImageError,
    flowchart_image_data_url,
    set_flowchart_image,
)
from sqlalchemy import inspect, text
from src.study.study_utils import get_active_study_account, create_artifact_snapshot, get_or_create_active_study_session, touch_study_session, create_research_event
from src.study.event_types import EVENT_TYPES

from datetime import datetime
# Load environment variables from .env file (only in local/dev)





api_bp = Blueprint("api", __name__)

@api_bp.get("/")
def home():
    return "Hello, Render!", 200

# then move/define:
# @api_bp.route("/flowcharts"...)
# @api_bp.route("/publish/<flowchart_id>"...)
# @api_bp.route("/repo"...)
# etc.


def error(status: int, msg: str):
    return jsonify({"error": msg}), status

def extract_json_fenced(text: str) -> dict:
    """
    Extract JSON from a ```json fenced code block returned by a model.
    """
    import re
    m = re.search(r"```json\s*(.*?)\s*```", text, re.DOTALL | re.IGNORECASE)
    if not m:
        raise ValueError("No ```json fenced block found.")
    return json.loads(m.group(1))

SHARING_STATES = ("public", "link", "private")


def current_sharing(r: Flowchart) -> str:
    """
    The one setting people see: "public" (listed + has a link), "link" (has a link, not listed),
    or "private". Derived from the two stored flags, so a row that is marked public but was never
    published reads as "private" (which is what visitors actually get).
    """
    if not getattr(r, "is_published", False):
        return "private"
    return "public" if getattr(r, "visibility", "private") == "public" else "link"


def apply_sharing(r: Flowchart, sharing: str) -> None:
    """
    Set visibility + publication together so they cannot drift apart. The slug is kept when
    unpublishing, so re-sharing restores the same link.
    """
    if sharing not in SHARING_STATES:
        raise ValueError("sharing must be 'public', 'link', or 'private'")
    if sharing == "private":
        r.visibility = "private"
        r.is_published = False
        r.published_at = None
        return
    r.visibility = "public" if sharing == "public" else "private"
    if not r.public_slug:
        r.public_slug = uuid.uuid4().hex[:12]
    if not r.is_published:
        r.is_published = True
        r.published_at = datetime.utcnow()


def serialize_flowchart(r: Flowchart, include_json: bool = True, public_mode: bool = False):
    has_image = bool(getattr(r, "image_id", None) or getattr(r, "image_data_url", None))
    image_public = bool(getattr(r, "image_public", False))

    if public_mode:
        # Visitors only see the source image when the owner chose to share it.
        has_image = has_image and image_public
        image_endpoint = f"/p/{r.public_slug}/image" if (has_image and r.public_slug and r.is_published) else None
    else:
        image_endpoint = f"/get/{r.flowchart_id}/image" if has_image else None

    payload = {
        "flowchart_id": r.flowchart_id,
        "title": getattr(r, "title", None),
        "short_alt": getattr(r, "short_alt", None),
        "visibility": getattr(r, "visibility", "private"),
        "sharing": current_sharing(r),
        "image_public": image_public,
        "flowchart_type": getattr(r, "flowchart_type", "unknown"),
        "guest": is_guest_owner(getattr(r, "owner_id", None)),
        "summary": r.summary,
        "has_image": has_image,
        "image_mime": getattr(r, "image_mime", None),
        "image_endpoint": image_endpoint,
        "created_at": r.created_at.isoformat() if getattr(r, "created_at", None) else None,
        "version": getattr(r, "version", None),
        "is_published": bool(getattr(r, "is_published", False)),
        "public_slug": getattr(r, "public_slug", None),
        "published_at": r.published_at.isoformat() if getattr(r, "published_at", None) else None,
        "deleted_at": r.deleted_at.isoformat() if getattr(r, "deleted_at", None) else None,
        "cloned_from_slug": getattr(r, "cloned_from_slug", None),
    }
    if not public_mode:
        payload["cloned_from_id"] = getattr(r, "cloned_from_id", None)
    if include_json:
        payload["json_data"] = json.loads(r.json_data) if r.json_data else None
    return payload

def get_owned_flowchart_or_404(flowchart_id: str) -> Flowchart:
    r = (
        Flowchart.query
        .filter_by(flowchart_id=flowchart_id, owner_id=g.user_id)
        .filter(Flowchart.deleted_at.is_(None))
        .first()
    )
    return r


from src.charts.chart_validation import ChartValidationError, clean_chart_json
from src.figures.image_types import (
    CHART_TYPE,
    CIRCUIT_TYPE,
    DESCRIBED_TYPE,
    FIXED_SHAPE_TYPES,
    MAX_TYPE_LENGTH,
)


def json_data_for_type(flowchart_type, json_data, previous_json_data=None):
    """The json_data to store for this kind of STEM image. Raises _CircuitRejected or
    ChartValidationError (both become a 400)."""
    if flowchart_type == CIRCUIT_TYPE:
        return circuit_json_for_save(json_data, previous_json_data)
    if flowchart_type == CHART_TYPE:
        return clean_chart_json(json_data)
    if flowchart_type == DESCRIBED_TYPE:
        return {}  # nothing structured: the description is the content
    return json_data


def type_change_error(old, new):
    """Why a row can't change from `old` to `new`, or None. The shape of json_data differs by kind."""
    if old == new or (old not in FIXED_SHAPE_TYPES and new not in FIXED_SHAPE_TYPES):
        return None
    if old == CIRCUIT_TYPE:
        return "A circuit can't be changed to another image type"
    if new == CIRCUIT_TYPE:
        return "An image can't be changed into a circuit; create a new circuit instead"
    if old in FIXED_SHAPE_TYPES:
        return f"A {old} image can't be changed to another image type"
    return f"An image can't be changed into a {new} image; create a new one instead"


class _CircuitRejected(Exception):
    """A circuit save the server refused; becomes a 400 with the problems listed."""

    def __init__(self, problems):
        super().__init__(" ".join(problems))
        self.problems = problems


def circuit_json_for_save(json_data, previous_json_data=None, render: bool = True) -> dict:
    """The json_data to store for a circuit row.

    Every derived view (connections, truth tables, tactile SVG, LaTeX, preview) is rebuilt on the
    server from the netlist the client sent, so nothing the browser renders is trusted.
    """
    from src.circuits.storage import CircuitDataError, prepare_for_save

    if isinstance(json_data, str):
        try:
            json_data = json.loads(json_data)
        except ValueError:
            raise _CircuitRejected(["json_data is not valid JSON."])
    if isinstance(previous_json_data, str):
        try:
            previous_json_data = json.loads(previous_json_data)
        except ValueError:
            previous_json_data = None
    try:
        return prepare_for_save(json_data, previous_json_data, render=render)
    except CircuitDataError as e:
        raise _CircuitRejected(e.problems)


def circuit_error(e: "_CircuitRejected"):
    return jsonify({"error": "The circuit can't be saved: " + " ".join(e.problems), "problems": e.problems}), 400


# -------------------------
# Routes
# -------------------------

@api_bp.route("/whoami", methods=["GET"])
@require_auth
def whoami():
    return jsonify({"user_id": g.user_id, "email": g.user_email}), 200

# -------- Mermaid parsing --------
@api_bp.route('/parse-mermaid', methods=['POST'])
def parse_mermaid():
    try:
        payload = request.get_json(silent=True) or {}
        mermaid = payload.get('mermaid', '')

        if not isinstance(mermaid, str) or not mermaid.strip():
            return jsonify({'error': 'Missing mermaid string'}), 400

        parsed = parse_mermaid_flowchart_td(mermaid)
        return jsonify(parsed), 200

    except Exception as e:
        print("Error in /parse-mermaid:", traceback.format_exc())
        return jsonify({'error': f'Internal Server Error: {str(e)}'}), 500

# -------- Flowchart CRUD --------
def deck_of_images(flowchart_ids):
    """{flowchart_id: (deck_id, title, public_slug, page)} for STEM images that came from a lecture deck that still exists.

    The lists show such images as part of their deck, not one by one. A deleted deck gives its images back."""
    ids = [i for i in flowchart_ids if i]
    if not ids:
        return {}
    from src.models import LectureDeck, LectureDiagram

    found = {}
    for chunk_start in range(0, len(ids), 500):
        chunk = ids[chunk_start:chunk_start + 500]
        q = (
            db.session.query(LectureDiagram.flowchart_id, LectureDeck.deck_id, LectureDeck.title, LectureDeck.public_slug, LectureDiagram.page)
            .join(LectureDeck, LectureDeck.deck_id == LectureDiagram.deck_id)
            .filter(LectureDiagram.flowchart_id.in_(chunk), LectureDeck.deleted_at.is_(None))
        )
        for fid, did, title, slug, page in q.all():
            found[fid] = (did, title, slug, page)
    return found


@api_bp.route("/flowcharts", methods=["GET"])
@require_auth
def list_flowcharts():
    rows = (
        Flowchart.query
        .filter_by(owner_id=g.user_id)
        .filter(Flowchart.deleted_at.is_(None))
        .order_by(Flowchart.created_at.desc())
        .all()
    )
    decks = deck_of_images([r.flowchart_id for r in rows])
    out = []
    for r in rows:
        item = serialize_flowchart(r, include_json=False)
        if r.flowchart_id in decks:
            item["deck_id"] = decks[r.flowchart_id][0]
            item["deck_page"] = decks[r.flowchart_id][3]  # its slide, so the list can pick the deck's first one
        out.append(item)
    return jsonify(out), 200

@api_bp.route("/flowcharts", methods=["POST"])
@require_auth
def create_flowchart():
    """
    Create a flowchart row.
    Required: json_data (dict/list), summary (str)
    Optional: flowchart_id, title, short_alt, sharing ("public" | "link" | "private"; default
    "private"), image_public, flowchart_type, image_data_url, image_mime.
    The older "visibility" field is still accepted ("public" -> sharing "public").
    """
    try:
        data = request.get_json(silent=True) or {}
        if data.get("sharing") is not None and data["sharing"] not in SHARING_STATES:
            return error(400, "sharing must be 'public', 'link', or 'private'")

        json_data = data.get("json_data")
        summary = data.get("summary")
        short_alt = data.get("short_alt")

        if json_data is None:
            return error(400, "Missing required field: json_data")

        if summary is not None and not isinstance(summary, str):
            return error(400, "summary must be a string")

        if short_alt is not None and not isinstance(short_alt, str):
            return error(400, "short_alt must be a string")

        flowchart_id = data.get("flowchart_id") or str(uuid.uuid4())

        existing = Flowchart.query.filter_by(flowchart_id=flowchart_id, owner_id=g.user_id).first()
        if existing:
            return error(400, "Flowchart with this ID already exists")

        flowchart_type = data.get("flowchart_type", "unknown")
        if not isinstance(flowchart_type, str) or not flowchart_type or len(flowchart_type) > MAX_TYPE_LENGTH:
            return error(400, f"flowchart_type must be text of at most {MAX_TYPE_LENGTH} characters")
        json_data = json_data_for_type(flowchart_type, json_data)

        r = Flowchart(
            flowchart_id=flowchart_id,
            owner_id=g.user_id,
            json_data=json.dumps(json_data),
            summary=summary,
            title=data.get("title"),
            short_alt=short_alt,
            flowchart_type=flowchart_type,
            image_public=bool(data.get("image_public", False)),
        )
        # The original goes to the image store (not the flowchart row); ImageError -> 400 below.
        set_flowchart_image(r, data.get("image_data_url"))
        # "sharing" is preferred; the older "visibility" field maps onto it.
        sharing = data.get("sharing")
        if sharing is None:
            sharing = "public" if data.get("visibility") == "public" else "private"
        apply_sharing(r, sharing)

        db.session.add(r)
        db.session.commit()
        study_account = get_active_study_account(r.owner_id)

        if study_account:
            study_session = get_or_create_active_study_session(study_account, r.owner_id)

            snapshot_type = "machine_draft" if r.summary else "initial_upload"

            snapshot = create_artifact_snapshot(
                study_session_id=study_session.id,
                flowchart_id=r.flowchart_id,
                snapshot_type=snapshot_type,
                image_data_url=flowchart_image_data_url(r),
                image_mime=r.image_mime,
                json_data=json.loads(r.json_data) if r.json_data else None,
                short_alt=r.short_alt,
                summary=r.summary,
                title=r.title,
                public_slug=r.public_slug,
            )
            touch_study_session(study_session)
            print("Created artifact snapshot:", snapshot.id)

       
        
        return jsonify(serialize_flowchart(r, include_json=False)), 201

    except _CircuitRejected as e:
        db.session.rollback()
        return circuit_error(e)
    except ChartValidationError as e:
        db.session.rollback()
        return error(400, f"The chart can't be saved: {e}")
    except ImageError as e:
        db.session.rollback()
        return error(400, str(e))
    except Exception as e:
        print("Error in POST /flowcharts:", traceback.format_exc())
        db.session.rollback()
        return error(500, str(e))

@api_bp.route('/get/<flowchart_id>', methods=['GET'])
@require_auth
def get_flowchart(flowchart_id):
    try:
        r = get_owned_flowchart_or_404(flowchart_id)
        if not r:
            return error(404, "Flowchart not found")
        return jsonify(serialize_flowchart(r, include_json=True)), 200
    except Exception as e:
        print("Error in GET /get/<flowchart_id>:", traceback.format_exc())
        return error(500, str(e))

@api_bp.route('/get/<flowchart_id>/image', methods=['GET'])
@require_auth
def get_flowchart_image(flowchart_id):
    r = get_owned_flowchart_or_404(flowchart_id)
    url = flowchart_image_data_url(r) if r else None
    if not url:
        return error(404, "Image not found")
    return jsonify({"image_data_url": url, "image_mime": r.image_mime}), 200


@api_bp.route('/flowcharts/<flowchart_id>/image', methods=['DELETE'])
@require_auth
def delete_flowchart_image(flowchart_id):
    """Remove only the original image; the STEM image itself stays."""
    try:
        r = get_owned_flowchart_or_404(flowchart_id)
        if not r:
            return error(404, "Flowchart not found")
        set_flowchart_image(r, None)
        db.session.commit()
        return jsonify(serialize_flowchart(r, include_json=False)), 200
    except Exception as e:
        print("Error in DELETE /flowcharts/<flowchart_id>/image:", traceback.format_exc())
        db.session.rollback()
        return error(500, str(e))


@api_bp.route('/flowcharts/<flowchart_id>', methods=['PUT'])
@require_auth
def update_flowchart(flowchart_id):
    """
    Update editable fields:
      - json_data, summary, title, short_alt, flowchart_type
      - image_data_url, image_mime
    NOTE: publishing + repo visibility have separate endpoints.
    """
    try:
        data = request.get_json(silent=True) or {}
        r = get_owned_flowchart_or_404(flowchart_id)
        if not r:
            return error(404, "Flowchart not found")

        had_summary_before = bool(r.summary and r.summary.strip())

        # A circuit, a chart and a described image keep their kind: each has its own json_data shape.
        if "flowchart_type" in data:
            new_type = data["flowchart_type"]
            if not isinstance(new_type, str) or not new_type or len(new_type) > MAX_TYPE_LENGTH:
                return error(400, f"flowchart_type must be text of at most {MAX_TYPE_LENGTH} characters")
            problem = type_change_error(r.flowchart_type, new_type)
            if problem:
                return error(400, problem)

        if "json_data" in data:
            jd = data["json_data"]
            if r.flowchart_type in FIXED_SHAPE_TYPES:
                r.json_data = json.dumps(json_data_for_type(r.flowchart_type, jd, r.json_data))
            elif isinstance(jd, str):
                # validate
                json.loads(jd)
                r.json_data = jd
            else:
                r.json_data = json.dumps(jd)

        if "summary" in data:
            if data["summary"] is not None and not isinstance(data["summary"], str):
                return error(400, "summary must be a string")
            r.summary = data["summary"]

        for field in ["title", "short_alt", "flowchart_type"]:
            if field in data:
                setattr(r, field, data[field])

        if "image_data_url" in data:
            set_flowchart_image(r, data["image_data_url"])  # None removes it; ImageError -> 400

        db.session.commit()

        has_summary_now = bool(r.summary and r.summary.strip())

        snapshot_type = "machine_draft" if (not had_summary_before and has_summary_now) else "saved_revision"
        study_account = get_active_study_account(g.user_id)

        if study_account:
            study_session = get_or_create_active_study_session(study_account, g.user_id)

            snapshot = create_artifact_snapshot(
                study_session_id=study_session.id,
                flowchart_id=r.flowchart_id,
                snapshot_type=snapshot_type,
                image_data_url=flowchart_image_data_url(r),
                image_mime=r.image_mime,
                json_data=json.loads(r.json_data) if r.json_data else None,
                short_alt=r.short_alt,
                summary=r.summary,
                title=r.title,
                public_slug=r.public_slug,
            )
            touch_study_session(study_session)
            print("Created artifact snapshot:", snapshot.id)
        return jsonify(serialize_flowchart(r, include_json=True)), 200

    except _CircuitRejected as e:
        db.session.rollback()
        return circuit_error(e)
    except ChartValidationError as e:
        db.session.rollback()
        return error(400, f"The chart can't be saved: {e}")
    except ImageError as e:
        db.session.rollback()
        return error(400, str(e))
    except Exception as e:
        print("Error in PUT /flowcharts/<flowchart_id>:", traceback.format_exc())
        db.session.rollback()
        return error(500, str(e))

@api_bp.route("/flowcharts/<flowchart_id>", methods=["DELETE"])
@require_auth
def delete_flowchart(flowchart_id):
    """
    Soft delete.
    """
    try:
        r = get_owned_flowchart_or_404(flowchart_id)
        if not r:
            return error(404, "Flowchart not found")
        r.deleted_at = datetime.utcnow()
        set_flowchart_image(r, None)  # deleting a STEM image deletes its original too
        db.session.commit()
        return jsonify({"flowchart_id": flowchart_id, "deleted": True}), 200
    except Exception as e:
        print("Error in DELETE /flowcharts/<flowchart_id>:", traceback.format_exc())
        db.session.rollback()
        return error(500, str(e))


# -------- Sharing (who can see it) --------
@api_bp.route("/flowcharts/<flowchart_id>/sharing", methods=["PUT"])
@require_auth
def set_sharing(flowchart_id):
    """
    One setting for who can see a diagram. Replaces the separate publish + repo-visibility calls.
    Body: {"sharing": "public" | "link" | "private", "image_public": bool (optional)}
      public  -> has a /p/<slug> page and is listed in Browse
      link    -> has a /p/<slug> page, not listed
      private -> only the owner
    image_public controls whether the uploaded source image is shown on the shared page.
    """
    try:
        r = get_owned_flowchart_or_404(flowchart_id)
        if not r:
            return error(404, "Flowchart not found")

        data = request.get_json(silent=True) or {}
        sharing = data.get("sharing")
        if sharing not in SHARING_STATES:
            return error(400, "sharing must be 'public', 'link', or 'private'")
        if "image_public" in data and not isinstance(data["image_public"], bool):
            return error(400, "image_public must be true or false")

        apply_sharing(r, sharing)
        if "image_public" in data:
            r.image_public = data["image_public"]

        db.session.commit()
        return jsonify({
            **serialize_flowchart(r, include_json=False),
            "public_url": f"/p/{r.public_slug}" if r.is_published and r.public_slug else None,
        }), 200

    except Exception as e:
        print("Error in PUT /flowcharts/<flowchart_id>/sharing:", traceback.format_exc())
        db.session.rollback()
        return error(500, str(e))


# -------- Publishing (permalink) --------
@api_bp.route("/publish/<flowchart_id>", methods=["POST"])
@require_auth
def publish_flowchart(flowchart_id):
    """
    Controls permalink publishing.
    Does NOT control repository discoverability.
    """
    try:
        r = get_owned_flowchart_or_404(flowchart_id)
        if not r:
            return error(404, "Flowchart not found")

        data = request.get_json(silent=True) or {}
        publish = bool(data.get("publish", True))

        # Deprecated: use PUT /flowcharts/<id>/sharing. Kept so older clients keep working.
        if publish:
            apply_sharing(r, "public" if r.visibility == "public" else "link")
        else:
            apply_sharing(r, "private")

        db.session.commit()

        return jsonify({
            "flowchart_id": r.flowchart_id,
            "is_published": r.is_published,
            "public_slug": r.public_slug,
            "public_url": f"/p/{r.public_slug}" if r.is_published and r.public_slug else None,
        }), 200

    except Exception as e:
        print("Error in POST /publish/<flowchart_id>:", traceback.format_exc())
        db.session.rollback()
        return error(500, str(e))

@api_bp.route("/p/<public_slug>", methods=["GET"])
def get_published_flowchart(public_slug):
    r = (
        Flowchart.query
        .filter_by(public_slug=public_slug, is_published=True)
        .filter(Flowchart.deleted_at.is_(None))
        .first()
    )
    if not r:
        return error(404, "Not found")
    out = serialize_flowchart(r, include_json=True, public_mode=True)
    out["deck"] = _shared_deck_of(r)
    return jsonify(out), 200


def _shared_deck_of(r):
    """{title, public_slug, page} of the shared lecture deck this figure belongs to, or None.

    Lets the figure's page offer a way back to the deck. Only a deck that is shared (it has a link students can
    open) is named; a private deck is not revealed."""
    from src.models import LectureDeck, LectureDiagram

    row = (
        db.session.query(LectureDeck.title, LectureDeck.public_slug, LectureDiagram.page)
        .join(LectureDiagram, LectureDiagram.deck_id == LectureDeck.deck_id)
        .filter(
            LectureDiagram.flowchart_id == r.flowchart_id,
            LectureDiagram.status == "confirmed",
            LectureDeck.deleted_at.is_(None),
            LectureDeck.is_published.is_(True),
            LectureDeck.public_slug.isnot(None),
        )
        .first()
    )
    if not row:
        return None
    return {"title": row[0], "public_slug": row[1], "page": row[2]}



@api_bp.route("/p/<public_slug>/image", methods=["GET"])
def get_published_flowchart_image(public_slug):
    r = (
        Flowchart.query
        .filter_by(public_slug=public_slug, is_published=True, image_public=True)
        .filter(Flowchart.deleted_at.is_(None))
        .first()
    )
    url = flowchart_image_data_url(r) if r else None
    if not url:
        return error(404, "Not found")
    return jsonify({"image_data_url": url, "image_mime": r.image_mime}), 200


def _published_flowchart_or_none(public_slug: str):
    return (
        Flowchart.query
        .filter_by(public_slug=public_slug, is_published=True)
        .filter(Flowchart.deleted_at.is_(None))
        .first()
    )


@api_bp.route("/p/<public_slug>/clone", methods=["POST"])
@require_auth
def clone_published_flowchart(public_slug):
    """Copy a published STEM image into the signed-in user's private workspace so they can edit it."""
    clone_limit = int(os.environ.get("CLONES_PER_HOUR", "30"))
    if not limiter.allow(f"clone:{g.user_id}", clone_limit, 3600):
        return error(429, "You have made a lot of copies in the last hour. Please wait a while and try again.")

    source = _published_flowchart_or_none(public_slug)
    if not source:
        return error(404, "Not found")

    try:
        raw_json = json.loads(source.json_data) if source.json_data else {}
        stored_json = json_data_for_type(
            source.flowchart_type,
            raw_json,
            previous_json_data=source.json_data,
        )
    except _CircuitRejected as e:
        return circuit_error(e)
    except ValueError:
        print("Validation error in POST /p/<slug>/clone:", traceback.format_exc())
        return error(400, "This figure could not be copied because its stored data is invalid.")

    base_title = (source.title or "").strip()
    clone_title = f"{base_title} (Copy)" if base_title else "Untitled copy"

    clone = Flowchart(
        flowchart_id=str(uuid.uuid4()),
        owner_id=g.user_id,
        flowchart_type=source.flowchart_type,
        json_data=json.dumps(stored_json),
        title=clone_title,
        short_alt=source.short_alt,
        summary=source.summary,
        is_published=False,
        visibility="private",
        image_public=False,
        cloned_from_id=source.flowchart_id,
        cloned_from_slug=source.public_slug,
    )

    try:
        # Respect the original owner's image privacy: only copy the picture when image_public is True.
        if source.image_public:
            url = flowchart_image_data_url(source)
            if url:
                set_flowchart_image(clone, url)

        db.session.add(clone)
        db.session.commit()
    except ImageError:
        db.session.rollback()
        print("Image error in POST /p/<slug>/clone:", traceback.format_exc())
        return error(400, "Could not copy the image attached to this figure.")
    except Exception:
        db.session.rollback()
        print("Error in POST /p/<slug>/clone:", traceback.format_exc())
        return error(500, "Could not make a copy right now. Please try again.")

    return jsonify(serialize_flowchart(clone, include_json=True)), 201


def _serialize_note(n: StudentNote):
    return {
        "note_id": n.note_id,
        "flowchart_id": n.flowchart_id,
        "target_key": n.target_key,
        "target_label": n.target_label,
        "body": n.body,
        "created_at": n.created_at.isoformat() if n.created_at else None,
        "updated_at": n.updated_at.isoformat() if n.updated_at else None,
    }


MAX_NOTE_BODY_LENGTH = 10000


def _clean_note_fields(data):
    body = data.get("body")
    if not isinstance(body, str) or not body.strip():
        return None, None, None, "Write a note before saving."
    body = body.strip()
    if len(body) > MAX_NOTE_BODY_LENGTH:
        return None, None, None, f"Notes can be at most {MAX_NOTE_BODY_LENGTH} characters."

    raw_key = data.get("target_key")
    if raw_key is None or raw_key == "":
        target_key = None
    elif isinstance(raw_key, str):
        target_key = raw_key.strip()[:128] or None
    else:
        return None, None, None, "target_key must be text."

    raw_label = data.get("target_label")
    if raw_label is None or raw_label == "":
        target_label = None
    elif isinstance(raw_label, str):
        target_label = raw_label.strip()[:200] or None
    else:
        return None, None, None, "target_label must be text."

    return body, target_key, target_label, None


def _note_family_ids(user_id: str, fc) -> list:
    """The figures whose notes a student sees together: the original, and every copy of it that they made.

    Notes written on the original show on the student's copies, and notes written on a copy show on the
    original. A note stays on the figure it was written on, and stays the student's own."""
    root = fc.cloned_from_id or fc.flowchart_id
    mine = (
        Flowchart.query
        .filter_by(owner_id=user_id, cloned_from_id=root)
        .filter(Flowchart.deleted_at.is_(None))
        .all()
    )
    ids = {root, fc.flowchart_id}
    ids.update(c.flowchart_id for c in mine)
    return sorted(ids)


def _own_flowchart_or_none(flowchart_id: str):
    return (
        Flowchart.query
        .filter_by(flowchart_id=flowchart_id, owner_id=g.user_id)
        .filter(Flowchart.deleted_at.is_(None))
        .first()
    )


def _notes_list(fc):
    rows = (
        StudentNote.query
        .filter(StudentNote.user_id == g.user_id, StudentNote.flowchart_id.in_(_note_family_ids(g.user_id, fc)))
        .order_by(StudentNote.created_at.asc(), StudentNote.id.asc())
        .all()
    )
    return jsonify({"notes": [_serialize_note(n) for n in rows]}), 200


def _notes_create(fc):
    data = request.get_json(silent=True) or {}
    body, target_key, target_label, err = _clean_note_fields(data)
    if err:
        return error(400, err)
    note = StudentNote(
        note_id=str(uuid.uuid4()),
        user_id=g.user_id,
        flowchart_id=fc.flowchart_id,
        target_key=target_key,
        target_label=target_label,
        body=body,
    )
    db.session.add(note)
    db.session.commit()
    return jsonify(_serialize_note(note)), 201


def _note_in_family(fc, note_id: str):
    return StudentNote.query.filter(
        StudentNote.note_id == note_id,
        StudentNote.user_id == g.user_id,
        StudentNote.flowchart_id.in_(_note_family_ids(g.user_id, fc)),
    ).first()


def _notes_update(fc, note_id: str):
    note = _note_in_family(fc, note_id)
    if not note:
        return error(404, "Note not found")
    data = request.get_json(silent=True) or {}
    body, target_key, target_label, err = _clean_note_fields(data)
    if err:
        return error(400, err)
    note.body = body
    if "target_key" in data:
        note.target_key = target_key
    if "target_label" in data:
        note.target_label = target_label
    db.session.commit()
    return jsonify(_serialize_note(note)), 200


def _notes_delete(fc, note_id: str):
    note = _note_in_family(fc, note_id)
    if not note:
        return error(404, "Note not found")
    db.session.delete(note)
    db.session.commit()
    return jsonify({"deleted": True}), 200


# Notes on a shared figure, by its link.
@api_bp.route("/p/<public_slug>/notes", methods=["GET"])
@require_auth
def list_student_notes(public_slug):
    r = _published_flowchart_or_none(public_slug)
    return _notes_list(r) if r else error(404, "Not found")


@api_bp.route("/p/<public_slug>/notes", methods=["POST"])
@require_auth
def create_student_note(public_slug):
    r = _published_flowchart_or_none(public_slug)
    return _notes_create(r) if r else error(404, "Not found")


@api_bp.route("/p/<public_slug>/notes/<note_id>", methods=["PUT"])
@require_auth
def update_student_note(public_slug, note_id):
    r = _published_flowchart_or_none(public_slug)
    return _notes_update(r, note_id) if r else error(404, "Not found")


@api_bp.route("/p/<public_slug>/notes/<note_id>", methods=["DELETE"])
@require_auth
def delete_student_note(public_slug, note_id):
    r = _published_flowchart_or_none(public_slug)
    return _notes_delete(r, note_id) if r else error(404, "Not found")


# The same notes on a figure the student owns (their copy), which has no public link.
@api_bp.route("/flowcharts/<flowchart_id>/notes", methods=["GET"])
@require_auth
def list_my_figure_notes(flowchart_id):
    r = _own_flowchart_or_none(flowchart_id)
    return _notes_list(r) if r else error(404, "Not found")


@api_bp.route("/flowcharts/<flowchart_id>/notes", methods=["POST"])
@require_auth
def create_my_figure_note(flowchart_id):
    r = _own_flowchart_or_none(flowchart_id)
    return _notes_create(r) if r else error(404, "Not found")


@api_bp.route("/flowcharts/<flowchart_id>/notes/<note_id>", methods=["PUT"])
@require_auth
def update_my_figure_note(flowchart_id, note_id):
    r = _own_flowchart_or_none(flowchart_id)
    return _notes_update(r, note_id) if r else error(404, "Not found")


@api_bp.route("/flowcharts/<flowchart_id>/notes/<note_id>", methods=["DELETE"])
@require_auth
def delete_my_figure_note(flowchart_id, note_id):
    r = _own_flowchart_or_none(flowchart_id)
    return _notes_delete(r, note_id) if r else error(404, "Not found")


# A student's reading and download settings, one set per account.
@api_bp.route("/me/preferences", methods=["GET"])
@require_auth
def get_my_preferences():
    from src.preferences import merged

    row = StudentPreference.query.filter_by(user_id=g.user_id).first()
    try:
        stored = json.loads(row.data) if row and row.data else {}
    except ValueError:
        stored = {}
    return jsonify({"preferences": merged(stored)}), 200


@api_bp.route("/me/preferences", methods=["PUT"])
@require_auth
def put_my_preferences():
    from src.preferences import PreferenceError, clean_preferences, merged

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return error(400, "Send the settings as JSON.")
    try:
        clean = clean_preferences(data.get("preferences", data), strict=True)
    except PreferenceError as e:
        return error(400, str(e))
    row = StudentPreference.query.filter_by(user_id=g.user_id).first()
    if row is None:
        row = StudentPreference(user_id=g.user_id, data="{}")
        db.session.add(row)
    row.data = json.dumps(merged(clean))
    db.session.commit()
    return jsonify({"preferences": merged(clean)}), 200


MAX_QA_QUESTION_LENGTH = 500


@api_bp.route("/p/<public_slug>/ask", methods=["POST"])
@require_auth
def ask_about_published_flowchart(public_slug):
    """Answer a signed-in student's question about a published STEM image.

    Uses deterministic structural lookup first (zero latency, zero hallucination), and falls back
    to the configured OpenRouter model with a per-user hourly quota for open-ended questions.
    """
    from src import llm
    from src.figures.qa import answer_locally, build_qa_context, build_qa_prompt
    from src.jobs import quota

    if not limiter.allow(f"qa_req:{g.user_id}", 120, 3600):
        return error(429, "You have asked a lot of questions recently. Please wait a while and try again.")

    r = _published_flowchart_or_none(public_slug)
    if not r:
        return error(404, "Not found")

    data = request.get_json(silent=True) or {}
    question = data.get("question")
    if not isinstance(question, str) or not question.strip():
        return error(400, "Write a question before asking.")
    question = question.strip()
    if len(question) > MAX_QA_QUESTION_LENGTH:
        return error(400, f"Questions can be at most {MAX_QA_QUESTION_LENGTH} characters.")

    try:
        json_data = json.loads(r.json_data) if r.json_data else {}
    except Exception:
        json_data = {}

    local_answer = answer_locally(r.flowchart_type, question, json_data)
    if local_answer:
        return jsonify({"answer": local_answer, "source": "local"}), 200

    if not llm.is_configured():
        return jsonify({
            "answer": (
                "AI question answering is not enabled on this server, so only direct structural questions "
                "(such as counts, chart min/max/average, circuit inputs/outputs/expressions/truth-table lookups, "
                "or node connections) can be answered automatically."
            ),
            "source": "local",
        }), 200

    qa_limit = int(os.environ.get("QA_AI_CALLS_PER_HOUR", "40"))
    if not quota.within(g.user_id, ("diagram_qa",), qa_limit):
        return error(429, "You have reached your hourly limit for AI questions. Please try again later.")

    quota.record(g.user_id, "diagram_qa", {"slug": public_slug})

    context = build_qa_context(
        title=r.title,
        flowchart_type=r.flowchart_type,
        short_alt=r.short_alt,
        summary=r.summary,
        json_data=json_data,
    )
    prompt = build_qa_prompt(context, question)
    try:
        answer = llm.complete(
            prompt,
            model=llm.MODEL_SUMMARY,
            temperature=0.2,
            max_tokens=500,
            retries=1,
        )
    except Exception:
        print("Error in POST /p/<slug>/ask:", traceback.format_exc())
        return error(502, "Could not get an answer from the AI model right now. Please try again.")

    if not answer:
        return error(502, "The AI model returned an empty answer. Please try again.")

    return jsonify({"answer": answer, "source": "ai", "model": llm.MODEL_SUMMARY}), 200

# -------- Repo visibility (discoverability) --------
@api_bp.route("/research/<flowchart_id>", methods=["POST"])
@require_auth
def set_repo_visibility(flowchart_id):
    """
    visibility controls discoverability in an open repository listing.
    Expected JSON: {"visibility": "public"|"private"}
    """
    try:
        r = get_owned_flowchart_or_404(flowchart_id)
        if not r:
            return error(404, "Flowchart not found")

        data = request.get_json(silent=True) or {}
        v = data.get("visibility")
        if v not in ["public", "private"]:
            return error(400, "visibility must be 'public' or 'private'")

        # Deprecated: use PUT /flowcharts/<id>/sharing. "public" now also publishes, so a row
        # can no longer be marked public yet stay invisible.
        apply_sharing(r, "public" if v == "public" else ("link" if r.is_published else "private"))
        db.session.commit()
        return jsonify({"flowchart_id": r.flowchart_id, "visibility": r.visibility, "sharing": current_sharing(r)}), 200

    except Exception as e:
        print("Error in POST /repo/<flowchart_id>:", traceback.format_exc())
        db.session.rollback()
        return error(500, str(e))

@api_bp.route("/repo", methods=["GET"])
def list_repo_flowcharts():
    """
    Public listing endpoint for the open repo.
    (Recommended: only show items that are BOTH repo-public AND permalink-published.)
    """
    rows = (
        Flowchart.query
        .filter_by(visibility="public", is_published=True)
        .filter(Flowchart.deleted_at.is_(None))
        .order_by(Flowchart.published_at.desc().nullslast())
        .all()
    )
    out = [serialize_flowchart(r, include_json=False, public_mode=True) for r in rows]
    # A lecture deck shared publicly is one item here, linking to its student page. Its images are reachable
    # by link only, so they are not listed one by one.
    from src.models import LectureDeck, LectureDiagram

    decks = (
        LectureDeck.query.filter_by(visibility="public", is_published=True)
        .filter(LectureDeck.deleted_at.is_(None))
        .order_by(LectureDeck.published_at.desc().nullslast())
        .all()
    )
    for d in decks:
        n = LectureDiagram.query.filter_by(deck_id=d.deck_id, status="confirmed", skipped=False).count()
        out.append({
            "item_type": "deck",
            "deck_id": d.deck_id,
            "title": d.title,
            "public_slug": d.public_slug,
            "published_at": d.published_at.isoformat() if d.published_at else None,
            "images": n,
        })
    return jsonify(out), 200

# ----- Pilot Specific Help ----- #
@api_bp.route("/flowcharts/<flowchart_id>/finalize-export", methods=["POST"])
@require_auth
def finalize_export_snapshot(flowchart_id):
    """
    Create a final_verified artifact snapshot when a study participant exports.
    Accepts optional JSON metadata such as export_type.
    """
    try:
        r = get_owned_flowchart_or_404(flowchart_id)
        if not r:
            return error(404, "Flowchart not found")

        data = request.get_json(silent=True) or {}
        export_type = data.get("export_type")

        study_account = get_active_study_account(g.user_id)

        if not study_account:
            return jsonify({
                "ok": True,
                "logged": False,
                "reason": "user is not an active study account"
            }), 200

        study_session = get_or_create_active_study_session(study_account, g.user_id)

        snapshot = create_artifact_snapshot(
            study_session_id=study_session.id,
            flowchart_id=r.flowchart_id,
            snapshot_type="final_verified",
            file_name=None,
            image_data_url=flowchart_image_data_url(r),
            image_mime=r.image_mime,
            json_data=json.loads(r.json_data) if r.json_data else None,
            short_alt=r.short_alt,
            summary=r.summary,
            title=r.title,
            public_slug=r.public_slug,
            metadata_json={
                "export_type": export_type
            } if export_type else None,
        )
        touch_study_session(study_session)

        print("Created final_verified snapshot:", snapshot.id)

        return jsonify({
            "ok": True,
            "logged": True,
            "snapshot_id": snapshot.id,
            "snapshot_type": snapshot.snapshot_type,
            "study_session_id": study_session.id,
            "flowchart_id": r.flowchart_id,
            "export_type": export_type,
        }), 200

    except Exception as e:
        print("Error in POST /flowcharts/<flowchart_id>/finalize-export:", traceback.format_exc())
        db.session.rollback()
        return error(500, str(e))
    """
    Create a final_verified artifact snapshot when a study participant exports.
    This should be a best-effort study logging endpoint and should not modify
    the underlying flowchart itself.
    """


@api_bp.route("/research-events", methods=["POST"])
@require_auth
def log_research_event_route():
    try:
        data = request.get_json(silent=True) or {}

        event_type = data.get("event_type")
        if not event_type:
            return error(400, "Missing required field: event_type")

        event_category = EVENT_TYPES.get(event_type)
        if not event_category:
            return error(400, f"Unknown event_type: {event_type}")

        study_account = get_active_study_account(g.user_id)
        if not study_account:
            return jsonify({"ok": True, "logged": False, "reason": "no_active_study_account"}), 200

        study_session = get_or_create_active_study_session(study_account, g.user_id)

        event = create_research_event(
            study_session_id=study_session.id,
            flowchart_id=data.get("flowchart_id"),
            artifact_snapshot_id=data.get("artifact_snapshot_id"),
            event_type=event_type,
            event_category=event_category,
            editor_mode=data.get("editor_mode"),
            representation_type=data.get("representation_type"),
            success=data.get("success"),
            error_code=data.get("error_code"),
            error_message=data.get("error_message"),
            event_data=data.get("event_data"),
        )

        touch_study_session(study_session)

        return jsonify({"ok": True, "logged": True, "research_event_id": event.id}), 201

    except Exception as e:
        print("Error in POST /research-events:", traceback.format_exc())
        db.session.rollback()
        return error(500, str(e))
# -------------------------
# Mermaid export helper (kept because /upload uses it)
# -------------------------
def json_to_mermaid(json_data):
    graph_direction = json_data.get('graph', 'TD')
    nodes = json_data['nodes']
    edges = json_data['edges']

    shape_mapping = {
        "circle": "(($label$))",
        "rectangle": "[$label$]",
        "stadium": "([$label$])",
        "diamond": "{$label$}",
        "hexagon": "{{$label$}}",
        "parallelogram": "[/$label$/]",
        "cylinder": "[($label$)]",
        "unknown": "[$label$]"
    }

    def format_label(label):
        return f'"{str(label or "").replace("\n", "<br>")}"'

    mermaid_nodes = [
        f"{node['id']}{shape_mapping.get(node['shape'], '[$label$]').replace('$label$', format_label(node['label']))}"
        for node in nodes
    ]
    mermaid_edges = [
        f"{edge['source']} -->|{format_label(edge['label'])}| {edge['destination']}" if edge['label'] else f"{edge['source']} -->| | {edge['destination']}"
        for edge in edges
    ]
    return f"flowchart {graph_direction}\n" + "\n".join(mermaid_nodes + mermaid_edges)

def generate_flowchart_description(flowchart_data):
    descriptions = "Nodes:\n"
    
    # Map of node ids to labels for easier edge referencing
    node_map = {node['id']: node['label'] for node in flowchart_data['nodes']}
    
    # Create node descriptions
    for i, node in enumerate(flowchart_data['nodes'], start=1):
        descriptions += f'Node {i}: "{node["label"]}" ({node["shape"]})\n'
    
    descriptions += "\nEdges:\n"
    
    # Create edge descriptions
    for edge in flowchart_data['edges']:
        source_label = node_map[edge['source']]
        destination_label = node_map[edge['destination']]
        edge_label = edge.get('label', '')
        if edge_label:
            descriptions += f'From "{source_label}" ({edge_label}) to "{destination_label}"\n'
        else:
            descriptions += f'From "{source_label}" to "{destination_label}"\n'
    
    return descriptions

from typing import Any, Dict, Union

# Function to encode the image
def encode_image(image_path):
    with open(image_path, "rb") as image_file:
        return base64.b64encode(image_file.read()).decode("utf-8")   
# new upload svg route 



# Long descriptions are made on the public /ld page, which has no sign-in, so they are stored with a
# fixed placeholder owner. (owner_id is NOT NULL; the old code never set it, so every save was a 500.)
ANONYMOUS_OWNER = "anonymous"
LONGDESC_SLUG_RE = re.compile(r"^[A-Za-z0-9_-]{3,64}$")
LONGDESC_MAX_ALT = 2_000
LONGDESC_MAX_MARKDOWN = 50_000
LONGDESC_MAX_TITLE = 255
LONGDESC_MAX_IMAGE = 5_000_000   # characters of the data: URL, about 3.7 MB of image
LONGDESC_PER_IP_PER_HOUR = 30          # text-only saves, anyone
LONGDESC_IMAGES_PER_USER_PER_HOUR = 20
LONGDESC_MAX_IMAGES_PER_USER = 100     # stored images an account may keep


@api_bp.route('/longdesc', methods=['POST'])
def create_long_description():
    """
    Create a permalink entry for a complex image. Text-only entries are open to anyone (the /ld
    page works without an account), so their size and rate are limited. An entry that includes an
    image is the expensive kind to store, so it needs a signed-in account (Authorization: Bearer
    ...), which also gives it a real owner and a per-account limit.
    Expects JSON:
      {
        "alt_text": "...",
        "long_markdown": "...",
        "title": "..." (optional),
        "image_data_url": "data:image/png;base64,...." (optional),
        "slug": "optional-custom-id"  (3-64 letters, digits, - or _)
      }
    Returns: { "id": "<slug>", ... }
    """
    try:
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return jsonify({'error': 'Expected a JSON object'}), 400

        alt_text = data.get('alt_text')
        long_markdown = data.get('long_markdown')
        image_data_url = data.get('image_data_url')
        title = data.get('title')
        slug = data.get('slug') or uuid.uuid4().hex[:12]  # short permalink id
        image_public = data.get('image_public', False)  # private unless the author chooses
        if not isinstance(image_public, bool):
            return jsonify({'error': 'image_public must be true or false'}), 400

        if not alt_text or not long_markdown:
            return jsonify({'error': 'alt_text and long_markdown are required'}), 400

        for name, value, limit in (
            ('alt_text', alt_text, LONGDESC_MAX_ALT),
            ('long_markdown', long_markdown, LONGDESC_MAX_MARKDOWN),
        ):
            if not isinstance(value, str):
                return jsonify({'error': f'{name} must be text'}), 400
            if len(value) > limit:
                return jsonify({'error': f'{name} can be at most {limit} characters'}), 400
        if title is not None and (not isinstance(title, str) or len(title) > LONGDESC_MAX_TITLE):
            return jsonify({'error': f'title must be text of at most {LONGDESC_MAX_TITLE} characters'}), 400
        if image_data_url is not None:
            if not isinstance(image_data_url, str) or not image_data_url.startswith('data:image/'):
                return jsonify({'error': 'image_data_url must be an image data: URL'}), 400
            if len(image_data_url) > LONGDESC_MAX_IMAGE:
                return jsonify({'error': 'The image is too large'}), 400
        if not isinstance(slug, str) or not LONGDESC_SLUG_RE.match(slug):
            return jsonify({'error': 'slug must be 3-64 letters, digits, - or _'}), 400

        owner_id = ANONYMOUS_OWNER
        if image_data_url:
            user_id = optional_user()
            if not user_id:
                return jsonify({'error': 'Sign in to save a long description with an image.'}), 401
            owner_id = user_id
            if not limiter.allow("ld-img:" + user_id, LONGDESC_IMAGES_PER_USER_PER_HOUR):
                return jsonify({'error': 'Too many saves. Please wait a while and try again.'}), 429
            kept = (
                LongDescription.query.filter_by(owner_id=user_id)
                .filter(db.or_(LongDescription.image_id.isnot(None), LongDescription.image_data_url.isnot(None)))
                .count()
            )
            if kept >= LONGDESC_MAX_IMAGES_PER_USER:
                return jsonify({'error': f'You can keep up to {LONGDESC_MAX_IMAGES_PER_USER} long descriptions with images.'}), 409
        elif not limiter.allow("ld:" + client_ip(), LONGDESC_PER_IP_PER_HOUR):
            return jsonify({'error': 'Too many saves. Please wait a while and try again.'}), 429

        # Ensure slug is unique
        existing = LongDescription.query.filter_by(slug=slug).first()
        if existing:
            return jsonify({'error': 'Slug already exists, choose a different one'}), 400

        record = LongDescription(
            slug=slug,
            owner_id=owner_id,
            alt_text=alt_text,
            long_markdown=long_markdown,
            title=title,
            image_public=image_public,
        )
        # The image goes to the shared image store, not onto this row. ImageError -> 400 below.
        set_flowchart_image(record, image_data_url)

        db.session.add(record)
        db.session.commit()

        return jsonify({
            'id': record.slug,
            'alt_text': record.alt_text,
            'long_markdown': record.long_markdown,
            'image_data_url': flowchart_image_data_url(record),
            'image_public': bool(record.image_public),
            'title': record.title,
        }), 201

    except ImageError as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 400
    except Exception:
        # Log the detail; do not hand SQL or stack traces back to an anonymous caller.
        print("Error in /longdesc (POST):", traceback.format_exc())
        db.session.rollback()
        return jsonify({'error': 'Internal Server Error'}), 500

@api_bp.route('/longdesc/<slug>', methods=['GET'])
def get_long_description(slug):
    """
    Retrieve a previously saved long description by its permalink slug.
    Returns JSON:
      {
        "id": "<slug>",
        "alt_text": "...",
        "long_markdown": "..."
         "image_data_url": "data:image/png;base64,..."
      }
    """
    try:
        record = LongDescription.query.filter_by(slug=slug).first()
        if not record:
            return jsonify({'error': 'Long description not found'}), 404

        # Visitors see the image only when the author chose to show it; the author always can.
        has_image = bool(record.image_id or record.image_data_url)
        viewer = optional_user()
        is_owner = bool(viewer) and viewer == record.owner_id
        show_image = has_image and (bool(record.image_public) or is_owner)

        return jsonify({
            'id': record.slug,
            'alt_text': record.alt_text,
            'long_markdown': record.long_markdown,
            'image_data_url': flowchart_image_data_url(record) if show_image else None,
            'has_image': has_image,
            'image_public': bool(record.image_public),
            'title': record.title,
        }), 200

    except Exception:
        print("Error in /longdesc/<slug> (GET):", traceback.format_exc())
        return jsonify({'error': 'Internal Server Error'}), 500


@api_bp.route('/longdesc/<slug>/sharing', methods=['PUT'])
@require_auth
def set_long_description_image_sharing(slug):
    """Owner-only. Body: {"image_public": true|false} - whether visitors to the shared page see
    the image."""
    try:
        record = LongDescription.query.filter_by(slug=slug, owner_id=g.user_id).first()
        if not record:
            return jsonify({'error': 'Long description not found'}), 404
        value = (request.get_json(silent=True) or {}).get('image_public')
        if not isinstance(value, bool):
            return jsonify({'error': 'image_public must be true or false'}), 400
        record.image_public = value
        db.session.commit()
        return jsonify({'id': slug, 'image_public': record.image_public}), 200
    except Exception:
        print("Error in /longdesc/<slug>/sharing (PUT):", traceback.format_exc())
        db.session.rollback()
        return jsonify({'error': 'Internal Server Error'}), 500


@api_bp.route('/longdesc/<slug>', methods=['DELETE'])
@require_auth
def delete_long_description(slug):
    """Delete a long description and its image. Only the signed-in owner can; entries saved
    without an account (owner "anonymous") have no owner and cannot be deleted here."""
    try:
        record = LongDescription.query.filter_by(slug=slug, owner_id=g.user_id).first()
        if not record:
            return jsonify({'error': 'Long description not found'}), 404
        set_flowchart_image(record, None)  # removes the stored bytes
        db.session.delete(record)
        db.session.commit()
        return jsonify({'id': slug, 'deleted': True}), 200
    except Exception:
        print("Error in /longdesc/<slug> (DELETE):", traceback.format_exc())
        db.session.rollback()
        return jsonify({'error': 'Internal Server Error'}), 500

