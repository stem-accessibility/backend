"""Student cloning (/p/<slug>/clone) and private study notes (/p/<slug>/notes).

Runs against a throwaway SQLite file with dev auth; never touches a real database.
    .venv/bin/python -m unittest tests.test_clone_and_notes -v
"""
import os
import tempfile
import unittest
from unittest.mock import patch

_tmp = tempfile.mkdtemp()
os.environ["AUTH_MODE"] = "dev"
os.environ["AUTO_CREATE_TABLES"] = "1"
os.environ["DATABASE_URL"] = f"sqlite:///{_tmp}/test.sqlite"
os.environ["CIRCUITS_RENDER"] = "off"
os.environ.pop("K_SERVICE", None)

from src.app_factory import create_app  # noqa: E402
from tests.circuit_fixtures import half_adder  # noqa: E402

IMG = "data:image/png;base64,iVBORw0KGgo="

CHART_JSON = {
    "dataset": {
        "name": "scores.csv",
        "columns": ["Student", "Score"],
        "rows": [{"Student": "Ada", "Score": 95}, {"Student": "Grace", "Score": 98}],
    },
    "config": {"chartType": "bar", "xField": "Student", "yField": "Score"},
}


class CloneAndNotesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.c = cls.app.test_client()
        assert cls.app.config["SQLALCHEMY_DATABASE_URI"].startswith("sqlite:///")

    def as_user(self, uid: str):
        return patch("src.auth._identify", return_value=(uid, f"{uid}@example.com"))

    def publish_image(self, owner="instructor", **extra):
        body = {
            "flowchart_type": "flowchart",
            "json_data": {
                "nodes": [{"id": "A", "label": "Start", "shape": "rectangle", "coordinates": [[0, 0], [100, 50]]}],
                "edges": [],
            },
            "title": "Binary Search Loop",
            "short_alt": "A loop diagram.",
            "summary": "Detailed description.",
            "sharing": "public",
            "image_data_url": IMG,
            "image_mime": "image/png",
            **extra,
        }
        with self.as_user(owner):
            r = self.c.post("/flowcharts", json=body)
        self.assertEqual(r.status_code, 201, r.get_data(as_text=True))
        return r.get_json()

    # ---------- Cloning ----------

    def test_clone_flowchart_creates_private_copy_with_provenance(self):
        orig = self.publish_image(owner="instructor")
        slug = orig["public_slug"]

        with self.as_user("student-a"):
            r = self.c.post(f"/p/{slug}/clone")
        self.assertEqual(r.status_code, 201, r.get_data(as_text=True))
        clone = r.get_json()

        self.assertNotEqual(clone["flowchart_id"], orig["flowchart_id"])
        self.assertEqual(clone["title"], "Binary Search Loop (Copy)")
        self.assertEqual(clone["flowchart_type"], "flowchart")
        self.assertEqual(clone["sharing"], "private")
        self.assertFalse(clone["is_published"])
        self.assertEqual(clone["cloned_from_id"], orig["flowchart_id"])
        self.assertEqual(clone["cloned_from_slug"], slug)
        # Original image was not shared publicly, so clone must not leak it.
        self.assertFalse(clone["has_image"])

        # Student A owns the clone and can edit it without touching the original.
        with self.as_user("student-a"):
            up = self.c.put(f"/flowcharts/{clone['flowchart_id']}", json={"title": "My Homework Copy"})
        self.assertEqual(up.status_code, 200)
        with self.as_user("instructor"):
            orig_after = self.c.get(f"/get/{orig['flowchart_id']}").get_json()
        self.assertEqual(orig_after["title"], "Binary Search Loop")

    def test_clone_copies_image_only_when_image_public(self):
        orig = self.publish_image(owner="instructor", image_public=True)
        slug = orig["public_slug"]

        with self.as_user("student-a"):
            r = self.c.post(f"/p/{slug}/clone")
            self.assertEqual(r.status_code, 201)
            clone = r.get_json()
            self.assertTrue(clone["has_image"])
            # Clone image starts private (not image_public) and is served to the student.
            self.assertFalse(clone["image_public"])
            img = self.c.get(f"/get/{clone['flowchart_id']}/image")
            self.assertEqual(img.status_code, 200)

    def test_clone_supports_circuit_chart_and_described(self):
        # Circuit
        circuit = self.publish_image(
            owner="instructor",
            flowchart_type="circuit",
            title="Half Adder",
            json_data={"circuit": {"netlist": half_adder().model_dump()}},
        )
        with self.as_user("student-a"):
            rc = self.c.post(f"/p/{circuit['public_slug']}/clone")
        self.assertEqual(rc.status_code, 201, rc.get_data(as_text=True))
        c_clone = rc.get_json()
        self.assertEqual(c_clone["flowchart_type"], "circuit")
        self.assertIn("circuit", c_clone["json_data"])

        # Chart
        chart = self.publish_image(
            owner="instructor",
            flowchart_type="chart",
            title="Quiz Scores",
            json_data=CHART_JSON,
        )
        with self.as_user("student-a"):
            rch = self.c.post(f"/p/{chart['public_slug']}/clone")
        self.assertEqual(rch.status_code, 201, rch.get_data(as_text=True))
        self.assertEqual(rch.get_json()["flowchart_type"], "chart")

        # Described
        desc = self.publish_image(
            owner="instructor",
            flowchart_type="described",
            title="Cell Diagram",
            json_data={},
        )
        with self.as_user("student-a"):
            rd = self.c.post(f"/p/{desc['public_slug']}/clone")
        self.assertEqual(rd.status_code, 201, rd.get_data(as_text=True))
        self.assertEqual(rd.get_json()["flowchart_type"], "described")

    def test_clone_unpublished_returns_404(self):
        priv = self.publish_image(owner="instructor", sharing="private")
        with self.as_user("student-a"):
            r = self.c.post(f"/p/{priv['public_slug'] or 'nonexistent'}/clone")
        self.assertEqual(r.status_code, 404)

    # ---------- Student notes ----------

    def test_student_notes_crud_and_owner_isolation(self):
        orig = self.publish_image(owner="instructor")
        slug = orig["public_slug"]

        # Student A creates a whole-diagram note and an element-anchored note
        with self.as_user("student-a"):
            r1 = self.c.post(f"/p/{slug}/notes", json={"body": "Remember loop invariant"})
            self.assertEqual(r1.status_code, 201, r1.get_data(as_text=True))
            n1 = r1.get_json()
            self.assertIsNone(n1["target_key"])

            r2 = self.c.post(
                f"/p/{slug}/notes",
                json={"body": "Base case starts here", "target_key": "node:A", "target_label": "Start"},
            )
            self.assertEqual(r2.status_code, 201)
            n2 = r2.get_json()
            self.assertEqual(n2["target_key"], "node:A")
            self.assertEqual(n2["target_label"], "Start")

            listed = self.c.get(f"/p/{slug}/notes").get_json()["notes"]
            self.assertEqual([n["note_id"] for n in listed], [n1["note_id"], n2["note_id"]])

        # Student B sees none of Student A's notes and cannot edit or delete them
        with self.as_user("student-b"):
            b_list = self.c.get(f"/p/{slug}/notes").get_json()["notes"]
            self.assertEqual(b_list, [])
            self.assertEqual(
                self.c.put(f"/p/{slug}/notes/{n1['note_id']}", json={"body": "hack"}).status_code,
                404,
            )
            self.assertEqual(
                self.c.delete(f"/p/{slug}/notes/{n1['note_id']}").status_code,
                404,
            )

        # Student A updates and deletes their own notes
        with self.as_user("student-a"):
            upd = self.c.put(f"/p/{slug}/notes/{n1['note_id']}", json={"body": "Updated invariant note"})
            self.assertEqual(upd.status_code, 200)
            self.assertEqual(upd.get_json()["body"], "Updated invariant note")

            dl = self.c.delete(f"/p/{slug}/notes/{n1['note_id']}")
            self.assertEqual(dl.status_code, 200)
            remaining = self.c.get(f"/p/{slug}/notes").get_json()["notes"]
            self.assertEqual([n["note_id"] for n in remaining], [n2["note_id"]])

    def test_notes_are_shared_between_the_original_and_the_students_own_copy(self):
        orig = self.publish_image(owner="instructor")
        slug = orig["public_slug"]
        with self.as_user("student-a"):
            on_original = self.c.post(f"/p/{slug}/notes", json={"body": "Written on the original"}).get_json()
            copy = self.c.post(f"/p/{slug}/clone").get_json()
            cid = copy["flowchart_id"]
            # The copy has no public link: its notes are reached by its id, and include the original's.
            seen = self.c.get(f"/flowcharts/{cid}/notes").get_json()["notes"]
            self.assertEqual([n["body"] for n in seen], ["Written on the original"])
            on_copy = self.c.post(f"/flowcharts/{cid}/notes", json={"body": "Written on the copy"})
            self.assertEqual(on_copy.status_code, 201, on_copy.get_data(as_text=True))
            # ... and the original shows the copy's note.
            both = self.c.get(f"/p/{slug}/notes").get_json()["notes"]
            self.assertEqual([n["body"] for n in both], ["Written on the original", "Written on the copy"])
            # A note can be edited and deleted from either side.
            note_id = on_original["note_id"]
            self.assertEqual(self.c.put(f"/flowcharts/{cid}/notes/{note_id}", json={"body": "Edited on the copy"}).status_code, 200)
            self.assertEqual(self.c.delete(f"/flowcharts/{cid}/notes/{on_copy.get_json()['note_id']}").status_code, 200)
            left = self.c.get(f"/p/{slug}/notes").get_json()["notes"]
            self.assertEqual([n["body"] for n in left], ["Edited on the copy"])
        # Another student sees none of it, and cannot reach the copy's notes.
        with self.as_user("student-b"):
            self.assertEqual(self.c.get(f"/p/{slug}/notes").get_json()["notes"], [])
            self.assertEqual(self.c.get(f"/flowcharts/{cid}/notes").status_code, 404)
            # Their own copy does not share notes with student A's.
            mine = self.c.post(f"/p/{slug}/clone").get_json()["flowchart_id"]
            self.assertEqual(self.c.get(f"/flowcharts/{mine}/notes").get_json()["notes"], [])

    def test_a_figure_page_names_the_shared_deck_it_came_from(self):
        from src.db import db
        from src.models import Flowchart, LectureDeck, LectureDiagram

        orig = self.publish_image(owner="instructor")
        slug = orig["public_slug"]
        with self.app.app_context():
            fc = Flowchart.query.filter_by(public_slug=slug).first()
            self.assertIsNone(self.c.get(f"/p/{slug}").get_json()["deck"])
            deck = LectureDeck(deck_id="deck-1", owner_id="instructor", title="Week 3", is_published=True,
                               visibility="link", public_slug="wk3")
            db.session.add(deck)
            db.session.add(LectureDiagram(diagram_id="dg-1", deck_id="deck-1", page=4, kind="flowchart",
                                          status="confirmed", flowchart_id=fc.flowchart_id, box_json="[0, 0, 1000, 1000]"))
            db.session.commit()
        self.assertEqual(self.c.get(f"/p/{slug}").get_json()["deck"], {"title": "Week 3", "public_slug": "wk3", "page": 4})
        # A deck that is not shared is not named.
        with self.app.app_context():
            d = LectureDeck.query.filter_by(deck_id="deck-1").first()
            d.is_published = False
            db.session.commit()
        self.assertIsNone(self.c.get(f"/p/{slug}").get_json()["deck"])

    def test_the_deck_page_lists_the_students_own_notes_for_its_figures(self):
        from src.db import db
        from src.models import Flowchart, LectureDeck, LectureDiagram

        orig = self.publish_image(owner="instructor")
        slug = orig["public_slug"]
        with self.app.app_context():
            fc = Flowchart.query.filter_by(public_slug=slug).first()
            db.session.add(LectureDeck(deck_id="deck-2", owner_id=fc.owner_id, title="Week 4", is_published=True,
                                       visibility="link", public_slug="wk4"))
            db.session.add(LectureDiagram(diagram_id="dg-2", deck_id="deck-2", page=2, kind="flowchart",
                                          status="confirmed", flowchart_id=fc.flowchart_id, box_json="[0, 0, 1000, 1000]"))
            db.session.commit()
        with self.as_user("student-a"):
            self.c.post(f"/p/{slug}/notes", json={"body": "On the figure"})
            copy = self.c.post(f"/p/{slug}/clone").get_json()["flowchart_id"]
            self.c.post(f"/flowcharts/{copy}/notes", json={"body": "On my copy"})
            got = self.c.get("/d/wk4/notes").get_json()["notes"]
            self.assertEqual([(n["body"], n["public_slug"]) for n in got], [("On the figure", slug), ("On my copy", slug)])
        with self.as_user("student-b"):
            self.assertEqual(self.c.get("/d/wk4/notes").get_json()["notes"], [])
        with self.as_user("student-a"):
            self.assertEqual(self.c.get("/d/nope/notes").status_code, 404)

    def test_student_preferences_have_defaults_are_checked_and_belong_to_one_account(self):
        with self.as_user("student-a"):
            got = self.c.get("/me/preferences").get_json()["preferences"]
            self.assertEqual(got["layout"]["original_first"], False)
            self.assertEqual(got["downloads"]["bundle_format"], "md")
            self.assertEqual(got["downloads"]["include_notes"], True)
            put = self.c.put("/me/preferences", json={"preferences": {
                "layout": {"original_first": True, "show_alt_text": False},
                "audio": {"prominent_button": True, "rate": 1.25},
                "default_view": "navigable",
                "downloads": {"bundle_format": "tex", "include_notes": False},
                "nonsense": {"x": 1},
            }})
            self.assertEqual(put.status_code, 200, put.get_data(as_text=True))
            p = self.c.get("/me/preferences").get_json()["preferences"]
            self.assertEqual(p["layout"], {"original_first": True, "show_alt_text": False, "long_description": "expanded"})
            self.assertEqual(p["audio"], {"prominent_button": True, "rate": 1.25})
            self.assertEqual(p["default_view"], "navigable")
            self.assertEqual(p["downloads"]["bundle_format"], "tex")
            self.assertEqual(p["downloads"]["include_notes"], False)
            self.assertEqual(p["downloads"]["figure_format"], "txt")  # kept at its default
            self.assertNotIn("nonsense", p)
            for bad in ({"layout": {"original_first": "yes"}}, {"audio": {"rate": 9}}, {"default_view": "x"},
                        {"downloads": {"bundle_format": "pdf"}}):
                r = self.c.put("/me/preferences", json={"preferences": bad})
                self.assertEqual(r.status_code, 400, bad)
                self.assertTrue(r.get_json()["error"])
            # The refused ones changed nothing.
            self.assertEqual(self.c.get("/me/preferences").get_json()["preferences"], p)
        with self.as_user("student-b"):
            self.assertEqual(self.c.get("/me/preferences").get_json()["preferences"]["layout"]["original_first"], False)

    def test_student_note_rejects_empty_body(self):
        orig = self.publish_image(owner="instructor")
        slug = orig["public_slug"]
        with self.as_user("student-a"):
            r = self.c.post(f"/p/{slug}/notes", json={"body": "   "})
        self.assertEqual(r.status_code, 400)

    def test_public_circuit_preview_builds_views_without_saving(self):
        from src.models import Flowchart

        with self.app.app_context():
            before = Flowchart.query.count()

        r = self.c.post(
            "/circuits/preview-public",
            json={"json_data": {"circuit": {"netlist": half_adder().model_dump()}}},
        )
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        body = r.get_json()
        self.assertIn("circuit", body["json_data"])
        self.assertIn("truth_table", body["json_data"]["circuit"]["logic"])

        with self.app.app_context():
            after = Flowchart.query.count()
        self.assertEqual(after, before)

    def test_clone_enforces_hourly_quota(self):
        from src.guest import limiter

        orig = self.publish_image(owner="instructor")
        slug = orig["public_slug"]
        limiter.reset()
        with patch.dict(os.environ, {"CLONES_PER_HOUR": "2"}):
            with self.as_user("quota-student"):
                self.assertEqual(self.c.post(f"/p/{slug}/clone").status_code, 201)
                self.assertEqual(self.c.post(f"/p/{slug}/clone").status_code, 201)
                r3 = self.c.post(f"/p/{slug}/clone")
                self.assertEqual(r3.status_code, 429)
                self.assertIn("copies", r3.get_json()["error"].lower())
        limiter.reset()

    # ---------- Hybrid Q&A ----------

    def test_qa_answers_chart_and_circuit_questions_deterministically(self):
        chart = self.publish_image(
            owner="instructor",
            flowchart_type="chart",
            title="Quiz Scores",
            json_data=CHART_JSON,
        )
        with self.as_user("student-a"):
            r = self.c.post(f"/p/{chart['public_slug']}/ask", json={"question": "What is the maximum and average score?"})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        ans = r.get_json()
        self.assertEqual(ans["source"], "local")
        self.assertIn("98", ans["answer"])
        self.assertIn("Grace", ans["answer"])
        self.assertIn("96.5", ans["answer"])

        circuit = self.publish_image(
            owner="instructor",
            flowchart_type="circuit",
            title="Half Adder",
            json_data={"circuit": {"netlist": half_adder().model_dump()}},
        )
        with self.as_user("student-a"):
            r2 = self.c.post(f"/p/{circuit['public_slug']}/ask", json={"question": "What are the outputs when A=1, B=1?"})
        self.assertEqual(r2.status_code, 200, r2.get_data(as_text=True))
        ans2 = r2.get_json()
        self.assertEqual(ans2["source"], "local")
        self.assertIn("S=0", ans2["answer"])
        self.assertIn("C=1", ans2["answer"])

    def test_qa_falls_back_to_llm_and_enforces_quota(self):
        orig = self.publish_image(owner="instructor")
        slug = orig["public_slug"]
        with patch("src.llm.is_configured", return_value=True), \
             patch("src.llm.complete", return_value="This diagram represents a simple loop.") as mock_complete, \
             patch.dict(os.environ, {"QA_AI_CALLS_PER_HOUR": "1"}):
            with self.as_user("qa-quota-student"):
                r1 = self.c.post(f"/p/{slug}/ask", json={"question": "Why is this algorithm useful?"})
                self.assertEqual(r1.status_code, 200, r1.get_data(as_text=True))
                self.assertEqual(r1.get_json()["source"], "ai")
                self.assertEqual(mock_complete.call_count, 1)

                r2 = self.c.post(f"/p/{slug}/ask", json={"question": "Explain it another way."})
                self.assertEqual(r2.status_code, 429)

    def test_qa_rejects_empty_question(self):
        orig = self.publish_image(owner="instructor")
        with self.as_user("student-a"):
            r = self.c.post(f"/p/{orig['public_slug']}/ask", json={"question": "   "})
        self.assertEqual(r.status_code, 400)


if __name__ == "__main__":
    unittest.main()
