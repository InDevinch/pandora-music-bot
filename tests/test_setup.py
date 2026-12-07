import contextlib
import getpass
import io
import tempfile
import unittest
import warnings
from pathlib import Path
from unittest.mock import patch

from pandora.setup import main, read_secret


class SecretInputTests(unittest.TestCase):
    def test_terminal_without_hidden_input_is_rejected_before_fallback(self):
        def unsupported(*args):
            warnings.warn("cannot hide input", getpass.GetPassWarning)
            self.fail("must not fall back to visible input")
        with patch("getpass.getpass", side_effect=unsupported), contextlib.redirect_stdout(io.StringIO()):
            self.assertIsNone(read_secret("Key: "))

    def test_recognition_key_is_saved_without_changing_bot_credentials_or_printing_it(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "config.env"
            original = "BOT_TOKEN=placeholder\nOWNER_ID=42\nCHANNEL_ID=-10012345\n"
            target.write_text(original, encoding="utf-8")
            output = io.StringIO()
            with (patch("sys.argv", ["setup", "--recognition"]),
                  patch("pandora.setup.config_path", return_value=target),
                  patch("getpass.getpass", return_value="recognition-test-only"),
                  contextlib.redirect_stdout(output)):
                main()
            saved = target.read_text(encoding="utf-8")
            self.assertTrue(saved.startswith(original))
            self.assertIn("AUDD_API_TOKEN='recognition-test-only'", saved)
            self.assertNotIn("recognition-test-only", output.getvalue())
