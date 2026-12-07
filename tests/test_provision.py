import unittest

from pandora.provision import owner_from_updates


class PairingTests(unittest.TestCase):
    def message(self, text, ident=42, kind="private"):
        return {"message": {"text": text, "chat": {"id": ident, "type": kind},
                            "from": {"id": ident, "is_bot": False}}}

    def test_owner_requires_exact_one_time_command_in_private_chat(self):
        self.assertIsNone(owner_from_updates([self.message("/start")], "nonce"))
        self.assertIsNone(owner_from_updates([self.message("/start wrong")], "nonce"))
        self.assertIsNone(owner_from_updates([self.message("/start nonce", kind="group")], "nonce"))
        self.assertEqual(owner_from_updates([self.message("/start nonce")], "nonce"), 42)
