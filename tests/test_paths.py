import os
import unittest
from pathlib import Path
from unittest.mock import patch

from pandora.paths import config_path, private_directory


class PrivatePathTests(unittest.TestCase):
    def setUp(self):
        home = patch("pathlib.Path.home", return_value=Path("test-private-home"))
        home.start()
        self.addCleanup(home.stop)

    def test_explicit_config_path_wins(self):
        with patch.dict(os.environ, {"PANDORA_ENV_FILE": "private/config.env"}):
            self.assertEqual(config_path(), Path("private/config.env"))

    def test_new_install_uses_private_directory_without_reading_env_in_parent(self):
        with patch.dict(os.environ, {}, clear=True), patch("pathlib.Path.is_file", return_value=False):
            self.assertEqual(config_path(), private_directory() / "config.env")

    def test_legacy_local_env_is_supported(self):
        with patch.dict(os.environ, {}, clear=True), patch("pathlib.Path.is_file", side_effect=[False, True]):
            self.assertEqual(config_path(), Path(".env"))

    def test_private_config_takes_precedence_over_legacy_file(self):
        with patch.dict(os.environ, {}, clear=True), patch("pathlib.Path.is_file", return_value=True):
            self.assertEqual(config_path(), private_directory() / "config.env")
