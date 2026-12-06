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

    def test_open_license(self):
        self.assertTrue(bot.open_license("https://creativecommons.org/licenses/by/4.0/"))
        self.assertTrue(bot.open_license("https://creativecommons.org/publicdomain/zero/1.0/"))
        self.assertFalse(bot.open_license(None))
        self.assertFalse(bot.open_license("https://creativecommons.org.evil.example/licenses/by/4.0/"))
        self.assertFalse(bot.open_license("https://example.com/free"))

    def test_exact_matching(self):
        self.assertTrue(bot.matching(["Other", " Example Artist "], "example artist"))
        self.assertFalse(bot.matching("Example Artist tribute", "Example Artist"))

    def test_provider_error(self):
        self.assertEqual(bot.classify_download_error("AudioProviderError"), "AUDIO_PROVIDER")
        self.assertEqual(bot.classify_download_error("HTTP Error 403"), "SOURCE_ACCESS_DENIED")

    def test_audius_matches(self):
        tracks = [
            {"title":"Analog Decay", "user":{"name":"Cast Heal"}, "permalink":"/castheal/analog-decay", "downloadable":True},
            {"title":"Analog Decay", "user":{"name":"Another Artist"}, "permalink":"/other/analog-decay", "downloadable":True},
            {"title":"Analog Decay", "user":{"name":"Cast Heal"}, "permalink":"/castheal/gated", "downloadable":True, "download_conditions":{"tip":True}},
            {"title":"Analog Decay", "user":{"name":"Cast Heal"}, "permalink":"//evil.example", "downloadable":True},
        ]
        self.assertEqual(bot.audius_matches(tracks, "cast heal", "analog decay"), [
            ("https://audius.co/castheal/analog-decay", True, False),
            ("https://audius.co/castheal/gated", True, True),
        ])

    def test_owner(self):
        update = SimpleNamespace(effective_user=SimpleNamespace(id=123),
                                 effective_chat=SimpleNamespace(type="private"))
        with patch.object(bot, "OWNER_ID", 123):
            self.assertTrue(bot.is_owner(update))
        with patch.object(bot, "OWNER_ID", 0):
            self.assertFalse(bot.is_owner(update))

if __name__ == "__main__":
    unittest.main()
