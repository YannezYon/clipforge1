from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from clipper import ClipCandidate, TranscriptSegment, TranscriptWord, build_montage_segments, build_social_copy, clean_transcript_text, sequence_badge_filter, video_download_options, write_karaoke_ass


class VideoDownloadOptionsTests(TestCase):
    def test_retries_slow_transfers_and_resumes_partial_downloads(self) -> None:
        options = video_download_options(Path("output"))

        self.assertEqual(options["socket_timeout"], 60)
        self.assertEqual(options["retries"], 20)
        self.assertEqual(options["fragment_retries"], 20)
        self.assertTrue(options["continuedl"])


class TranscriptCleanupTests(TestCase):
    def test_removes_leading_fillers_and_repeated_words(self) -> None:
        result = clean_transcript_text("eh, eh ini ini penjelasan yang penting")

        self.assertEqual(result, "Ini penjelasan yang penting")


class SocialCopyTests(TestCase):
    def test_builds_local_copy_for_each_target_platform(self) -> None:
        clip = candidate(1, 0, 80)
        clip.hook_suggestions = ["Kenapa pembuka video sering gagal?"]

        pack = build_social_copy(clip)

        self.assertEqual(set(pack), {"youtube_shorts", "tiktok", "instagram_reels"})
        self.assertIn("#Shorts", pack["youtube_shorts"]["title"])
        self.assertIn("Komentar", pack["tiktok"]["cta"])


class KaraokeSubtitleTests(TestCase):
    def test_writes_word_highlight_ass_file(self) -> None:
        segment = TranscriptSegment(0, 1, "Halo dunia", [TranscriptWord(0, 0.4, "Halo"), TranscriptWord(0.4, 1, "dunia")])
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "subtitle.ass"
            self.assertTrue(write_karaoke_ass(path, [segment], 0, 1, 250))
            content = path.read_text(encoding="utf-8")

        self.assertIn("Style: Karaoke", content)
        self.assertIn(r"{\kf40}Halo", content)


def candidate(index: int, start: float, score: int, duration: float = 35) -> ClipCandidate:
    return ClipCandidate(index, start, start + duration, duration, score, f"Hook {index}", "", "", {})


class MontageSegmentTests(TestCase):
    def test_selects_up_to_five_best_hooks_in_timeline_order(self) -> None:
        candidates = [candidate(index, index * 100, score) for index, score in enumerate([60, 95, 80, 100, 70, 90], 1)]

        segments = build_montage_segments(candidates, 60)

        self.assertEqual(len(segments), 5)
        self.assertEqual([item.title for item in segments], ["Hook 2", "Hook 3", "Hook 4", "Hook 5", "Hook 6"])
        self.assertEqual([item.index for item in segments], [1, 2, 3, 4, 5])
        self.assertLessEqual(sum(item.duration for item in segments), 60)

    def test_limits_segment_count_when_duration_budget_is_short(self) -> None:
        segments = build_montage_segments([candidate(index, index * 10, 100 - index) for index in range(1, 6)], 12)

        self.assertEqual(len(segments), 2)
        self.assertLessEqual(sum(item.duration for item in segments), 12)

    def test_draws_sequence_badge_without_system_font_dependency(self) -> None:
        video_filter = sequence_badge_filter(5)

        self.assertIn("color=black@0.72", video_filter)
        self.assertEqual(video_filter.count("color=white"), 5)
        self.assertNotIn("drawtext", video_filter)
