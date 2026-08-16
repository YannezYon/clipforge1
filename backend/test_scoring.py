from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase

from clipper import ClipCandidate, build_timeline_candidates, crop_x_expression, vertical_crop_filter
from scoring import score_window


def segment(start: float, end: float, text: str) -> SimpleNamespace:
    return SimpleNamespace(start=start, end=end, text=text)


class ScoreWindowTests(TestCase):
    def test_rewards_early_hook_and_complete_payoff(self) -> None:
        items = [
            segment(0, 4, "Bagaimana cara membuat video yang menarik?"),
            segment(4, 22, "Kita mulai dengan masalah yang jelas lalu memberikan contoh praktis untuk penonton. Setiap bagian harus membawa informasi baru agar perhatian mereka tetap terjaga."),
            segment(22, 42, "Tunjukkan penyebab masalah, berikan langkah yang bisa langsung dicoba, kemudian bandingkan keadaan sebelum dan sesudah langkah tersebut dilakukan."),
            segment(42, 58, "Penjelasan yang runtut menjaga konteks tetap padat dan mudah dipahami. Buang pengulangan yang tidak menambah makna atau membantu alur cerita."),
            segment(58, 70, "Akhirnya, hasilnya lebih fokus, pesannya lengkap, dan penonton memahami solusinya dengan jelas."),
        ]

        result = score_window(items, 70)

        self.assertGreaterEqual(result.score, 70)
        self.assertGreater(result.breakdown["opening"], 0)
        self.assertGreater(result.breakdown["ending"], 0)

    def test_penalizes_weak_incomplete_sparse_window(self) -> None:
        items = [
            segment(0, 3, "Dan eh ya"),
            segment(8, 11, "terus gitu"),
            segment(15, 18, "mungkin anu"),
        ]

        result = score_window(items, 40)

        self.assertLess(result.score, 30)
        self.assertLess(result.breakdown["opening"], 0)
        self.assertLess(result.breakdown["content"], 0)

    def test_hook_after_opening_window_does_not_raise_opening_score(self) -> None:
        early = [segment(0, 4, "Pembukaan biasa tanpa pemicu."), segment(9, 12, "Rahasia penting ada di sini.")]
        plain = [segment(0, 4, "Pembukaan biasa tanpa pemicu."), segment(9, 12, "Penjelasan biasa ada di sini.")]

        self.assertEqual(score_window(early, 40).breakdown["opening"], score_window(plain, 40).breakdown["opening"])

    def test_rewards_retention_signals_and_returns_hook_options(self) -> None:
        items = [
            segment(0, 4, "Kenapa 3 kesalahan kecil ini bikin konten gagal?"),
            segment(4, 18, "Masalahnya ada pada pembukaan yang tidak memberi alasan penonton bertahan."),
            segment(18, 38, "Solusinya, mulai dengan hasil atau risiko yang jelas dalam beberapa detik pertama."),
            segment(38, 50, "Akhirnya penonton langsung tahu alasan mereka harus terus menonton."),
        ]

        result = score_window(items, 50)

        self.assertGreaterEqual(result.breakdown["opening"], 20)
        self.assertGreater(result.breakdown["structure"], 0)
        self.assertEqual(len(result.hook_suggestions), 3)
        self.assertTrue(result.hook_suggestions[0].endswith("?"))


class TimelineCandidateTests(TestCase):
    def test_builds_unscored_candidates_when_dialogue_is_absent(self) -> None:
        candidates = build_timeline_candidates(300, 35, 180, 3)

        self.assertEqual(len(candidates), 3)
        self.assertEqual([item.index for item in candidates], [1, 2, 3])
        self.assertTrue(all(item.duration == 85 for item in candidates))
        self.assertTrue(all(item.score == 0 for item in candidates))
        self.assertTrue(all(item.text == "" for item in candidates))
        self.assertGreater(candidates[1].start, candidates[0].end)

    def test_returns_empty_when_video_is_shorter_than_minimum(self) -> None:
        self.assertEqual(build_timeline_candidates(20, 35, 180, 3), [])


class VideoLayoutTests(TestCase):
    def test_center_mode_keeps_full_video_on_blurred_vertical_canvas(self) -> None:
        clip = ClipCandidate(1, 0, 60, 60, 0, "Test", "Test", "", {})

        video_filter = vertical_crop_filter(Path("unused.mp4"), clip, "center")

        self.assertIn("split[background][foreground]", video_filter)
        self.assertIn("force_original_aspect_ratio=decrease", video_filter)
        self.assertIn("boxblur=20:10", video_filter)
        self.assertIn("overlay=(W-w)/2:(H-h)/2", video_filter)

    def test_builds_frame_by_frame_crop_expression_for_subject_changes(self) -> None:
        expression = crop_x_expression([(1.0, 0.2), (5.0, 0.8)], 1920)

        self.assertIsNotNone(expression)
        self.assertIn(r"if(lt(t\,5.000)", expression or "")
