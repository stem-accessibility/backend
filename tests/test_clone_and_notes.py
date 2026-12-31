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
