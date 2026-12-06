import unittest
from unittest.mock import patch
from types import SimpleNamespace
import bot

class BotTests(unittest.TestCase):
    def test_track(self):
        track = "https://open.spotify.com/track/0123456789ABCDEFGHIJKL"
        self.assertEqual(bot.track_url(track + "?si=abc"), track)
        self.assertEqual(bot.track_url(track.replace("/track/", "/intl-sv/track/")), track)

    def test_invalid(self):
        self.assertIsNone(bot.track_url("https://open.spotify.com/album/0123456789ABCDEFGHIJKL"))
        self.assertIsNone(bot.track_url("https://example.com/track/0123456789ABCDEFGHIJKL"))

    def test_owner(self):
        update = SimpleNamespace(effective_user=SimpleNamespace(id=123),
                                 effective_chat=SimpleNamespace(type="private"))
        with patch.object(bot, "OWNER_ID", 123):
            self.assertTrue(bot.is_owner(update))
        with patch.object(bot, "OWNER_ID", 0):
            self.assertFalse(bot.is_owner(update))

if __name__ == "__main__":
    unittest.main()
