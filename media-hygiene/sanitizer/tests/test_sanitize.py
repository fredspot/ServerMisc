import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import sanitize as S


class TestSanitizePlanning(unittest.TestCase):
    def test_attack_on_titan_fixes_italian_default_to_japanese(self):
        streams = [
            {"index": 1, "codec_type": "audio", "codec_name": "ac3", "channels": 2, "channel_layout": "stereo", "tags": {"language": "ita", "title": ""}, "disposition": {"default": 1, "forced": 0, "hearing_impaired": 0}},
            {"index": 2, "codec_type": "audio", "codec_name": "ac3", "channels": 2, "channel_layout": "stereo", "tags": {"language": "jpn", "title": ""}, "disposition": {"default": 0, "forced": 0, "hearing_impaired": 0}},
            {"index": 3, "codec_type": "audio", "codec_name": "ac3", "channels": 2, "channel_layout": "stereo", "tags": {"language": "eng", "title": ""}, "disposition": {"default": 0, "forced": 0, "hearing_impaired": 0}},
            {"index": 4, "codec_type": "subtitle", "codec_name": "subrip", "tags": {"language": "ita", "title": "Forced"}, "disposition": {"default": 1, "forced": 1, "hearing_impaired": 0}},
            {"index": 5, "codec_type": "subtitle", "codec_name": "subrip", "tags": {"language": "eng", "title": ""}, "disposition": {"default": 0, "forced": 0, "hearing_impaired": 0}},
        ]
        plans = S.plan_container_tracks(streams, orig_lang_2b="jpn")
        aud = [p for p in plans if p.track_type == "a"]
        subs = [p for p in plans if p.track_type == "s"]

        self.assertEqual([a.new_default for a in aud], [0, 1, 0])
        self.assertEqual([a.new_title for a in aud], ["Italian (2.0)", "Japanese (2.0)", "English (2.0)"])
        self.assertEqual(subs[0].new_default, 0)
        self.assertEqual(subs[0].new_forced, 1)
        self.assertEqual(subs[0].new_title, "Italian (Forced)")
        self.assertEqual(subs[1].new_title, "English")

    def test_galaxyrg_spam_titles_cleaned_and_und_audio_fixed(self):
        streams = [
            {"index": 1, "codec_type": "audio", "codec_name": "ac3", "channels": 6, "channel_layout": "5.1(side)", "tags": {"language": "und", "title": "GalaxyRG - The.Substance.2024.1080p.WEBRip.1600MB.DD5.1.x264-GalaxyRG"}, "disposition": {"default": 1}},
            {"index": 2, "codec_type": "subtitle", "codec_name": "subrip", "tags": {"language": "eng", "title": "GalaxyRG - The.Substance.2024.1080p.WEBRip.1600MB.DD5.1.x264-GalaxyRG"}, "disposition": {"default": 1}},
        ]
        plans = S.plan_container_tracks(streams, orig_lang_2b="eng")
        self.assertEqual(plans[0].new_lang, "eng")
        self.assertEqual(plans[0].new_title, "English (5.1)")
        self.assertEqual(plans[0].new_default, 1)
        self.assertEqual(plans[1].new_title, "English")
        self.assertEqual(plans[1].new_default, 0)

    def test_commentary_preserved_and_never_default(self):
        streams = [
            {"index": 1, "codec_type": "audio", "codec_name": "opus", "channels": 2, "channel_layout": "stereo", "tags": {"language": "eng", "title": "Commentary by director Michael Apted [2.0 OPUS]"}, "disposition": {"default": 1}},
            {"index": 2, "codec_type": "audio", "codec_name": "eac3", "channels": 6, "channel_layout": "5.1", "profile": "Dolby Digital Plus + Dolby Atmos", "tags": {"language": "eng", "title": "Surround 5.1 w/Atmos"}, "disposition": {"default": 0}},
        ]
        plans = S.plan_container_tracks(streams, orig_lang_2b="eng")
        self.assertEqual(plans[0].new_default, 0)
        self.assertEqual(plans[0].new_title, "Commentary by director Michael Apted")
        self.assertEqual(plans[1].new_default, 1)
        self.assertEqual(plans[1].new_title, "English (5.1 Atmos)")

    def test_subtitle_regional_variants_and_sdh_preserved(self):
        streams = [
            {"index": 1, "codec_type": "subtitle", "codec_name": "subrip", "tags": {"language": "spa", "title": "Spanish [Latin America] (Forced)"}, "disposition": {"default": 0, "forced": 0, "hearing_impaired": 0}},
            {"index": 2, "codec_type": "subtitle", "codec_name": "subrip", "tags": {"language": "spa", "title": "European"}, "disposition": {"default": 0, "forced": 0, "hearing_impaired": 0}},
            {"index": 3, "codec_type": "subtitle", "codec_name": "subrip", "tags": {"language": "eng", "title": "Original | English | (SDH)"}, "disposition": {"default": 0, "forced": 0, "hearing_impaired": 0}},
            {"index": 4, "codec_type": "subtitle", "codec_name": "ass", "tags": {"language": "eng", "title": "Songs & Signs Subtitles [MK-SCY (LostYears modified]"}, "disposition": {"default": 1, "forced": 0, "hearing_impaired": 0}},
        ]
        plans = S.plan_container_tracks(streams, orig_lang_2b="eng")
        self.assertEqual(plans[0].new_title, "Spanish (Latin America, Forced)")
        self.assertEqual(plans[0].new_forced, 1)
        self.assertEqual(plans[1].new_title, "Spanish (Spain)")
        self.assertEqual(plans[2].new_title, "English (SDH)")
        self.assertEqual(plans[2].new_hi, 1)
        self.assertEqual(plans[3].new_title, "English (Songs & Signs)")
        self.assertEqual(plans[3].new_forced, 1)
        self.assertEqual(plans[3].new_default, 0)

    def test_idempotency(self):
        streams = [
            {"index": 1, "codec_type": "audio", "codec_name": "eac3", "channels": 6, "channel_layout": "5.1", "tags": {"language": "eng", "title": "English (5.1)"}, "disposition": {"default": 1, "forced": 0, "hearing_impaired": 0}},
            {"index": 2, "codec_type": "subtitle", "codec_name": "subrip", "tags": {"language": "fre", "title": "French"}, "disposition": {"default": 0, "forced": 0, "hearing_impaired": 0}},
        ]
        plans = S.plan_container_tracks(streams, orig_lang_2b="eng")
        self.assertFalse(any(p.changed for p in plans))


class TestExternalSrtCleanup(unittest.TestCase):
    def test_strip_srt_ads_renumbers(self):
        raw = (
            "1\n00:00:01,000 --> 00:00:03,000\nDownloaded from YIFY subtitles\n\n"
            "2\n00:00:05,000 --> 00:00:07,000\nHello world!\n\n"
            "3\n00:00:08,000 --> 00:00:10,000\nSupport us and become VIP member\n"
        )
        cleaned, removed = S.strip_srt_ads(raw)
        self.assertEqual(removed, 2)
        self.assertIn("1\n00:00:05,000 --> 00:00:07,000\nHello world!", cleaned)
        self.assertNotIn("YIFY", cleaned)

    def test_parse_numeric_rarbg_suffix(self):
        lang, forced, hi, junk = S.parse_external_srt_suffix(["2", "es"])
        self.assertEqual((lang, forced, hi, junk), ("es", False, False, True))
        self.assertEqual(S.build_clean_srt_name("Show.S01E01", lang, forced, hi), "Show.S01E01.es.srt")

    def test_hindi_vs_hearing_impaired_suffix(self):
        # Sole '.hi.srt' is Hindi (not Hearing Impaired)
        self.assertEqual(S.parse_external_srt_suffix(["hi"]), ("hi", False, False, False))
        # '.en.hi.srt' is English Hearing Impaired
        self.assertEqual(S.parse_external_srt_suffix(["en", "hi"]), ("en", False, True, False))

    def test_rename_and_dedup_external_srts(self):
        with tempfile.TemporaryDirectory() as td:
            vid = os.path.join(td, "Show.S01E01.mkv")
            open(vid, "wb").close()
            srt1 = os.path.join(td, "Show.S01E01.1.en.srt")
            srt2 = os.path.join(td, "Show.S01E01.2.en.srt")
            body = "1\n00:00:01,000 --> 00:00:04,000\nThis is a sample English subtitle line.\n"
            with open(srt1, "w") as f:
                f.write(body)
            with open(srt2, "w") as f:
                f.write(body)

            actions = S.sanitize_external_srts_for_video(vid, apply=True)
            files = sorted(os.listdir(td))
            self.assertIn("Show.S01E01.en.srt", files)
            self.assertNotIn("Show.S01E01.1.en.srt", files)
            self.assertNotIn("Show.S01E01.2.en.srt", files)
            self.assertTrue(any(a["action"] == "rename_srt" for a in actions))
            self.assertTrue(any(a["action"] == "remove_duplicate_srt" for a in actions))

    def test_normalize_media_path(self):
        self.assertEqual(S.normalize_media_path("/data/tv/The Sopranos/S01E01.mkv"), "/tv/The Sopranos/S01E01.mkv")
        self.assertEqual(S.normalize_media_path("/data/movies/Dune (2021)/Dune.mkv"), "/movies/Dune (2021)/Dune.mkv")
        self.assertEqual(S.normalize_media_path("/tv/The Sopranos/S01E01.mkv"), "/tv/The Sopranos/S01E01.mkv")
        self.assertEqual(S.normalize_media_path("/data/other/foo.mkv"), "/data/other/foo.mkv")


if __name__ == "__main__":
    unittest.main()
