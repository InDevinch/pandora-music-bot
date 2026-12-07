import contextlib
import io
import unittest
from unittest.mock import patch

from pandora.local import main


class LocalLauncherTests(unittest.TestCase):
    def test_new_install_requires_setup_before_start(self):
        with (patch("pandora.local.config_path") as path,
              patch("pandora.local.setup.main") as setup,
              patch("pandora.local.Config.load"),
              patch("pandora.__main__.main") as run,
              contextlib.redirect_stdout(io.StringIO())):
            path.return_value.is_file.return_value = False
            main()
            setup.assert_called_once()
            run.assert_called_once()

    def test_incomplete_setup_never_starts_bot(self):
        with (patch("pandora.local.config_path") as path,
              patch("pandora.local.setup.main"),
              patch("pandora.local.Config.load", side_effect=ValueError("Missing settings")),
              patch("pandora.__main__.main") as run,
              contextlib.redirect_stdout(io.StringIO())):
            path.return_value.is_file.return_value = False
            main()
            run.assert_not_called()

    def test_existing_settings_start_without_reentering_token(self):
        with (patch("pandora.local.config_path") as path,
              patch("pandora.local.setup.main") as setup,
              patch("pandora.local.Config.load"),
              patch("pandora.__main__.main") as run,
              contextlib.redirect_stdout(io.StringIO())):
            path.return_value.is_file.return_value = True
            main()
            setup.assert_not_called()
            run.assert_called_once()
