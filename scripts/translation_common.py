from __future__ import annotations

import re
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, TypeVar

from srt_utils import padded_end, parse_time, srt_time
from atomic_io import atomic_write_text


KANA_RE = re.compile(r"[ぁ-ゟ゠-ヿ]")
HISTORY_RESET_SECONDS = 10.0


@dataclass
class Entry:
    index: str
    time: str
    text: str
    start: float
    end: float
    settings: str = ""


@dataclass(frozen=True)
class GlossaryTerm:
    source: str
    target: str
    note: str
    forbidden: tuple[str, ...] = ()


# 带 様/さん 尊称的「ご主人様」是主仆/角色称呼，译「主人」。不带尊称的
# 「主人」在现实系台词里通常是妻子称丈夫，译「丈夫」。Longest-match matching
# keeps ご主人様/主人様 from being caught by the bare 主人 rule.
DEFAULT_GLOSSARY = (
    GlossaryTerm(
        source="ご主人様",
        target="主人",
        note="主仆/角色尊称",
        forbidden=("老公", "丈夫"),
    ),
    GlossaryTerm(
        source="主人様",
        target="主人",
        note="主仆/角色尊称",
        forbidden=("老公", "丈夫"),
    ),
    GlossaryTerm(
        source="ご主人さん",
        target="主人",
        note="主仆/角色尊称",
        forbidden=("老公", "丈夫"),
    ),
    GlossaryTerm(
        source="主人",
        target="丈夫",
        note="妻子称丈夫；只有ご主人様/主人様等尊称译为主人",
        forbidden=("主人",),
    ),
    # 契約結ぶ／契約: realistic-drama "sign a contract". Steer away from Sakura's stiff
    # literary "缔结契约" toward the colloquial "签合同/合同" (phrase form first so the
    # verb 結ぶ=签 is kept). Wrong for fantasy/pact titles, fine for this content.
    GlossaryTerm(
        source="契約結ぶ",
        target="签合同",
        note="口语",
        forbidden=("缔结",),
    ),
    GlossaryTerm(
        source="契約",
        target="合同",
        note="口语",
        forbidden=("缔结",),
    ),
)


class GlossaryTermLike(Protocol):
    source: str


GlossaryT = TypeVar("GlossaryT", bound=GlossaryTermLike)


def _parse_forbidden(value: object, location: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        items = [part.strip() for part in value.split(",") if part.strip()]
        return tuple(items)
    if isinstance(value, (list, tuple)) and all(isinstance(item, str) for item in value):
        return tuple(item.strip() for item in value if item.strip())
    raise ValueError(f"{location}: 'forbidden' must be a string or list of strings")


def load_glossary_file(path: Path) -> tuple[GlossaryTerm, ...]:
    """Load custom glossary entries from GalTransl text (`src->dst #note`) or JSON."""
    raw = path.read_text(encoding="utf-8-sig")
    terms: list[GlossaryTerm] = []
    if path.suffix.lower() == ".json":
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{path}: invalid JSON: {exc}") from exc
        if not isinstance(payload, list):
            raise ValueError(f"{path}: JSON glossary must be a list of objects")
        for idx, item in enumerate(payload, start=1):
            location = f"{path}[{idx}]"
            if not isinstance(item, dict):
                raise ValueError(f"{location}: entry must be a JSON object")
            source = str(item.get("src", item.get("source", "")) or "").strip()
            target = str(item.get("dst", item.get("target", "")) or "").strip()
            note = str(item.get("info", item.get("note", "")) or "").strip()
            if not source or not target:
                raise ValueError(f"{location}: both 'src'/'source' and 'dst'/'target' are required")
            forbidden = _parse_forbidden(item.get("forbidden"), location)
            terms.append(GlossaryTerm(source=source, target=target, note=note, forbidden=forbidden))
        return tuple(terms)

    for lineno, raw_line in enumerate(raw.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith("//"):
            continue
        if "->" in line:
            lhs, rhs = line.split("->", 1)
            target_part, _, note_part = rhs.partition("#")
            source, target, note = lhs.strip(), target_part.strip(), note_part.strip()
        elif "\t" in line:
            parts = line.split("\t")
            source = parts[0].strip()
            target = parts[1].strip() if len(parts) > 1 else ""
            note = parts[2].strip().lstrip("#").strip() if len(parts) > 2 else ""
        else:
            raise ValueError(
                f"{path}:{lineno}: expected 'source->target [#note]' or tab-separated columns"
            )
        if not source or not target:
            raise ValueError(f"{path}:{lineno}: glossary source and target must be non-empty")
        terms.append(GlossaryTerm(source=source, target=target, note=note))
    return tuple(terms)


def resolve_glossary(
    glossary_path: Path | None = None,
    *,
    no_glossary: bool = False,
) -> tuple[GlossaryTerm, ...]:
    """Combine optional custom glossary entries with DEFAULT_GLOSSARY.

    Custom entries override built-in terms with the same source string. Passing
    ``no_glossary=True`` drops the built-in terms while still allowing an
    explicit ``glossary_path`` to act as a full replacement.
    """
    base: tuple[GlossaryTerm, ...] = () if no_glossary else DEFAULT_GLOSSARY
    if glossary_path is None:
        return base
    custom = load_glossary_file(glossary_path.expanduser())
    merged: dict[str, GlossaryTerm] = {term.source: term for term in base}
    for term in custom:
        merged[term.source] = term
    return tuple(merged.values())


def relevant_terms(text: str, glossary: tuple[GlossaryT, ...]) -> list[GlossaryT]:
    """Return source-matched glossary terms, keeping only the longest overlapping term."""
    kept: list[GlossaryT] = []
    occupied = set()
    for term in sorted(glossary, key=lambda item: len(item.source), reverse=True):
        if not term.source:
            continue
        for match in re.finditer(re.escape(term.source), text):
            if term.source == "主人":
                start, end = match.span()
                if text[max(0, start - 1):start] == "女" or text[end:end + 1] == "公":
                    continue
            span = range(*match.span())
            if occupied.isdisjoint(span):
                occupied.update(span)
                if term not in kept:
                    kept.append(term)
    return kept


def matched_glossary_terms(source: str, glossary: tuple[GlossaryTerm, ...]) -> tuple[GlossaryTerm, ...]:
    return tuple(relevant_terms(source, glossary))


def glossary_issues(source: str, translated: str, glossary: tuple[GlossaryTerm, ...]) -> list[GlossaryTerm]:
    issues: list[GlossaryTerm] = []
    terms = matched_glossary_terms(source, glossary)
    allowed = {term.target for term in terms}
    for term in terms:
        candidate = re.sub(r"女主人|主人公", "", translated) if term.source == "主人" else translated
        if any(item in candidate and item not in allowed for item in term.forbidden):
            issues.append(term)
    return issues


def clean_translation(text: str, *, line_separator: str = "") -> str:
    """Unwrap one cue and preserve its entire body, or reject ambiguous structure.

    Batch callers must split/validate cue boundaries before calling this helper.
    An empty result follows the translators' existing retry path.
    """
    text = text.strip()
    fence = re.fullmatch(r"```[^\n]*\n(.*?)\n```", text, flags=re.S)
    if fence:
        text = fence.group(1).strip()
    for tag in ("target", "current"):
        matches = re.findall(rf"<{tag}>(.*?)</{tag}>", text, flags=re.S)
        if len(matches) > 1:
            return ""
        if matches:
            text = matches[0].strip()
            break
    text = re.sub(r"^(?:翻译结果|译文)[:：]\s*", "", text).strip()
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if any(re.match(
        r"(?:\[\d+\]|\d+(?:[.)]\s+|、)\s*(?![\s\d])|(?:解释|说明|翻译说明|Explanation|Translation notes)[:：]|```|</?(?:target|current|context)>)",
        line, flags=re.I,
    ) for line in lines):
        return ""
    return line_separator.join(lines)


def normalize_source(text: str) -> str:
    return text


def is_context_sensitive_short_text(text: str) -> bool:
    compact = re.sub(r"\s+", "", text)
    compact = compact.translate(str.maketrans({"？": "?", "！": "!"}))
    if re.fullmatch(r"[、。！？!?…ー〜・\-.]+", compact):
        return True
    filler_words = {
        "あ",
        "え",
        "はい",
        "うん",
        "いや",
        "おー",
        "え?",
        "ああ",
    }
    return compact in filler_words


def parse_srt(path: Path) -> list[Entry]:
    blocks = re.split(r"\n\s*\n", path.read_text(encoding="utf-8-sig").strip())
    entries: list[Entry] = []
    for block in blocks:
        lines = block.splitlines()
        if len(lines) < 3 or "-->" not in lines[1]:
            continue
        start_text, end_text = [item.strip() for item in lines[1].split("-->", 1)]
        end_parts = end_text.split(maxsplit=1)
        end_time = end_parts[0]
        settings = f" {end_parts[1]}" if len(end_parts) > 1 else ""
        entries.append(
            Entry(
                lines[0].strip(),
                lines[1].strip(),
                "\n".join(lines[2:]).strip(),
                parse_time(start_text),
                parse_time(end_time),
                settings,
            )
        )
    return entries


def padded_time(entry: Entry, next_entry: Entry | None, lead_out: float, min_display: float) -> str:
    next_start = next_entry.start if next_entry is not None else None
    end = padded_end(entry.start, entry.end, next_start, lead_out, min_display)
    return f"{srt_time(entry.start)} --> {srt_time(end)}{entry.settings}"


def write_entry(
    f,
    entry: Entry,
    text: str,
    next_entry: Entry | None = None,
    lead_out: float = 0.0,
    min_display: float = 0.0,
) -> None:
    f.write(f"{entry.index}\n")
    f.write(f"{padded_time(entry, next_entry, lead_out, min_display)}\n")
    f.write(f"{text}\n\n")
    f.flush()


def write_terms_report(
    path: Path,
    rows: list[tuple[Entry, str, list[GlossaryTerm]]],
) -> None:
    lines = ["Terminology review report", ""]
    if not rows:
        lines.append("No terminology issues detected.")
    for entry, translated, issues in rows:
        expected = ", ".join(f"{term.source}->{term.target}" for term in issues)
        forbidden = ", ".join(sorted({item for term in issues for item in term.forbidden}))
        lines.extend(
            [
                f"[{entry.index}] {entry.time}",
                f"source: {entry.text}",
                f"translation: {translated}",
                f"expected: {expected}",
                f"forbidden_seen: {forbidden}",
                "",
            ]
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")


def is_short_vocalisation(text: str) -> bool:
    return len(text) <= 16 and bool(re.fullmatch(r"(?:[哈啊哦嗯呵嘿呜…！!.？?]+|(?:[ahow]+|m+|uh+|no+)[!.?…]*)", text, flags=re.IGNORECASE))


def looks_degenerate(source: str, text: str) -> bool:
    """Detect runaway/looping translation output."""
    if not text:
        return False
    if len(text) > max(40, 3 * len(source) + 10):
        return True
    if is_short_vocalisation(text):
        return False
    for unit in range(1, 6):
        if re.search(r"(.{%d})\1{5,}" % unit, text):
            return True
    return False


def translation_review_path(output: Path) -> Path:
    return output.with_suffix(".review.json")


def vocalisation_fallback(source: str) -> str | None:
    """Conservative phonetic rendering only; never infer dialogue from short vowels."""
    sounds = str.maketrans({**dict.fromkeys("あぁアァ", "啊"), **dict.fromkeys("いぃイィ", "咿"),
                           **dict.fromkeys("うぅウゥ", "呜"), **dict.fromkeys("えぇエェ", "诶"),
                           **dict.fromkeys("おぉオォ", "哦"), **dict.fromkeys("んン", "嗯"),
                           **dict.fromkeys("はハ", "哈"), **dict.fromkeys("ふフ", "呼"),
                           **dict.fromkeys("っッ", ""), "ー": "…", "〜": "…"})
    compact = re.sub(r"[\s。、，,.!?！？…ー〜♥♡♪っッ]", "", source)
    # Lexical short replies must not be converted into invented phonetic dialogue.
    hiragana = "".join(chr(ord(ch) - 0x60) if "ァ" <= ch <= "ヶ" else ch for ch in compact)
    if not compact or len(compact) > 12 or re.fullmatch(r"(?:いい|はい|うん|ううん|ええ)+", hiragana):
        return None
    if not re.fullmatch(r"[あぁアァいぃイィうぅウゥえぇエェおぉオォんンはハふフ]+", compact):
        return None
    return source.translate(sounds).strip()


def review_chinese_translation(entry: Entry, translated: str, rows: list[dict]) -> str:
    """Heuristic quality risks are per-cue warnings, never whole-film failures."""
    issues = []
    if not translated.strip():
        issues.append("empty")
    if KANA_RE.search(translated):
        issues.append("kana_residue")
    if looks_degenerate(entry.text, translated):
        issues.append("degenerate")
    if not issues:
        return translated
    fallback = vocalisation_fallback(entry.text)
    if fallback is not None:
        final, action = fallback, "phonetic_fallback"
    elif "empty" in issues or "degenerate" in issues:
        source_repeats = any(re.search(r"(.{%d})\1{3,}" % n, entry.text) for n in range(1, 6))
        if translated.strip() and source_repeats and len(translated) <= max(20, 3 * len(entry.text)):
            final, action = translated, "retained_source_repetition"
        else:
            final, action = "【翻译待复核】", "review_placeholder"
    else:
        # Kana in a name/quotation does not prove the surrounding Chinese is wrong.
        final, action = translated, "retained_for_review"
    rows.append({"id": entry.index, "time": entry.time, "source": entry.text,
                 "candidate": translated, "issues": issues, "action": action, "output": final})
    print(f"Translation warning: cue {entry.index}: {','.join(issues)}; {action}", flush=True)
    return final


def write_translation_review(output: Path, rows: list[dict]) -> None:
    path = translation_review_path(output)
    atomic_write_text(path, json.dumps({"schema": 1, "review_count": len(rows), "cues": rows},
                                      ensure_ascii=False, indent=2) + "\n")
    print(f"Translation review: {len(rows)} cues; {path}", flush=True)
