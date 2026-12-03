"""The optional TeX preview: what reaches the page when compiling fails, and what TeX can see.

No TeX engine is needed: subprocess.run is replaced, so these run anywhere.
    .venv/bin/python -m unittest tests.test_circuit_render -v
"""
import subprocess
import unittest
from unittest import mock

from backend.circuits import render


def _completed(returncode=1, stdout="", stderr=""):
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


class RenderErrorTests(unittest.TestCase):
    def setUp(self):
        engine = mock.patch.object(render, "find_engine", return_value="pdflatex")
        engine.start()
        self.addCleanup(engine.stop)

    def test_a_failed_compile_keeps_the_tex_log_in_the_server_log(self):
        tex_log = "! LaTeX Error: File `secret.sty' not found.\nl.3 /home/app/.config/private"
        with mock.patch.object(render.subprocess, "run", return_value=_completed(1, tex_log)), \
                self.assertLogs("backend.circuits.render", level="WARNING") as logs:
            result = render.render_document("\\documentclass{standalone}")
        self.assertFalse(result.available)
        self.assertEqual(result.error, "The preview could not be compiled. The CircuiTikZ source is still available.")
        self.assertIn("secret.sty", "\n".join(logs.output))

    def test_a_timeout_says_so_in_plain_words(self):
        with mock.patch.object(render.subprocess, "run", side_effect=subprocess.TimeoutExpired("pdflatex", 90)):
            result = render.render_document("\\documentclass{standalone}")
        self.assertEqual(result.error, "The preview took too long to compile.")


if __name__ == "__main__":
    unittest.main()
