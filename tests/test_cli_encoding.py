"""Exercise the CLI entry points with Windows-style redirected streams."""
import io
import runpy
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch


class TestCliEncoding(unittest.TestCase):
    def setUp(self):
        self.out = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
        self.err = io.TextIOWrapper(io.BytesIO(), encoding="cp1252", errors="backslashreplace")
        self.addCleanup(self.out.close)
        self.addCleanup(self.err.close)

    def run_script(self, name, *args):
        path = Path(__file__).parent.parent / "scripts" / name
        with patch.object(sys, "argv", [str(path), *args]):
            with redirect_stdout(self.out), redirect_stderr(self.err):
                runpy.run_path(str(path), run_name="__main__")

    def test_name_and_explanation(self):
        nameset = {"format": "{firstName}", "firstNames": [{"name": "Aệ"}]}
        with patch("lib.discover_data", return_value={"test:☆": nameset}):
            self.run_script("namegen.py", "full", "--nameset", "test:☆", "--explain")
        self.out.flush()
        self.err.flush()
        self.assertEqual(self.out.buffer.getvalue().decode("utf-8").strip(), "Aệ")
        self.assertIn("test:☆", self.err.buffer.getvalue().decode("utf-8"))
        self.assertEqual(self.err.errors, "backslashreplace")

    def test_standalone_oracle_error(self):
        with self.assertRaises(SystemExit) as exit_:
            self.run_script("oracle.py", "☆")
        self.assertEqual(exit_.exception.code, 1)
        self.out.flush()
        self.assertIn("Unknown command '☆'", self.out.buffer.getvalue().decode("utf-8"))
