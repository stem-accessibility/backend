"""The one-time copy of charts and long descriptions into STEM image rows (legacy_migration.py).

Runs against a throwaway SQLite file; never touches a real database.
    .venv/bin/python -m unittest tests.test_legacy_migration -v
"""
import base64
import json
import os
import tempfile
import unittest
from datetime import datetime

_tmp = tempfile.mkdtemp()
os.environ["AUTH_MODE"] = "dev"
os.environ["AUTO_CREATE_TABLES"] = "1"
os.environ["DATABASE_URL"] = f"sqlite:///{_tmp}/test.sqlite"
os.environ.pop("K_SERVICE", None)

from backend.app_factory import create_app  # noqa: E402
from backend.db import db  # noqa: E402
from backend.image_store import get_store  # noqa: E402
from backend.legacy_migration import (  # noqa: E402
    chart_row_id, long_description_row_id, migrate_legacy, report_lines,
)
from backend.models import Chart, Flowchart, LongDescription, StemImage  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 40
DATA_URL = "data:image/png;base64," + base64.b64encode(PNG).decode()
DATASET = {"name": "m.csv", "columns": ["month", "t"], "rows": [{"month": "Jan", "t": 3}, {"month": "Feb", "t": 5}]}
CONFIG = {"preset": "bar", "valueColumn": "t", "categoryColumn": "month"}


def chart(chart_id, slug=None, published=True, visibility="private", dataset=None, config=None, **kw):
    return Chart(
        chart_id=chart_id, owner_id="user-1", title="Rain", dataset_json=json.dumps(dataset or DATASET),
        config_json=json.dumps(config or CONFIG), spec_json=None, is_published=published,
        visibility=visibility, public_slug=slug, published_at=datetime(2026, 1, 2) if published else None, **kw,
    )


class MigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.c = cls.app.test_client()
        assert cls.app.config["SQLALCHEMY_DATABASE_URI"].startswith("sqlite:///")

    def setUp(self):
        self.ctx = self.app.app_context()
        self.ctx.push()
        for model in (Chart, LongDescription, Flowchart, StemImage):
            model.query.delete()
        db.session.commit()

    def tearDown(self):
        db.session.rollback()
        self.ctx.pop()

    def run_migration(self, dry_run=False):
        by_kind = {r["kind"]: r for r in migrate_legacy(dry_run=dry_run)}
        return by_kind["chart"], by_kind["long description"]

    def test_a_chart_becomes_a_chart_row_with_its_link_and_sharing(self):
        db.session.add(chart("c-1", slug="abc123def456", visibility="public"))
        db.session.commit()
        c, _ = self.run_migration()
        self.assertEqual((c["seen"], c["migrated"], c["public"]), (1, 1, 1))
        row = Flowchart.query.filter_by(public_slug="abc123def456").one()
        self.assertEqual(row.flowchart_id, chart_row_id("c-1"))
        self.assertEqual((row.flowchart_type, row.owner_id, row.title), ("chart", "user-1", "Rain"))
        self.assertEqual((row.is_published, row.visibility), (True, "public"))
        data = json.loads(row.json_data)
        self.assertEqual(data["dataset"]["columns"], ["month", "t"])
        self.assertEqual(data["config"]["valueColumn"], "t")
        page = self.c.get("/p/abc123def456")
        self.assertEqual(page.status_code, 200, page.get_data(as_text=True))
        self.assertEqual(page.get_json()["flowchart_type"], "chart")

    def test_sharing_is_never_widened(self):
        db.session.add(chart("c-priv", slug=None, published=False))
        db.session.add(chart("c-link", slug="linkonly0001", published=True, visibility="private"))
        db.session.commit()
        c, _ = self.run_migration()
        self.assertEqual(c["public"], 0)
        priv = Flowchart.query.filter_by(flowchart_id=chart_row_id("c-priv")).one()
        self.assertEqual((priv.is_published, priv.visibility, priv.public_slug), (False, "private", None))
        link = Flowchart.query.filter_by(flowchart_id=chart_row_id("c-link")).one()
        self.assertEqual((link.is_published, link.visibility), (True, "private"))

    def test_a_long_description_becomes_a_described_row_with_its_own_copy_of_the_image(self):
        image_id = get_store().put("anonymous", PNG, "image/png")
        db.session.add(LongDescription(
            slug="my-fig_1", owner_id="anonymous", title="Fig", alt_text="A bar chart.",
            long_markdown="# Fig\n\nBars.", image_id=image_id, image_public=True, created_at=datetime(2026, 3, 4),
        ))
        db.session.commit()
        _, ld = self.run_migration()
        self.assertEqual(ld["migrated"], 1)
        row = Flowchart.query.filter_by(public_slug="my-fig_1").one()
        self.assertEqual(row.flowchart_id, long_description_row_id("my-fig_1"))
        self.assertEqual((row.flowchart_type, row.owner_id, row.json_data), ("described", "anonymous", "{}"))
        self.assertEqual((row.short_alt, row.summary, row.title), ("A bar chart.", "# Fig\n\nBars.", "Fig"))
        self.assertEqual((row.is_published, row.visibility, row.image_public), (True, "private", True))
        self.assertNotEqual(row.image_id, image_id)  # its own copy
        self.assertEqual(get_store().get(row.image_id), (PNG, "image/png"))
        self.assertEqual(get_store().get(image_id), (PNG, "image/png"))  # the old one is untouched
        self.assertEqual(self.c.get("/p/my-fig_1").status_code, 200)

    def test_an_inline_legacy_picture_is_copied_too(self):
        db.session.add(LongDescription(slug="inline-1", owner_id="anonymous", alt_text="a", long_markdown="b",
                                       image_data_url=DATA_URL))
        db.session.commit()
        self.run_migration()
        row = Flowchart.query.filter_by(public_slug="inline-1").one()
        self.assertEqual(get_store().get(row.image_id), (PNG, "image/png"))

    def test_a_dry_run_changes_nothing_and_counts_what_would_happen(self):
        db.session.add(chart("c-1", slug="dryrun000001"))
        db.session.add(LongDescription(slug="dry-ld", owner_id="anonymous", alt_text="a", long_markdown="b"))
        db.session.commit()
        c, ld = self.run_migration(dry_run=True)
        self.assertEqual((c["migrated"], ld["migrated"]), (1, 1))
        self.assertEqual(Flowchart.query.count(), 0)
        self.assertTrue(any("would copy" in line for line in report_lines([c, ld], True)))

    def test_running_it_again_copies_nothing_twice_and_picks_up_new_rows(self):
        db.session.add(chart("c-1", slug="again0000001"))
        db.session.commit()
        self.run_migration()
        c, _ = self.run_migration()
        self.assertEqual((c["migrated"], c["already"]), (0, 1))
        self.assertEqual(Flowchart.query.count(), 1)
        db.session.add(chart("c-2", slug="again0000002"))
        db.session.commit()
        c, _ = self.run_migration()
        self.assertEqual((c["migrated"], c["already"]), (1, 1))
        self.assertEqual(Flowchart.query.count(), 2)

    def test_a_link_already_used_by_another_image_is_reported_not_copied(self):
        db.session.add(Flowchart(flowchart_id="f-1", owner_id="u", json_data="{}", public_slug="taken-link",
                                 flowchart_type="flowchart"))
        db.session.add(LongDescription(slug="taken-link", owner_id="anonymous", alt_text="a", long_markdown="b"))
        db.session.add(chart("c-1", slug="taken-link"))
        db.session.commit()
        c, ld = self.run_migration()
        self.assertEqual((c["migrated"], len(c["slug_clash"])), (0, 1))
        self.assertEqual((ld["migrated"], len(ld["slug_clash"])), (0, 1))
        self.assertEqual(Flowchart.query.count(), 1)

    def test_a_chart_that_fails_validation_is_reported_and_left_alone(self):
        db.session.add(chart("c-bad", slug="bad000000001", dataset={"columns": [], "rows": []}))
        db.session.add(chart("c-ok", slug="ok0000000001"))
        db.session.commit()
        c, _ = self.run_migration()
        self.assertEqual((c["migrated"], len(c["invalid"])), (1, 1))
        self.assertIn("c-bad", c["invalid"][0])
        self.assertIsNone(Flowchart.query.filter_by(public_slug="bad000000001").first())

    def test_the_old_rows_are_not_changed(self):
        db.session.add(chart("c-1", slug="keep00000001"))
        db.session.add(LongDescription(slug="keep-ld", owner_id="anonymous", alt_text="a", long_markdown="b"))
        db.session.commit()
        self.run_migration()
        self.assertEqual(Chart.query.count(), 1)
        self.assertEqual(LongDescription.query.count(), 1)
        self.assertEqual(Chart.query.one().public_slug, "keep00000001")

    def test_the_command_is_registered_and_prints_a_report(self):
        db.session.add(chart("c-1", slug="cli000000001"))
        db.session.commit()
        runner = self.app.test_cli_runner()
        out = runner.invoke(args=["migrate-to-stem-images", "--dry-run"])
        self.assertEqual(out.exit_code, 0, out.output)
        self.assertIn("would copy 1", out.output)
        self.assertEqual(Flowchart.query.count(), 0)


if __name__ == "__main__":
    unittest.main()
