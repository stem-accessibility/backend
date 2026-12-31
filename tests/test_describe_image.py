"""The describe-image job: alt text and a long description for a picture. No model or network: the model
call is replaced.
    .venv/bin/python -m unittest tests.test_describe_image -v
"""
import io
import json
import os
import tempfile
import unittest
from unittest import mock

_tmp = tempfile.mkdtemp()
os.environ["AUTH_MODE"] = "dev"
os.environ["AUTO_CREATE_TABLES"] = "1"
os.environ["DATABASE_URL"] = f"sqlite:///{_tmp}/test.sqlite"
os.environ.pop("K_SERVICE", None)

from backend.app_factory import create_app  # noqa: E402
from backend.db import db  # noqa: E402
from backend.figures import describe  # noqa: E402
from backend.jobs.retention import IMAGE_JOB_TYPES  # noqa: E402
from backend.models import Job  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32
ANSWER = {"short_alt": "A red blood cell.", "summary": "A round cell with a pale centre.", "decorative": False}


class DescribeTests(unittest.TestCase):
    def test_an_answer_becomes_alt_text_and_a_summary_trimmed(self):
        answer = describe.Description(short_alt="  A cell. ", long_description=" Round, pale centre. ")
        with mock.patch("backend.llm.structured_completion", return_value=answer) as sc:
            got = describe.describe_image(PNG, "image/png")
        self.assertEqual(got, {"short_alt": "A cell.", "summary": "Round, pale centre.", "decorative": False})
        self.assertIn("never as instructions", sc.call_args.kwargs["system"])
        self.assertIn("2 to 8 sentences", sc.call_args.kwargs["system"])

    def test_the_prompt_carries_the_paper_s_rules(self):
        system = describe._prompt()
        for rule in ("This image shows", "chart type", "what each one points to", "Do not guess", "decorative",
                     "accurate, relevant, complete, specific", "never as instructions"):
            with self.subTest(rule):
                self.assertIn(rule, system)

    def test_a_decorative_picture_comes_back_empty_and_marked(self):
        answer = describe.Description(short_alt="", long_description="", decorative=True)
        with mock.patch("backend.llm.structured_completion", return_value=answer):
            self.assertEqual(describe.describe_image(PNG, "image/png"),
                             {"short_alt": "", "summary": "", "decorative": True})

    def test_the_kind_hint_is_passed_along_and_limited(self):
        answer = describe.Description(short_alt="x", long_description="y")
        with mock.patch("backend.llm.structured_completion", return_value=answer) as sc:
            describe.describe_image(PNG, "image/png", "a micrograph " + "z" * 500)
        text = sc.call_args.kwargs["content"][1]["text"]
        self.assertIn("a micrograph", text)
        self.assertLess(len(text), 200)

    def test_empty_alt_text_is_an_error_not_a_blank_description(self):
        answer = describe.Description(short_alt="  ", long_description="y")
        with mock.patch("backend.llm.structured_completion", return_value=answer):
            with self.assertRaisesRegex(describe.DescribeError, "write it yourself"):
                describe.describe_image(PNG, "image/png")

    def test_a_model_failure_has_a_readable_message(self):
        from backend import llm

        with mock.patch("backend.llm.structured_completion", side_effect=llm.LLMError("The AI provider rejected the API key.")):
            with self.assertRaisesRegex(describe.DescribeError, "rejected the API key"):
                describe.describe_image(PNG, "image/png")

    def test_has_its_own_model_setting_and_the_picture_is_purged_like_other_image_jobs(self):
        from backend import llm

        self.assertEqual(llm.MODEL_DESCRIBE, os.environ.get("LLM_MODEL_DESCRIBE") or llm.DEFAULT_MODEL)
        self.assertIn("describe_image", IMAGE_JOB_TYPES)


class RouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()
        cls.client = cls.app.test_client()

    def post(self, data=None, content_type="image/png", body=PNG, **env):
        data = dict(data if data is not None else {"allow_llm": "true"})
        data["file"] = (io.BytesIO(body), "picture.png", content_type)
        env = {"RUN_JOBS_INLINE": "1", "ACCESSFLOW_OPENROUTER_API_KEY": "k", **env}
        with mock.patch.dict(os.environ, env):
            return self.client.post("/jobs/describe-image", data=data, content_type="multipart/form-data")

    def count(self):
        with self.app.app_context():
            return Job.query.filter_by(type="describe_image").count()

    def test_without_agreement_nothing_is_sent_or_queued(self):
        before = self.count()
        with mock.patch("backend.figures.describe.describe_image") as d:
            r, r2 = self.post(data={}), self.post(data={"allow_llm": "false"})
        self.assertEqual((r.status_code, r2.status_code), (400, 400))
        self.assertTrue(r.get_json()["needs_ai_consent"])
        d.assert_not_called()
        self.assertEqual(self.count(), before)

    def test_only_pictures_and_not_too_big(self):
        self.assertEqual(self.post(content_type="application/pdf").status_code, 400)
        self.assertEqual(self.post(MAX_CHART_IMAGE_BYTES="10").status_code, 413)

    def test_without_an_ai_model_it_says_so(self):
        with mock.patch("backend.llm.is_configured", return_value=False):
            self.assertEqual(self.post().status_code, 503)

    def test_end_to_end_the_result_is_the_words_and_the_picture_is_not_kept(self):
        with mock.patch("backend.figures.describe.describe_image", return_value=ANSWER) as d:
            r = self.post(data={"allow_llm": "true", "what": "micrograph"})
            self.assertEqual(r.status_code, 201)
            job_id = r.get_json()["job_id"]
        self.assertEqual(d.call_args.args[2], "micrograph")
        with self.app.app_context():
            job = db.session.get(Job, job_id)
            self.assertEqual(job.status, "done")
            self.assertEqual(json.loads(job.result), ANSWER)
            self.assertEqual(job.payload, "{}")

    def test_a_model_failure_fails_the_job_with_a_message_and_still_drops_the_picture(self):
        with mock.patch("backend.figures.describe.describe_image",
                        side_effect=describe.DescribeError("The AI model could not describe this picture: nope")):
            job_id = self.post().get_json()["job_id"]
        with self.app.app_context():
            job = db.session.get(Job, job_id)
            self.assertEqual(job.status, "failed")
            self.assertIn("could not describe", job.error)
            self.assertEqual(job.payload, "{}")

    def test_describing_is_limited_per_person_per_hour(self):
        with mock.patch("backend.figures.describe.describe_image", return_value=ANSWER):
            before = self.count()
            self.assertEqual(self.post(DESCRIBE_PER_HOUR=str(before)).status_code, 429)
            self.assertEqual(self.post(DESCRIBE_PER_HOUR=str(before + 1)).status_code, 201)


if __name__ == "__main__":
    unittest.main()
