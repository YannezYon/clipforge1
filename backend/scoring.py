from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Protocol


class TimedText(Protocol):
    start: float
    end: float
    text: str


HOOK_WORDS = {
    "bagaimana",
    "bedanya",
    "benar",
    "cara",
    "gimana",
    "harus",
    "intinya",
    "jangan",
    "kenapa",
    "masalahnya",
    "penting",
    "rahasia",
    "salah",
    "ternyata",
    "tips",
    "trik",
}

HOOK_TRIGGERS = {
    "alasan",
    "bahaya",
    "bikin",
    "bukan",
    "gagal",
    "hindari",
    "jangan",
    "kesalahan",
    "kenapa",
    "rahasia",
    "salah",
    "ternyata",
    "wajib",
}

PROBLEM_WORDS = {"bahaya", "gagal", "hambatan", "masalah", "risiko", "salah", "sulit"}
SOLUTION_WORDS = {"cara", "hasil", "kuncinya", "langkah", "solusi", "tips", "triknya"}

PAYOFF_WORDS = {
    "akhirnya",
    "hasilnya",
    "intinya",
    "kesimpulannya",
    "makanya",
    "solusinya",
}

WEAK_STARTS = {
    "dan",
    "eh",
    "em",
    "ini",
    "itu",
    "jadi",
    "lalu",
    "nah",
    "terus",
    "ya",
}

FILLER_WORDS = {
    "anu",
    "eh",
    "em",
    "gitu",
    "kayak",
    "mungkin",
    "sih",
    "tuh",
    "ya",
}


@dataclass(frozen=True)
class ScoreResult:
    score: int
    reasons: list[str]
    breakdown: dict[str, int]
    hook_suggestions: list[str]


def _words(text: str) -> list[str]:
    return re.findall(r"[\w']+", text.lower())


def _opening_text(items: list[TimedText]) -> str:
    opening_end = items[0].start + 8
    return " ".join(item.text for item in items if item.start < opening_end).strip()


def _opening_score(items: list[TimedText], words: list[str]) -> tuple[int, list[str]]:
    if not words:
        return -15, ["awal tidak terbaca"]

    opening_text = _opening_text(items)
    opening_words = _words(opening_text)
    hook_hits = sorted(HOOK_WORDS.intersection(opening_words))
    trigger_hits = sorted(HOOK_TRIGGERS.intersection(opening_words))

    score = min(18, len(hook_hits) * 5)
    reasons: list[str] = []
    if hook_hits:
        reasons.append("hook awal: " + ", ".join(hook_hits[:3]))
    if "?" in opening_text:
        score += 6
        reasons.append("dibuka dengan pertanyaan")
    if trigger_hits:
        score += min(8, len(trigger_hits) * 3)
        reasons.append("pemicu rasa ingin tahu: " + ", ".join(trigger_hits[:2]))
    if re.search(r"\b\d+[\d,.]*\b", opening_text):
        score += 4
        reasons.append("angka spesifik di awal")
    if any(word in {"kamu", "anda", "kalian"} for word in opening_words):
        score += 3
        reasons.append("menyapa penonton langsung")
    if words[0] in WEAK_STARTS:
        score -= 12
        reasons.append("awal menggantung")
    else:
        score += 4
        reasons.append("awal tegas")
    return score, reasons


def _topic(opening_text: str) -> str:
    words = [
        word
        for word in _words(opening_text)
        if word not in HOOK_WORDS | HOOK_TRIGGERS | WEAK_STARTS | FILLER_WORDS
    ]
    return " ".join(words[:6]) or "hal ini"


def hook_suggestions(items: list[TimedText]) -> list[str]:
    """Create short on-screen hook alternatives from spoken opening; never alters audio."""
    opening = _opening_text(items)
    topic = _topic(opening)
    first_line = re.split(r"[.!?]", opening)[0].strip()
    first_line = " ".join(first_line.split()[:12]).strip(" ,;:-")
    suggestions = [
        f"{topic.capitalize()}: bagian yang sering dilewatkan.",
        f"Jangan lanjut sebelum paham {topic}.",
        f"Kesalahan kecil soal {topic} bisa berdampak besar.",
    ]
    if "?" in opening and first_line:
        suggestions.insert(0, first_line.capitalize() + "?")
    elif first_line:
        suggestions.insert(0, first_line.capitalize() + ".")

    unique: list[str] = []
    for suggestion in suggestions:
        normalized = suggestion.lower()
        if normalized not in {item.lower() for item in unique}:
            unique.append(suggestion)
    return unique[:3]


def _content_score(text: str, words: list[str], duration: float) -> tuple[int, list[str]]:
    density = len(words) / max(duration, 1)
    score = 0
    reasons: list[str] = []

    if 1.4 <= density <= 3.4:
        score += 12
        reasons.append("speech padat dan terbaca")
    elif 1.0 <= density < 1.4:
        score += 7
        reasons.append("speech cukup padat")
    elif density > 3.4:
        score += 4
        reasons.append("speech terlalu padat")
    else:
        score -= 6
        reasons.append("speech renggang")

    if len(words) >= 70:
        score += 8
        reasons.append("konteks cukup")
    elif len(words) >= 55:
        score += 4
    elif len(words) < 45:
        score -= 10
        reasons.append("konteks terlalu sedikit")

    filler_ratio = sum(word in FILLER_WORDS for word in words) / max(len(words), 1)
    if filler_ratio >= 0.12:
        score -= 10
        reasons.append("terlalu banyak filler")
    elif filler_ratio >= 0.07:
        score -= 5
        reasons.append("cukup banyak filler")
    else:
        score += 4
        reasons.append("filler rendah")

    normalized_segments = [" ".join(_words(item)) for item in re.split(r"[.!?]+", text)]
    meaningful = [item for item in normalized_segments if len(item.split()) >= 4]
    duplicate_count = len(meaningful) - len(set(meaningful))
    if duplicate_count:
        score -= min(10, duplicate_count * 5)
        reasons.append("ada pengulangan")
    else:
        score += 3

    return score, reasons


def _ending_score(items: list[TimedText], text: str) -> tuple[int, list[str]]:
    ending_start = items[-1].end - min(12, max(5, (items[-1].end - items[0].start) * 0.2))
    ending_text = " ".join(item.text for item in items if item.end > ending_start)
    payoff_hits = sorted(PAYOFF_WORDS.intersection(_words(ending_text)))

    score = 0
    reasons: list[str] = []
    if text.rstrip().endswith((".", "!", "?")):
        score += 8
        reasons.append("ending selesai")
    else:
        score -= 8
        reasons.append("ending menggantung")
    if payoff_hits:
        score += 8
        reasons.append("payoff akhir: " + ", ".join(payoff_hits[:2]))
    return score, reasons


def _rhythm_score(items: list[TimedText]) -> tuple[int, list[str]]:
    gaps = [max(0.0, current.start - previous.end) for previous, current in zip(items, items[1:])]
    long_gap_count = sum(gap >= 2.0 for gap in gaps)
    if long_gap_count:
        penalty = min(12, long_gap_count * 4)
        return -penalty, [f"{long_gap_count} jeda panjang"]
    return 6, ["ritme stabil"]


def _duration_score(duration: float) -> tuple[int, list[str]]:
    if 35 <= duration <= 90:
        return 10, ["durasi kuat"]
    if 25 <= duration <= 120:
        return 7, ["durasi baik"]
    if 20 <= duration <= 150:
        return 3, ["durasi cukup"]
    return -4, ["durasi kurang ideal"]


def _structure_score(items: list[TimedText], text: str) -> tuple[int, list[str]]:
    words = set(_words(text))
    problem_hits = words.intersection(PROBLEM_WORDS)
    solution_hits = words.intersection(SOLUTION_WORDS | PAYOFF_WORDS)
    score = 0
    reasons: list[str] = []
    if problem_hits and solution_hits:
        score += 10
        reasons.append("alur masalah ke solusi")
    elif solution_hits:
        score += 4
        reasons.append("ada insight atau solusi")
    if len(items) >= 4:
        score += 3
        reasons.append("alur cukup berkembang")
    return score, reasons


def score_window(items: list[TimedText], duration: float) -> ScoreResult:
    text = " ".join(item.text for item in items)
    words = _words(text)
    components = {
        "base": (25, []),
        "opening": _opening_score(items, words),
        "content": _content_score(text, words, duration),
        "ending": _ending_score(items, text),
        "rhythm": _rhythm_score(items),
        "duration": _duration_score(duration),
        "structure": _structure_score(items, text),
    }
    breakdown = {name: value for name, (value, _) in components.items()}
    reasons = [reason for _, component_reasons in components.values() for reason in component_reasons]
    score = max(1, min(100, sum(breakdown.values())))
    return ScoreResult(
        score=score,
        reasons=reasons,
        breakdown=breakdown,
        hook_suggestions=hook_suggestions(items),
    )
