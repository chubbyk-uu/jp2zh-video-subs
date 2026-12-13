import argparse
import sys
import types

import numpy as np
import pytest

from asr_common import SubtitleEntry
from srt_utils import Interval
from transcribe_ja_srt_qwen import (
    ISOLATED_INTERJECTION_CORES,
    ChunkJob,
    _RawItem,
    _clip_relative_speech,
    _interjection_core,
    _reconcile_semantic_scene_groups,
    _time_aligned_job,
    _time_anime_job,
    _whisperseg_context_jobs,
    anime_local_alignment_collapse_reasons,
    anime_vad_only_frame_entry,
    apply_qwen_generation_config,
    build_qwen_jobs,
    build_whisperseg_jobs,
    content_chars,
    collapse_repeated_phrases,
    drop_isolated_interjections,
    entries_from_raw,
    merge_close_cues,
    main as transcribe_main,
    normalize_runtime_args,
    production_metadata_chunks,
    qwen_batch_token_budget,
    qwen_aligner_language,
    reframe_collapsed_jobs,
    resolve_qwen_generation_config,
    run_resilient_batches,
    sentences_from_alignment,
    split_into_units,
    transcribe_qwen,
    vad_only_items_for_text,
    wj_regroup_vad_only_split,
    validate_runtime_args,
)
import whisperseg_vad
from whisperseg_vad import SpeechSegment, group_segments


def test_run_resilient_batches_preserves_order_and_reports_progress():
    calls = []
    progress = []

    outputs, splits = run_resilient_batches(
        list(range(7)),
        3,
        lambda batch: calls.append(list(batch)) or [value * 2 for value in batch],
        is_oom_error=lambda exc: False,
        on_success=lambda done, generated: progress.append((done, list(generated))),
    )

    assert outputs == [0, 2, 4, 6, 8, 10, 12]
    assert calls == [[0, 1, 2], [3, 4, 5], [6]]
    assert progress == [(3, [0, 2, 4]), (6, [6, 8, 10]), (7, [12])]
    assert splits == 0


def test_run_resilient_batches_halves_only_oom_batches():
    class FakeOom(RuntimeError):
        pass

    calls = []
    cleared = []
    split_events = []

    def generate(batch):
        calls.append(list(batch))
        if len(batch) > 2:
            raise FakeOom()
        return [str(value) for value in batch]

    outputs, splits = run_resilient_batches(
        list(range(5)),
        5,
        generate,
        is_oom_error=lambda exc: isinstance(exc, FakeOom),
        clear_oom=lambda: cleared.append(True),
        on_split=lambda previous, next_size: split_events.append((previous, next_size)),
    )

    assert outputs == ["0", "1", "2", "3", "4"]
    assert calls == [[0, 1, 2, 3, 4], [0, 1, 2], [0, 1], [2, 3], [4]]
    assert split_events == [(5, 3), (3, 2)]
    assert len(cleared) == splits == 2


def test_run_resilient_batches_keeps_the_learned_safe_batch_size():
    class FakeOom(RuntimeError):
        pass

    calls = []

    def generate(batch):
        calls.append(len(batch))
        if len(batch) > 6:
            raise FakeOom()
        return list(batch)

    outputs, splits = run_resilient_batches(
        list(range(120)),
        24,
        generate,
        is_oom_error=lambda exc: isinstance(exc, FakeOom),
    )

    assert outputs == list(range(120))
    assert splits == 2
    assert calls[:3] == [24, 12, 6]
    assert calls.count(24) == 1
    assert calls.count(12) == 1
    assert set(calls[2:]) == {6}


def test_run_resilient_batches_does_not_hide_non_oom_or_single_item_failures():
    error = RuntimeError("decoder failed")

    with pytest.raises(RuntimeError, match="decoder failed"):
        run_resilient_batches(
            [1, 2],
            2,
            lambda batch: (_ for _ in ()).throw(error),
            is_oom_error=lambda exc: False,
        )

    with pytest.raises(RuntimeError, match="decoder failed"):
        run_resilient_batches(
            [1],
            1,
            lambda batch: (_ for _ in ()).throw(error),
            is_oom_error=lambda exc: True,
        )


def _shaping_args(**overrides):
    """A minimal Namespace with the cue-shaping knobs chunk_entries/_time_anime_job read."""
    base = dict(
        phrase_max_chars=26, phrase_max_duration=8.0, min_duration=0.0,
        phrase_max_internal_gap=2.0, phrase_max_char_seconds=0.5,
        collapse_filler_repetition=True,
        timestamp_mode="aligner_fallback", collapse_recovery=True,
    )
    base.update(overrides)
    return argparse.Namespace(**base)


def aligned_entries(text: str, chars: list[tuple[str, float, float]], **overrides):
    """Build cues from `text` with one aligner item per content character."""
    items = [_RawItem(c, s, e) for c, s, e in chars]
    kwargs = dict(
        offset=0.0,
        max_chars=26,
        max_duration=8.0,
        min_duration=0.0,
        max_internal_gap=2.0,
        max_char_seconds=0.5,
    )
    kwargs.update(overrides)
    return sentences_from_alignment(text, items, **kwargs)


def test_merge_close_cues_packs_contiguous_sentences():
    # Two short sentences 0.4s apart pack into one cue; the third is
    # separated by a 2.0s pause (>= max_gap) so it stays its own cue.
    entries = [
        SubtitleEntry(0.0, 1.0, "うん。"),
        SubtitleEntry(1.4, 2.4, "分かった。"),
        SubtitleEntry(4.4, 5.4, "確認しておくね。"),
    ]
    out = merge_close_cues(entries, max_gap=1.5, max_chars=80, max_duration=8.0)
    assert [e.text for e in out] == ["うん。分かった。", "確認しておくね。"]
    assert (out[0].start, out[0].end) == (0.0, 2.4)


def test_transcribe_main_rejects_invalid_numeric_before_model_probe(monkeypatch, tmp_path):
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "transcribe_ja_srt_qwen.py",
            str(tmp_path / "missing.wav"),
            str(tmp_path / "out.srt"),
            "--model",
            str(tmp_path / "missing-model"),
            "--batch-size",
            "0",
        ],
    )

    with pytest.raises(SystemExit, match=r"--batch-size must be greater than 0"):
        transcribe_main()


def test_merge_close_cues_respects_char_and_duration_caps():
    long_a = "あ" * 60
    long_b = "い" * 30
    # combined 90 > 80 chars: must not merge even though the gap is small.
    out = merge_close_cues(
        [SubtitleEntry(0.0, 1.0, long_a), SubtitleEntry(1.2, 2.0, long_b)],
        max_gap=1.5, max_chars=80, max_duration=8.0,
    )
    assert len(out) == 2
    # combined wall-clock 8.5s > 8s: must not merge.
    out = merge_close_cues(
        [SubtitleEntry(0.0, 5.0, "あ"), SubtitleEntry(5.2, 8.5, "い")],
        max_gap=1.5, max_chars=80, max_duration=8.0,
    )
    assert len(out) == 2


def test_merge_close_cues_skips_near_duplicates():
    out = merge_close_cues(
        [
            SubtitleEntry(0.0, 2.0, "いやいや今選んでください"),
            SubtitleEntry(2.1, 2.4, "いやいや、今選んでください"),
        ],
        max_gap=1.5, max_chars=80, max_duration=8.0,
    )
    assert len(out) == 2


def test_interjection_core_strips_punctuation_elongation_small_kana():
    assert _interjection_core("あー…。") == "あ"
    assert _interjection_core("うーん。") == "うん"
    assert _interjection_core("んっ、んっ") == "んん"
    assert _interjection_core("ねえ、ねえ。") == "ねえねえ"


def test_interjection_core_handles_nfkc_ellipsis():
    # NFKC turns … into ASCII "...", which must also be stripped (regression:
    # 「あ…」 previously failed to match because "." was not in the drop set).
    assert _interjection_core("「あ…」") == "あ"
    assert _interjection_core("「あ…」") in ISOLATED_INTERJECTION_CORES


def test_interjection_core_keeps_real_words():
    assert _interjection_core("気持ちいい") not in ISOLATED_INTERJECTION_CORES
    assert _interjection_core("いくよ") not in ISOLATED_INTERJECTION_CORES
    assert _interjection_core("だめ…") not in ISOLATED_INTERJECTION_CORES


def test_isolated_filler_walled_by_silence_is_dropped():
    entries = [
        SubtitleEntry(0.0, 1.0, "今日はいい天気ですね"),
        SubtitleEntry(10.0, 10.5, "うん。"),
        SubtitleEntry(20.0, 21.0, "そうですね"),
    ]
    kept, dropped = drop_isolated_interjections(entries, min_silence=3.0)
    assert [e.text for e in kept] == ["今日はいい天気ですね", "そうですね"]
    assert [e.text for e in dropped] == ["うん。"]


def test_filler_next_to_speech_is_kept():
    # A genuine one-word reply sits close to the line it answers: the lead gap is
    # under min_silence, so neither rule fires.
    entries = [
        SubtitleEntry(0.0, 1.0, "行きましょうか"),
        SubtitleEntry(1.5, 2.0, "うん。"),
        SubtitleEntry(10.0, 11.0, "次の話です"),
    ]
    kept, dropped = drop_isolated_interjections(entries, min_silence=3.0)
    assert dropped == []
    assert len(kept) == 3


def test_filler_chain_is_dropped_even_next_to_speech():
    # Music-bed signature: 3+ bare fillers in a row with small gaps. The chain rule
    # fires even though no individual cue is walled by min_silence.
    fillers = [SubtitleEntry(3.0 + 2.5 * i, 3.5 + 2.5 * i, "うん。") for i in range(4)]
    entries = [SubtitleEntry(0.0, 1.0, "そろそろ始めようか"), *fillers, SubtitleEntry(12.0, 13.0, "次の話です")]
    kept, dropped = drop_isolated_interjections(entries, min_silence=3.0)
    assert [e.text for e in kept] == ["そろそろ始めようか", "次の話です"]
    assert len(dropped) == 4


def test_short_filler_group_bracketed_by_silence_is_dropped():
    # Two fillers (below run_min) still go when the group as a whole is walled by
    # min_silence on both sides.
    entries = [
        SubtitleEntry(0.0, 1.0, "今日はいい天気ですね"),
        SubtitleEntry(5.0, 5.5, "うん。"),
        SubtitleEntry(6.5, 7.0, "ああ。"),
        SubtitleEntry(15.0, 16.0, "そうですね"),
    ]
    kept, dropped = drop_isolated_interjections(entries, min_silence=3.0)
    assert [e.text for e in dropped] == ["うん。", "ああ。"]
    assert len(kept) == 2


def test_real_word_cue_is_never_dropped_even_isolated():
    entries = [
        SubtitleEntry(0.0, 1.0, "今日はいい天気ですね"),
        SubtitleEntry(10.0, 10.5, "だめ"),
        SubtitleEntry(20.0, 21.0, "そうですね"),
    ]
    kept, dropped = drop_isolated_interjections(entries, min_silence=3.0)
    assert dropped == []
    assert len(kept) == 3


def test_real_word_cue_breaks_a_filler_chain():
    entries = [
        SubtitleEntry(0.0, 1.0, "そろそろ始めようか"),
        SubtitleEntry(2.0, 2.5, "あ。"),
        SubtitleEntry(3.0, 3.5, "あ。"),
        SubtitleEntry(4.0, 5.0, "気持ちいい"),
        SubtitleEntry(5.5, 6.0, "ん。"),
        SubtitleEntry(6.5, 7.0, "ん。"),
        SubtitleEntry(8.0, 9.0, "次の話です"),
    ]
    kept, dropped = drop_isolated_interjections(entries, min_silence=3.0)
    # Each filler run is only 2 long and hugs real speech, so everything stays.
    assert dropped == []
    assert len(kept) == 7


def test_list_edges_count_as_infinite_silence():
    entries = [SubtitleEntry(50.0, 50.5, "うん。")]
    kept, dropped = drop_isolated_interjections(entries, min_silence=3.0)
    assert kept == []
    assert [e.text for e in dropped] == ["うん。"]


def test_collapse_leading_filler_run_keeps_real_speech_and_its_timing():
    # うん、うん、うん、一人。 -> うん、一人。 The kept うん is the one adjacent to
    # the real words, so the cue starts at its aligner time (1.2), not at 0.0 and
    # not at a proportionally re-derived guess.
    chars = [
        ("う", 0.0, 0.1), ("ん", 0.1, 0.2),
        ("う", 0.6, 0.7), ("ん", 0.7, 0.8),
        ("う", 1.2, 1.3), ("ん", 1.3, 1.4),
        ("一", 1.8, 2.0), ("人", 2.0, 2.2),
    ]
    entries = aligned_entries("うん、うん、うん、一人。", chars)
    assert len(entries) == 1
    assert entries[0].text == "うん、一人。"
    assert entries[0].start == 1.2
    assert entries[0].end == 2.2


def test_collapse_trailing_filler_run_keeps_first_instance():
    chars = [
        ("一", 0.0, 0.2), ("人", 0.2, 0.4),
        ("う", 1.0, 1.1), ("ん", 1.1, 1.2),
        ("う", 1.6, 1.7), ("ん", 1.7, 1.8),
        ("う", 2.2, 2.3), ("ん", 2.3, 2.4),
    ]
    entries = aligned_entries("一人、うん、うん、うん。", chars)
    assert len(entries) == 1
    assert entries[0].text == "一人、うん、"
    assert entries[0].start == 0.0
    assert entries[0].end == 1.2


def test_collapse_preserves_unpunctuated_whole_cue_repetition():
    # Without explicit instance boundaries this can be real spoken emphasis.
    # Stronger unpunctuated loops remain covered by the generic 4+ repeat gate.
    chars = [
        ("う", 0.0, 0.1), ("ん", 0.1, 0.2),
        ("う", 0.5, 0.6), ("ん", 0.6, 0.7),
        ("う", 1.0, 1.1), ("ん", 1.1, 1.2),
    ]
    entries = aligned_entries("うんうんうん。", chars)
    assert len(entries) == 1
    assert entries[0].text == "うんうんうん。"
    assert entries[0].start == 0.0
    assert entries[0].end == 1.2


def test_collapse_keeps_lexical_double_mora_interjections():
    # ええ (huh?/yes) and ああ are interjection words in their own right, listed in
    # ISOLATED_INTERJECTION_CORES — not padding. They must survive collapse intact
    # (regression: ええ。 was being rewritten to え).
    for word in ("ええ", "ああ", "おお"):
        chars = [(word[0], 0.0, 0.1), (word[1], 0.1, 0.2)]
        entries = aligned_entries(f"{word}。", chars)
        assert entries[0].text == f"{word}。", word


def test_collapse_keeps_lexical_interjection_before_real_speech():
    chars = [
        ("あ", 0.0, 0.1), ("あ", 0.1, 0.2),
        ("一", 0.6, 0.8), ("人", 0.8, 1.0),
    ]
    entries = aligned_entries("ああ、一人。", chars)
    assert entries[0].text == "ああ、一人。"


def test_collapse_never_touches_repetition_inside_real_words():
    # ああいう starts with あ×2 but the run's right edge has no punctuation — the
    # boundary guard keeps real words intact.
    chars = [
        ("あ", 0.0, 0.1), ("あ", 0.1, 0.2),
        ("い", 0.2, 0.3), ("う", 0.3, 0.4),
        ("人", 0.4, 0.6),
    ]
    entries = aligned_entries("ああいう人。", chars)
    assert len(entries) == 1
    assert entries[0].text == "ああいう人。"


def test_collapse_requires_punctuation_boundary_before_real_speech():
    # うんうんうん一人 (no punctuation at the run edge): conservative, no collapse.
    chars = [
        ("う", 0.0, 0.1), ("ん", 0.1, 0.2),
        ("う", 0.5, 0.6), ("ん", 0.6, 0.7),
        ("う", 1.0, 1.1), ("ん", 1.1, 1.2),
        ("一", 1.4, 1.6), ("人", 1.6, 1.8),
    ]
    entries = aligned_entries("うんうんうん一人。", chars)
    assert len(entries) == 1
    assert entries[0].text == "うんうんうん一人。"


def test_collapse_can_be_disabled():
    chars = [
        ("う", 0.0, 0.1), ("ん", 0.1, 0.2),
        ("う", 0.6, 0.7), ("ん", 0.7, 0.8),
        ("一", 1.2, 1.4), ("人", 1.4, 1.6),
    ]
    entries = aligned_entries("うん、うん、一人。", chars, collapse_fillers=False)
    assert entries[0].text == "うん、うん、一人。"


@pytest.mark.parametrize(
    "text",
    [
        "あ、なんか広い…ふふっ。",
        "幼馴染さん…ごめんね…ふふっ…",
        "ゆ…あ、ああ…うぅ…",
        "ねえねえ、市長の車を貸してくれる?",
        "うん、うん、一人。",
    ],
)
def test_collapse_preserves_normal_double_or_unseparated_repetition(text):
    chars = content_chars(text)
    timed = [(char, i * 0.1, i * 0.1 + 0.08) for i, char in enumerate(chars)]
    entries = aligned_entries(text, timed, max_chars=80)
    assert "".join(entry.text for entry in entries) == text


def test_anime_source_authoritative_timing_preserves_unit_missing_from_aligner():
    entries = sentences_from_alignment(
        "前。大丈夫。",
        [_RawItem("前", 0.0, 0.2)],
        offset=0.0,
        max_chars=80,
        max_duration=8.0,
        min_duration=0.0,
        max_internal_gap=2.0,
        max_char_seconds=0.5,
        ellipsis_hard_split=False,
        split_internal_gaps=False,
    )

    assert [entry.text for entry in entries] == ["前。", "大丈夫。"]
    assert entries[1].start == pytest.approx(0.2)
    assert entries[1].end == pytest.approx(0.2)


def test_anime_alignment_preserves_leading_elongation_mark():
    entries = sentences_from_alignment(
        "ーっ。",
        [_RawItem("っ", 0.2, 0.4)],
        offset=0.0,
        max_chars=80,
        max_duration=8.0,
        min_duration=0.0,
        max_internal_gap=2.0,
        max_char_seconds=0.5,
        ellipsis_hard_split=False,
        split_internal_gaps=False,
    )

    assert [entry.text for entry in entries] == ["ーっ。"]


def test_anime_split_interjection_keeps_source_frame_provenance():
    entry = SubtitleEntry(10.0, 10.8, "はい。")
    entry._anime_source_text = "準備はいいですか?はい。"

    kept, dropped = drop_isolated_interjections([entry], min_silence=3.0)

    assert kept == [entry]
    assert dropped == []


def test_internal_gap_keeps_short_sentence_tail_fragment():
    chars = [
        ("何", 0.0, 0.1),
        ("欲", 0.2, 0.3),
        ("し", 0.3, 0.4),
        ("い", 0.4, 0.5),
        ("ん", 0.5, 0.6),
        ("だ", 5.2, 5.2),
    ]
    entries = aligned_entries("何欲しいんだ。", chars)
    assert [e.text for e in entries] == ["何欲しいんだ。"]


def test_internal_gap_keeps_particle_prefix_fragment():
    chars = [
        ("会", 0.0, 0.1),
        ("長", 0.1, 0.2),
        ("の", 0.2, 0.3),
        ("せ", 3.6, 3.7),
        ("い", 3.7, 3.8),
        ("で", 3.8, 3.9),
        ("す", 3.9, 4.0),
    ]
    entries = aligned_entries("会長のせいです。", chars)
    assert [e.text for e in entries] == ["会長のせいです。"]


def test_internal_gap_keeps_verb_conjugation_fragment():
    chars = [
        ("出", 0.0, 0.1),
        ("ち", 2.5, 2.6),
        ("ゃ", 2.6, 2.7),
        ("う", 2.7, 2.8),
        ("か", 2.8, 2.9),
        ("ら", 2.9, 3.0),
    ]
    entries = aligned_entries("出ちゃうから。", chars)
    assert [e.text for e in entries] == ["出ちゃうから。"]


@pytest.mark.parametrize(("start", "expected"), [(5.4, ["使って。"]), (7.1, ["使っ", "て。"])])
def test_fragment_gap_ignores_time_added_by_character_duration_cap(start, expected):
    entries = aligned_entries(
        "使って。", [("使", 0.0, 0.2), ("っ", 0.2, 0.4), ("て", start, 7.6)],
        max_internal_gap=1.5, max_char_seconds=0.5,
    )
    assert [entry.text for entry in entries] == expected


def test_internal_gap_keeps_noda_sentence_tail():
    chars = [
        ("ど", 0.0, 0.1),
        ("う", 0.1, 0.2),
        ("し", 0.2, 0.3),
        ("た", 0.3, 0.4),
        ("ん", 4.4, 4.5),
        ("だ", 4.5, 4.6),
    ]
    entries = aligned_entries("どうしたんだ？", chars)
    assert [e.text for e in entries] == ["どうしたんだ？"]


def test_internal_gap_keeps_masen_polite_tail():
    chars = [
        ("す", 0.0, 0.1),
        ("み", 0.1, 0.2),
        ("ま", 4.0, 4.1),
        ("せ", 4.1, 4.2),
        ("ん", 4.2, 4.3),
    ]
    entries = aligned_entries("すみません。", chars)
    assert [e.text for e in entries] == ["すみません。"]


def test_internal_gap_still_splits_non_fragment_pause():
    chars = [
        ("早", 0.0, 0.1),
        ("く", 0.1, 0.2),
        ("来", 4.0, 4.1),
        ("て", 4.1, 4.2),
    ]
    entries = aligned_entries("早く来て。", chars)
    assert [e.text for e in entries] == ["早く", "来て。"]


def test_collapse_small_kana_rides_along():
    # んっ、んっ、んっ collapses to a single ん-instance (small kana ride along),
    # which the interjection core machinery then recognises.
    chars = [
        ("ん", 0.0, 0.1), ("っ", 0.1, 0.2),
        ("ん", 0.6, 0.7), ("っ", 0.7, 0.8),
        ("ん", 1.2, 1.3), ("っ", 1.3, 1.4),
    ]
    entries = aligned_entries("んっ、んっ、んっ。", chars)
    assert len(entries) == 1
    assert _interjection_core(entries[0].text) in ISOLATED_INTERJECTION_CORES


def test_unanchored_hai_run_is_dropped():
    # Metronomic はい far from any real line (quiet audio labelled as 「はい」)
    # is an ordinary filler run and goes.
    hais = [SubtitleEntry(8.0 + 2.5 * i, 8.8 + 2.5 * i, "はい。") for i in range(4)]
    entries = [SubtitleEntry(0.0, 1.0, "始めようか"), *hais, SubtitleEntry(30.0, 31.0, "次です")]
    kept, dropped = drop_isolated_interjections(entries, min_silence=3.0)
    assert [e.text for e in kept] == ["始めようか", "次です"]
    assert len(dropped) == 4


def test_anchored_hai_reply_is_kept_even_walled_by_silence():
    # A はい answering a line that just ended is a genuine reply: exempt from the
    # silence-bracket rule even with nothing else around it.
    entries = [
        SubtitleEntry(0.0, 1.0, "準備はいい？"),
        SubtitleEntry(2.5, 3.3, "はい。"),
        SubtitleEntry(20.0, 21.0, "では行こう"),
    ]
    kept, dropped = drop_isolated_interjections(entries, min_silence=3.0)
    assert dropped == []
    assert len(kept) == 3


def test_unanchored_lone_hai_walled_by_silence_is_dropped():
    # The same lone はい drifting 9s after the question is noise, not an answer.
    entries = [
        SubtitleEntry(0.0, 1.0, "準備はいい？"),
        SubtitleEntry(10.0, 10.8, "はい。"),
        SubtitleEntry(20.0, 21.0, "では行こう"),
    ]
    kept, dropped = drop_isolated_interjections(entries, min_silence=3.0)
    assert [e.text for e in dropped] == ["はい。"]
    assert len(kept) == 2


def test_anchored_hai_survives_while_following_noise_run_drops():
    # Real pattern: a genuine answer right after the question, then a metronomic
    # noise run. The anchored head is kept; only the unanchored tail goes, and the
    # anchored reply does not chain with it.
    entries = [
        SubtitleEntry(0.0, 1.5, "できてますか。"),
        SubtitleEntry(1.5, 2.3, "はい。"),
        SubtitleEntry(9.5, 10.3, "はい。"),
        SubtitleEntry(17.5, 18.3, "はい。"),
        SubtitleEntry(24.5, 25.3, "はい。"),
        SubtitleEntry(40.0, 41.0, "次です"),
    ]
    kept, dropped = drop_isolated_interjections(entries, min_silence=3.0)
    assert [e.text for e in kept] == ["できてますか。", "はい。", "次です"]
    assert kept[1].start == 1.5
    assert len(dropped) == 3


def test_hai_in_a_mixed_filler_chain_is_dropped():
    # はい buried in a うん/あ filler run joins the chain and goes with it.
    entries = [
        SubtitleEntry(0.0, 1.0, "始めようか"),
        SubtitleEntry(5.0, 5.8, "うん。"),
        SubtitleEntry(7.0, 7.8, "はい。"),
        SubtitleEntry(9.0, 9.8, "あ。"),
        SubtitleEntry(20.0, 21.0, "次です"),
    ]
    kept, dropped = drop_isolated_interjections(entries, min_silence=3.0)
    assert [e.text for e in kept] == ["始めようか", "次です"]
    assert [e.text for e in dropped] == ["うん。", "はい。", "あ。"]


def test_pair_of_hai_is_kept():
    # Two はい (below the 3-run threshold) are a plausible real double reply; kept.
    entries = [
        SubtitleEntry(0.0, 1.0, "いい？"),
        SubtitleEntry(2.0, 2.8, "はい。"),
        SubtitleEntry(3.0, 3.8, "はい。"),
        SubtitleEntry(20.0, 21.0, "次です"),
    ]
    kept, dropped = drop_isolated_interjections(entries, min_silence=3.0)
    assert dropped == []
    assert len(kept) == 4


def test_disabled_thresholds_keep_everything():
    entries = [
        SubtitleEntry(0.0, 0.5, "うん。"),
        SubtitleEntry(10.0, 10.5, "うん。"),
        SubtitleEntry(20.0, 20.5, "うん。"),
    ]
    kept, dropped = drop_isolated_interjections(entries, min_silence=0.0, run_min=0)
    assert kept == entries
    assert dropped == []


def _finalize_args(*extra: str):
    from transcribe_ja_srt_qwen import build_parser
    return build_parser().parse_args(["a.wav", "out.srt", *extra])


def test_filter_hallucinations_enables_near_dup_squeeze_filter():
    from transcribe_ja_srt_qwen import finalize_qwen_entries
    # Overlapping-clip twin: the second cue is the same line up to punctuation and
    # has been squeezed by resolve_overlaps to a sub-squeeze-window flash.
    entries = [
        SubtitleEntry(10.0, 12.0, "いやいや今選んでください"),
        SubtitleEntry(12.05, 12.35, "いやいや、今選んでください"),
    ]
    kept = finalize_qwen_entries(list(entries), _finalize_args("--filter-hallucinations"))
    assert [e.text for e in kept] == ["いやいや今選んでください"]


def test_near_dup_squeeze_filter_stays_off_by_default():
    from transcribe_ja_srt_qwen import finalize_qwen_entries
    entries = [
        SubtitleEntry(10.0, 12.0, "いやいや今選んでください"),
        SubtitleEntry(12.05, 12.35, "いやいや、今選んでください"),
    ]
    kept = finalize_qwen_entries(list(entries), _finalize_args())
    assert len(kept) == 2


# ---- anime backend bridge ----

def test_qwen_aligner_language_normalizes_codes_to_names():
    assert qwen_aligner_language("ja") == "Japanese"
    assert qwen_aligner_language("Japanese") == "Japanese"
    assert qwen_aligner_language(" Japanese ") == "Japanese"
    assert qwen_aligner_language("en") == "English"
    assert qwen_aligner_language("") == "Japanese"


class _Obj:
    pass


def test_resolve_qwen_generation_config_prefers_thinker_path():
    wrapper = _Obj()
    wrapper.model = _Obj()
    wrapper.model.thinker = _Obj()
    wrapper.model.thinker.generation_config = _Obj()

    config, path = resolve_qwen_generation_config(wrapper)

    assert config is wrapper.model.thinker.generation_config
    assert path == "model.model.thinker.generation_config"


def test_apply_qwen_generation_config_sets_repetition_penalty():
    wrapper = _Obj()
    wrapper.model = _Obj()
    wrapper.model.thinker = _Obj()
    wrapper.model.thinker.generation_config = _Obj()

    result = apply_qwen_generation_config(wrapper, argparse.Namespace(repetition_penalty=1.1))

    assert result == {
        "applied": True,
        "path": "model.model.thinker.generation_config",
        "repetition_penalty": 1.1,
    }
    assert wrapper.model.thinker.generation_config.repetition_penalty == 1.1


def test_qwen_batch_token_budget_uses_per_batch_max():
    jobs = [
        ChunkJob(0.0, 5.0, 0.0, 5.0),
        ChunkJob(10.0, 30.0, 10.0, 30.0),
    ]
    args = argparse.Namespace(max_new_tokens=4096, max_tokens_per_second=20.0, min_tokens_floor=256)

    budget = qwen_batch_token_budget(jobs, args)

    assert budget == {"per_clip": [256, 400], "batch_budget": 400}


def test_whisperseg_resolve_model_path_local_only(tmp_path, monkeypatch):
    model = tmp_path / "model.onnx"
    model.write_bytes(b"onnx")
    assert whisperseg_vad.resolve_model_path(str(model)) == str(model)

    monkeypatch.setattr(whisperseg_vad, "DEFAULT_MODEL_PATH", model)
    assert whisperseg_vad.resolve_model_path() == str(model)

    monkeypatch.setattr(whisperseg_vad, "DEFAULT_MODEL_PATH", tmp_path / "missing.onnx")
    with pytest.raises(SystemExit):
        whisperseg_vad.resolve_model_path()


def test_whisperseg_marks_forced_max_speech_and_shares_padding():
    """A continuous probability run carries explicit force-cut provenance."""
    vad = whisperseg_vad.WhisperSegVAD("unused.onnx", max_speech_duration_s=5.0)
    # 20 ms frames: a 12 s continuous run forces a 5 s close, then ends at EOF.
    segments = vad._probs_to_segments(np.ones(600, dtype=np.float32), audio_dur=12.0)

    assert segments[0].end_reason == "forced_max_speech"
    assert segments[0].start == pytest.approx(0.0)
    assert segments[0].end == pytest.approx(5.02)  # split the 40ms gap equally
    assert segments[1].start == segments[0].end
    assert segments[-1].end_reason == "audio_end"


def test_whisperseg_soft_hard_split_prefers_probability_valley_and_caps_span():
    """A weak but non-silent region can replace an arbitrary five-second cut."""
    vad = whisperseg_vad.WhisperSegVAD(
        "unused.onnx",
        max_speech_duration_s=5.0,
        hard_max_speech_duration_s=8.0,
        soft_split_lookback_s=1.0,
        speech_pad_ms=0,
    )
    probs = np.ones(700, dtype=np.float32)  # 14 seconds of one hysteresis speech run
    probs[280:290] = 0.36  # 5.6--5.8 seconds: weak speech, not a VAD silence

    segments = vad._probs_to_segments(probs, audio_dur=14.0)

    assert segments[0].end_reason == "soft_max_valley"
    assert segments[0].end == pytest.approx(5.64, abs=0.08)
    assert all(item.end - item.start <= 8.0 + 1e-6 for item in segments)
    assert segments[-1].end_reason == "audio_end"


def test_whisperseg_soft_hard_padding_does_not_overlap_adjacent_segments():
    vad = whisperseg_vad.WhisperSegVAD(
        "unused.onnx", max_speech_duration_s=5.0, hard_max_speech_duration_s=8.0,
    )
    segments = vad._probs_to_segments(np.ones(700, dtype=np.float32), audio_dur=14.0)

    assert all(left.end <= right.start for left, right in zip(segments, segments[1:]))


def test_whisperseg_soft_hard_mode_keeps_natural_silence_after_split():
    """Finding a natural run before splitting must not mask its later silence edge."""
    vad = whisperseg_vad.WhisperSegVAD(
        "unused.onnx", max_speech_duration_s=5.0, hard_max_speech_duration_s=8.0, speech_pad_ms=0,
    )
    probs = np.ones(700, dtype=np.float32)
    probs[500:510] = 0.0  # 10.0--10.2 seconds, longer than min_silence

    segments = vad._probs_to_segments(probs, audio_dur=14.0)

    assert any(item.end == pytest.approx(10.0) and item.end_reason == "silence" for item in segments)
    assert segments[-1].start == pytest.approx(10.2)


def test_whisperseg_hard_at_soft_is_exact_legacy_mode():
    probs = np.ones(600, dtype=np.float32)
    legacy = whisperseg_vad.WhisperSegVAD("unused.onnx", max_speech_duration_s=5.0)
    explicit = whisperseg_vad.WhisperSegVAD(
        "unused.onnx", max_speech_duration_s=5.0, hard_max_speech_duration_s=5.0,
    )

    actual = explicit._probs_to_segments(probs, audio_dur=12.0)
    expected = legacy._probs_to_segments(probs, audio_dur=12.0)

    assert [(x.start, x.end, x.end_reason) for x in actual] == [
        (x.start, x.end, x.end_reason) for x in expected
    ]


def test_whisperseg_group_marks_max_group_and_jobs_preserve_it():
    groups = group_segments(
        [
            SpeechSegment(0.0, 2.0, "silence"),
            SpeechSegment(2.1, 4.1, "silence"),
            SpeechSegment(4.2, 6.2, "silence"),
        ],
        max_group_duration_s=5.0,
        chunk_threshold_s=1.0,
    )

    assert len(groups) == 2
    assert groups[0].right_boundary_reason == "forced_max_group"
    assert groups[1].left_boundary_reason == "forced_max_group"

    args = argparse.Namespace(
        whisperseg_context_mode="none",
        whisperseg_context_merge_gap=1.0,
        whisperseg_context_target_seconds=10.0,
        whisperseg_context_after_target_gap=0.2,
        whisperseg_context_hard_max_seconds=15.0,
        whisperseg_min_frame_seconds=0.1,
    )
    jobs = _whisperseg_context_jobs(groups, duration=10.0, args=args)

    assert jobs[0].right_boundary_reason == "forced_max_group"
    assert jobs[1].left_boundary_reason == "forced_max_group"


def test_whisperseg_long_silence_beats_prior_forced_segment_reason():
    groups = group_segments(
        [
            SpeechSegment(0.0, 5.0, "forced_max_speech"),
            SpeechSegment(6.0, 7.0, "silence"),
        ],
        max_group_duration_s=8.0,
        chunk_threshold_s=0.5,
    )

    assert groups[0].right_boundary_reason == "silence_gap"
    assert groups[1].left_boundary_reason == "silence_gap"


def test_whisperseg_group_promotes_new_forced_split_reason():
    groups = group_segments(
        [SpeechSegment(0.0, 5.5, "soft_max_valley"), SpeechSegment(5.5, 6.0, "silence")],
        max_group_duration_s=5.0,
        chunk_threshold_s=1.0,
    )

    assert groups[0].right_boundary_reason == "soft_max_valley"
    assert groups[1].left_boundary_reason == "soft_max_valley"


def _scene_group(start, end):
    return group_segments([SpeechSegment(start, end)], max_group_duration_s=6.0)[0]


def test_semantic_scene_reconciliation_deduplicates_overlapping_detection():
    groups = _reconcile_semantic_scene_groups(
        [(0, _scene_group(9.70, 10.25)), (1, _scene_group(9.80, 10.30))],
        max_group_duration_s=6.0,
        chunk_threshold_s=1.0,
    )

    assert len(groups) == 1
    assert len(groups[0]) == 1
    assert (groups[0][0].start, groups[0][0].end) == pytest.approx((9.70, 10.30))


def test_semantic_scene_reconciliation_unions_complementary_fragments():
    groups = _reconcile_semantic_scene_groups(
        [(0, _scene_group(9.60, 10.05)), (1, _scene_group(9.95, 10.40))],
        max_group_duration_s=6.0,
        chunk_threshold_s=1.0,
    )

    assert len(groups) == 1
    assert len(groups[0]) == 1
    assert (groups[0][0].start, groups[0][0].end) == pytest.approx((9.60, 10.40))


def test_semantic_scene_reconciliation_keeps_one_sided_weak_detection_unchanged():
    weak = _scene_group(9.85, 10.08)
    groups = _reconcile_semantic_scene_groups(
        [(0, weak)],
        max_group_duration_s=6.0,
        chunk_threshold_s=1.0,
    )

    assert groups == [weak]
    assert groups[0] is weak


def test_semantic_scene_reconciliation_preserves_real_silence_boundary():
    left = _scene_group(9.0, 9.5)
    right = _scene_group(10.2, 10.8)
    groups = _reconcile_semantic_scene_groups(
        [(0, left), (1, right)],
        max_group_duration_s=6.0,
        chunk_threshold_s=1.0,
    )

    assert groups == [left, right]
    assert groups[0] is left
    assert groups[1] is right


def test_whisperseg_logs_active_session_provider_after_cuda_fallback(tmp_path, monkeypatch, capsys):
    calls = {}

    class FakeSession:
        def get_providers(self):
            return ["CPUExecutionProvider"]

        def get_inputs(self):
            return [types.SimpleNamespace(name="audio")]

        def get_outputs(self):
            return [types.SimpleNamespace(name="logits")]

    fake_ort = types.SimpleNamespace(
        get_available_providers=lambda: ["CUDAExecutionProvider", "CPUExecutionProvider"],
        InferenceSession=lambda _path, providers: calls.setdefault("providers", providers) and FakeSession(),
    )
    monkeypatch.setitem(sys.modules, "onnxruntime", fake_ort)
    monkeypatch.setitem(
        sys.modules,
        "transformers",
        types.SimpleNamespace(WhisperFeatureExtractor=lambda: object()),
    )
    model = tmp_path / "model.onnx"
    model.write_bytes(b"onnx")
    vad = whisperseg_vad.WhisperSegVAD(str(model))

    vad._ensure_model()

    assert calls["providers"] == ["CUDAExecutionProvider", "CPUExecutionProvider"]
    assert vad.requested_providers == ["CUDAExecutionProvider", "CPUExecutionProvider"]
    assert vad.providers == ["CPUExecutionProvider"]
    assert vad.actual_device == "CPU"
    output = capsys.readouterr().out
    assert "requested CUDAExecutionProvider" in output
    assert "requested_providers=['CUDAExecutionProvider', 'CPUExecutionProvider']" in output
    assert "active_providers=['CPUExecutionProvider']" in output


def test_whisperseg_jobs_use_min_frame_not_legacy_vad_min_clip(monkeypatch, tmp_path):
    class FakeWhisperSegVAD:
        def __init__(self, **_kwargs):
            pass

        def segment(self, _audio, _sample_rate):
            return [[SpeechSegment(1.0, 1.2)]]

        def cleanup(self):
            pass

    model = tmp_path / "model.onnx"
    model.write_bytes(b"onnx")
    monkeypatch.setattr(whisperseg_vad, "WhisperSegVAD", FakeWhisperSegVAD)

    args = argparse.Namespace(
        whisperseg_model=str(model),
        whisperseg_threshold=0.35,
        whisperseg_max_speech=5.0,
        whisperseg_max_group=5.0,
        whisperseg_chunk_threshold=0.5,
        whisperseg_min_frame_seconds=0.1,
        vad_min_clip_seconds=0.3,
        scene_backend="none",
    )

    jobs = build_whisperseg_jobs(np.zeros(16000 * 3, dtype=np.float32), 16000, 3.0, args)

    assert len(jobs) == 1
    assert jobs[0].start == pytest.approx(1.0)
    assert jobs[0].end == pytest.approx(1.2)


def test_whisperseg_context_pad_mode_is_removed(monkeypatch, tmp_path):
    class FakeWhisperSegVAD:
        def __init__(self, **_kwargs):
            pass

        def segment(self, _audio, _sample_rate):
            return [[SpeechSegment(5.0, 6.0)]]

        def cleanup(self):
            pass

    model = tmp_path / "model.onnx"
    model.write_bytes(b"onnx")
    monkeypatch.setattr(whisperseg_vad, "WhisperSegVAD", FakeWhisperSegVAD)

    args = argparse.Namespace(
        whisperseg_model=str(model),
        whisperseg_threshold=0.35,
        whisperseg_max_speech=5.0,
        whisperseg_max_group=6.0,
        whisperseg_chunk_threshold=1.0,
        whisperseg_min_frame_seconds=0.1,
        whisperseg_context_mode="pad",
        whisperseg_context_merge_gap=1.0,
        whisperseg_context_target_seconds=18.0,
        whisperseg_context_after_target_gap=0.2,
        whisperseg_context_hard_max_seconds=35.0,
        scene_backend="none",
    )

    with pytest.raises(SystemExit, match="none, merge"):
        build_whisperseg_jobs(np.zeros(16000 * 10, dtype=np.float32), 16000, 10.0, args)


def test_whisperseg_context_none_does_not_add_scene_padding_to_qwen_job(monkeypatch, tmp_path):
    class FakeWhisperSegVAD:
        def __init__(self, **_kwargs):
            pass

        def segment(self, _audio, _sample_rate):
            return [[SpeechSegment(5.0, 6.0)]]

        def cleanup(self):
            pass

    model = tmp_path / "model.onnx"
    model.write_bytes(b"onnx")
    monkeypatch.setattr(whisperseg_vad, "WhisperSegVAD", FakeWhisperSegVAD)

    args = argparse.Namespace(
        whisperseg_model=str(model),
        whisperseg_threshold=0.35,
        whisperseg_max_speech=5.0,
        whisperseg_max_group=6.0,
        whisperseg_chunk_threshold=1.0,
        whisperseg_min_frame_seconds=0.1,
        whisperseg_context_mode="none",
        whisperseg_context_merge_gap=1.0,
        whisperseg_context_target_seconds=18.0,
        whisperseg_context_hard_max_seconds=36.0,
        scene_backend="none",
        scene_asr_pad_seconds=9.0,
    )

    jobs = build_whisperseg_jobs(np.zeros(16000 * 10, dtype=np.float32), 16000, 10.0, args)

    assert len(jobs) == 1
    assert (jobs[0].start, jobs[0].end) == pytest.approx((5.0, 6.0))
    assert len(jobs[0].speech) == 1
    assert (jobs[0].speech[0].start, jobs[0].speech[0].end) == pytest.approx((0.0, 1.0))


def test_qwen_vad_only_rejects_whisperseg_context_merge():
    args = argparse.Namespace(
        text_backend="qwen",
        timestamp_mode="vad_only",
        vad_backend="whisperseg",
        whisperseg_context_mode="merge",
    )

    with pytest.raises(SystemExit, match="qwen vad_only cannot be combined"):
        validate_runtime_args(args)


def test_qwen_vad_only_allows_whisperseg_context_none():
    args = argparse.Namespace(
        text_backend="qwen",
        timestamp_mode="vad_only",
        vad_backend="whisperseg",
        whisperseg_context_mode="none",
    )

    validate_runtime_args(args)


def test_qwen_default_context_mode_normalizes_to_none():
    args = argparse.Namespace(
        text_backend="qwen",
        timestamp_mode="aligner_fallback",
        vad_backend="whisperseg",
        whisperseg_context_mode=None,
    )

    normalize_runtime_args(args)

    assert args.whisperseg_context_mode == "none"


def test_anime_default_context_mode_normalizes_to_none():
    args = argparse.Namespace(
        text_backend="anime",
        timestamp_mode="vad_only",
        vad_backend="whisperseg",
        whisperseg_context_mode=None,
    )

    normalize_runtime_args(args)

    assert args.whisperseg_context_mode == "none"


def test_anime_vad_only_rejects_whisperseg_context_merge():
    args = argparse.Namespace(
        text_backend="anime",
        timestamp_mode="vad_only",
        vad_backend="whisperseg",
        whisperseg_context_mode="merge",
    )

    with pytest.raises(SystemExit, match="anime does not support WhisperSeg context merge"):
        validate_runtime_args(args)


def test_whisperseg_context_merge_combines_adjacent_frames_with_owned_speech(monkeypatch, tmp_path):
    class FakeWhisperSegVAD:
        def __init__(self, **_kwargs):
            pass

        def segment(self, _audio, _sample_rate):
            return [
                [SpeechSegment(1.0, 2.0)],
                [SpeechSegment(2.4, 3.0)],
                [SpeechSegment(8.0, 9.0)],
            ]

        def cleanup(self):
            pass

    model = tmp_path / "model.onnx"
    model.write_bytes(b"onnx")
    monkeypatch.setattr(whisperseg_vad, "WhisperSegVAD", FakeWhisperSegVAD)

    args = argparse.Namespace(
        whisperseg_model=str(model),
        whisperseg_threshold=0.35,
        whisperseg_max_speech=5.0,
        whisperseg_max_group=6.0,
        whisperseg_chunk_threshold=1.0,
        whisperseg_min_frame_seconds=0.1,
        whisperseg_context_mode="merge",
        whisperseg_context_merge_gap=1.0,
        whisperseg_context_target_seconds=6.0,
        whisperseg_context_after_target_gap=0.2,
        whisperseg_context_hard_max_seconds=35.0,
        scene_backend="none",
        scene_asr_pad_seconds=0.35,
    )

    jobs = build_whisperseg_jobs(np.zeros(16000 * 12, dtype=np.float32), 16000, 12.0, args)

    assert len(jobs) == 2
    first = jobs[0]
    assert first.start == pytest.approx(1.0)
    assert first.end == pytest.approx(3.0)
    assert first.keep_lo == pytest.approx(1.0)
    assert first.keep_hi == pytest.approx(3.0)
    assert [(r.start, r.end) for r in first.speech] == [
        pytest.approx((0.0, 1.0)),
        pytest.approx((1.4, 2.0)),
    ]

    second = jobs[1]
    assert second.start == pytest.approx(8.0)
    assert second.end == pytest.approx(9.0)
    assert second.keep_lo == pytest.approx(8.0)
    assert second.keep_hi == float("inf")
    assert [(r.start, r.end) for r in second.speech] == [pytest.approx((0.0, 1.0))]


def _whisperseg_merge_args(model, **overrides):
    args = argparse.Namespace(
        whisperseg_model=str(model),
        whisperseg_threshold=0.35,
        whisperseg_max_speech=5.0,
        whisperseg_max_group=6.0,
        whisperseg_chunk_threshold=1.0,
        whisperseg_min_frame_seconds=0.1,
        whisperseg_context_mode="merge",
        whisperseg_context_merge_gap=1.0,
        whisperseg_context_target_seconds=12.0,
        whisperseg_context_after_target_gap=0.5,
        whisperseg_context_hard_max_seconds=20.0,
        scene_asr_pad_seconds=0.35,
        scene_backend="none",
    )
    for key, value in overrides.items():
        setattr(args, key, value)
    return args


def _fake_whisperseg(monkeypatch, tmp_path, segments):
    class FakeWhisperSegVAD:
        def __init__(self, **_kwargs):
            pass

        def segment(self, _audio, _sample_rate):
            return [[SpeechSegment(s, e)] for s, e in segments]

        def cleanup(self):
            pass

    model = tmp_path / "model.onnx"
    model.write_bytes(b"onnx")
    monkeypatch.setattr(whisperseg_vad, "WhisperSegVAD", FakeWhisperSegVAD)
    return model


def test_whisperseg_context_merge_soft_target_breaks_at_next_pause(monkeypatch, tmp_path):
    # Five 4 s frames separated by 1 s pauses. merge_gap 1.0 would greedily merge all of
    # them until hard_max (20 s) forced a mid-speech split after 19 s. With the soft target
    # at 12 s the group instead ends at the first pause past 12 s (after the frame ending
    # at 14 s), so the boundary lands on silence, not a hard cut.
    model = _fake_whisperseg(
        monkeypatch, tmp_path,
        [(0.0, 4.0), (5.0, 9.0), (10.0, 14.0), (15.0, 19.0), (20.0, 24.0)],
    )
    args = _whisperseg_merge_args(model)

    jobs = build_whisperseg_jobs(np.zeros(16000 * 30, dtype=np.float32), 16000, 30.0, args)

    assert len(jobs) == 2
    assert (jobs[0].start, jobs[0].end) == pytest.approx((0.0, 14.0))
    assert (jobs[0].keep_lo, jobs[0].keep_hi) == pytest.approx((0.0, 14.0))
    assert (jobs[1].start, jobs[1].end) == pytest.approx((15.0, 24.0))
    assert jobs[1].keep_hi == float("inf")


def test_whisperseg_context_merge_hard_max_still_splits_continuous_speech(monkeypatch, tmp_path):
    # Sub-after_target_gap pauses (0.2 s) never trigger a soft break, so genuinely
    # continuous speech keeps merging until hard_max (20 s) forces the split.
    segments = [(i * 4.2, i * 4.2 + 4.0) for i in range(6)]  # ~4 s frames, 0.2 s gaps
    model = _fake_whisperseg(monkeypatch, tmp_path, segments)
    args = _whisperseg_merge_args(model)

    jobs = build_whisperseg_jobs(np.zeros(16000 * 40, dtype=np.float32), 16000, 40.0, args)

    spans = [j.end - j.start for j in jobs]
    assert max(spans) <= 20.0 + 1e-6
    assert len(jobs) >= 2  # continuous run was split rather than kept whole


def test_whisperseg_context_merge_does_not_add_scene_padding_to_qwen_jobs(monkeypatch, tmp_path):
    class FakeWhisperSegVAD:
        def __init__(self, **_kwargs):
            pass

        def segment(self, _audio, _sample_rate):
            return [
                [SpeechSegment(10.0, 14.0)],
                [SpeechSegment(15.0, 30.0)],
                [SpeechSegment(40.0, 41.0)],
            ]

        def cleanup(self):
            pass

    model = tmp_path / "model.onnx"
    model.write_bytes(b"onnx")
    monkeypatch.setattr(whisperseg_vad, "WhisperSegVAD", FakeWhisperSegVAD)

    args = argparse.Namespace(
        whisperseg_model=str(model),
        whisperseg_threshold=0.35,
        whisperseg_max_speech=5.0,
        whisperseg_max_group=20.0,
        whisperseg_chunk_threshold=1.0,
        whisperseg_min_frame_seconds=0.1,
        whisperseg_context_mode="merge",
        whisperseg_context_merge_gap=1.0,
        whisperseg_context_target_seconds=18.0,
        whisperseg_context_hard_max_seconds=36.0,
        scene_backend="none",
        scene_asr_pad_seconds=0.35,
    )

    jobs = build_whisperseg_jobs(np.zeros(16000 * 50, dtype=np.float32), 16000, 50.0, args)

    assert len(jobs) == 2
    assert (jobs[0].start, jobs[0].end) == pytest.approx((10.0, 30.0))
    assert [(r.start, r.end) for r in jobs[0].speech] == [
        pytest.approx((0.0, 4.0)),
        pytest.approx((5.0, 20.0)),
    ]
    assert (jobs[1].start, jobs[1].end) == pytest.approx((40.0, 41.0))
    assert [(r.start, r.end) for r in jobs[1].speech] == [pytest.approx((0.0, 1.0))]


def test_build_qwen_jobs_uses_whisperseg_when_vad_chunks_enabled(monkeypatch):
    calls = []
    expected = [ChunkJob(1.0, 2.0, 1.0, 2.0)]

    def fake_build_whisperseg_jobs(audio, samplerate, duration, args):
        calls.append((audio, samplerate, duration, args))
        return expected

    monkeypatch.setattr("transcribe_ja_srt_qwen.build_whisperseg_jobs", fake_build_whisperseg_jobs)
    args = argparse.Namespace(vad_chunks=True, vad_backend="whisperseg")

    jobs, mode = build_qwen_jobs(np.zeros(16000, dtype=np.float32), 16000, 1.0, args)

    assert jobs is expected
    assert mode == "whisperseg"
    assert len(calls) == 1


def test_clip_relative_speech_intersects_and_shifts():
    intervals = [Interval(1.0, 2.0), Interval(5.0, 9.0)]
    regions = _clip_relative_speech(intervals, job_start=4.0, job_end=8.0)
    # 1-2s is outside [4,8]; 5-9s clips to 5-8s -> clip-relative 1-4s
    assert [(r.start, r.end) for r in regions] == [(1.0, 4.0)]


def test_time_anime_job_healthy_passthrough():
    job = ChunkJob(10.0, 20.0, 10.0, 20.0)
    items = [_RawItem(c, i * 0.7, i * 0.7 + 0.5) for i, c in enumerate("あいうえおかきくけこさし")]
    sentinel, recovery, out = _time_anime_job(job, items, _shaping_args())
    assert sentinel["status"] == "OK"
    assert recovery["applied"] is False
    assert out is not items and len(out) == len(items)  # copied, unchanged count


def test_time_anime_job_recovers_collapse_with_vad():
    job = ChunkJob(10.0, 20.0, 10.0, 20.0)  # widened clip duration = 10s
    job.speech = [Interval(1.0, 3.0), Interval(6.0, 9.0)]  # clip-relative speech
    items = [_RawItem(c, 0.0, 0.0) for c in "あいうえおかきくけこさし"]  # zero-position collapse
    sentinel, recovery, out = _time_anime_job(job, items, _shaping_args())
    assert sentinel["status"] == "COLLAPSED"
    assert recovery == {"applied": True, "strategy": "vad_guided"}
    starts = [it.start_time for it in out]
    assert starts == sorted(starts)
    for it in out:  # every item lands inside a clip-relative speech region
        assert (1.0 <= it.start_time <= 3.0) or (6.0 <= it.start_time <= 9.0), it.start_time


def test_time_anime_job_recovers_single_collapsed_source_unit_with_vad():
    text = "前です。大丈夫?次です。"
    job = ChunkJob(10.0, 15.0, 10.0, 15.0)
    job.speech = [Interval(0.2, 4.8)]
    items = [
        _RawItem("前です", 0.2, 1.0),
        _RawItem("大丈夫", 2.0, 2.0),
        _RawItem("次です", 3.0, 4.0),
    ]

    sentinel, recovery, out = _time_anime_job(job, items, _shaping_args(), text)

    assert sentinel["status"] == "COLLAPSED"
    assert "unit_1_zero_span" in sentinel["triggers"]
    assert recovery["strategy"] == "vad_only_local_unit"
    assert "".join(item.text for item in out) == "".join(content_chars(text))
    assert out[0].start_time == pytest.approx(0.2)
    assert out[-1].end_time == pytest.approx(4.8)


def test_anime_local_collapse_does_not_fallback_in_aligner_only_mode():
    text = "前です。大丈夫?次です。"
    job = ChunkJob(10.0, 15.0, 10.0, 15.0)
    job.speech = [Interval(0.2, 4.8)]
    items = [
        _RawItem("前です", 0.2, 1.0),
        _RawItem("大丈夫", 2.0, 2.0),
        _RawItem("次です", 3.0, 4.0),
    ]

    sentinel, recovery, out = _time_anime_job(
        job,
        items,
        _shaping_args(timestamp_mode="aligner_only"),
        text,
    )

    assert anime_local_alignment_collapse_reasons(text, items) == ["unit_1_zero_span"]
    assert sentinel["status"] == "OK"
    assert recovery["applied"] is False
    assert [(item.text, item.start_time, item.end_time) for item in out] == [
        (item.text, item.start_time, item.end_time) for item in items
    ]


def test_time_aligned_job_recovers_qwen_collapse_with_vad():
    job = ChunkJob(100.0, 110.0, 100.0, 110.0)
    job.speech = [Interval(2.0, 6.0)]
    items = [_RawItem(c, 0.0, 0.0) for c in "ありがとうございますまたお願いします"]

    sentinel, recovery, out = _time_aligned_job(job, items, _shaping_args())

    assert sentinel["status"] == "COLLAPSED"
    assert recovery == {"applied": True, "strategy": "vad_guided"}
    assert all(2.0 <= it.start_time <= 6.0 for it in out)


def test_time_anime_job_aligner_only_skips_recovery():
    job = ChunkJob(10.0, 20.0, 10.0, 20.0)
    items = [_RawItem(c, 0.0, 0.0) for c in "あいうえおかきくけこさし"]
    sentinel, recovery, out = _time_anime_job(job, items, _shaping_args(timestamp_mode="aligner_only"))
    assert sentinel["status"] == "COLLAPSED"
    assert recovery["applied"] is False  # aligner_only never redistributes


def test_vad_only_items_distribute_across_speech_regions():
    items = vad_only_items_for_text("あいうえお", 10.0, [Interval(1.0, 3.0), Interval(7.0, 9.0)])
    assert [it.text for it in items] == list("あいうえお")
    assert items[0].start_time == pytest.approx(1.0)
    assert items[-1].end_time == pytest.approx(9.0)
    assert all(it.start_time <= it.end_time for it in items)
    # The silence gap between speech regions remains a real timing gap.
    assert any(items[i + 1].start_time - items[i].end_time > 2.0 for i in range(len(items) - 1))


def test_anime_vad_only_frame_entry_keeps_sentences_whole():
    # Option B: sentence punctuation does NOT split; a short multi-sentence frame
    # stays one cue spanning the whole [1, 6] window.
    entries = anime_vad_only_frame_entry("あ。いいですね。", 1.0, 6.0)
    assert [e.text for e in entries] == ["あ。いいですね。"]
    assert entries[0].start == pytest.approx(1.0)
    assert entries[-1].end == pytest.approx(6.0)


def test_anime_vad_only_frame_entry_strips_leading_ellipsis():
    # Leading … at the frame start is dropped; mid/trailing … is kept. No sentence
    # split, so the frame stays one cue.
    entries = anime_vad_only_frame_entry("…美濃部長です。…はい…", 0.0, 6.0)
    assert len(entries) == 1
    assert entries[0].text == "美濃部長です。…はい…"


def test_anime_vad_only_frame_entry_keeps_ellipsis_run_whole():
    # … is never a split point: a soft-pause ellipsis run stays one cue.
    entries = anime_vad_only_frame_entry("あ…え…もう…", 1.0, 6.0)
    assert len(entries) == 1
    assert entries[0].text == "あ…え…もう…"


def test_anime_vad_only_frame_entry_splits_long_frame_at_comma():
    # A long frame (> 50 content chars) splits at a comma past the threshold and is
    # timed proportionally; short frames never split.
    text = "あ" * 55 + "、" + "い" * 10 + "。"
    entries = anime_vad_only_frame_entry(text, 0.0, 8.0)
    assert len(entries) == 2
    assert entries[0].end == pytest.approx(entries[1].start)
    assert entries[-1].end == pytest.approx(8.0)


def test_anime_vad_only_frame_entry_drops_punctuation_only_frame():
    assert anime_vad_only_frame_entry("…", 1.0, 2.0) == []


def test_wj_regroup_vad_only_split_length_only():
    # Option B: sentence punctuation (。？！) and … do NOT split — short frames stay whole.
    assert wj_regroup_vad_only_split("はい。うん？そう。") == ["はい。うん？そう。"]
    assert wj_regroup_vad_only_split("だめ！ああ…もう") == ["だめ！ああ…もう"]
    assert wj_regroup_vad_only_split("あ、い、う。") == ["あ、い、う。"]
    # Over 50 chars: split at a comma past the threshold.
    long2 = "あ" * 55 + "、" + "い" * 10 + "。"
    assert len(wj_regroup_vad_only_split(long2, comma_min_chars=50, max_chars=80)) == 2
    # A comma-less run past max_chars is hard-cut.
    long3 = "あ" * 90 + "。"
    assert len(wj_regroup_vad_only_split(long3, comma_min_chars=50, max_chars=80)) == 2


def test_entries_from_raw_anime_schema():
    raw = {
        "text_backend": "anime", "timestamp_mode": "aligner_fallback",
        "chunk_seconds": 30.0, "chunk_overlap_seconds": 3.0, "duration": 20.0,
        "context": "",
        "chunks": [{
            "start": 10.0, "end": 18.0, "keep_lo": 10.0, "keep_hi": 18.0,
            "raw_text": "おはようございます", "clean_text": "おはようございます。",
            "speech_regions": [], "recovered_items": [], "sentinel": {}, "recovery": {"applied": False},
            "items": [{"text": c, "start": i * 0.5, "end": i * 0.5 + 0.4}
                      for i, c in enumerate("おはようございます")],
        }],
    }
    entries = entries_from_raw(raw, _shaping_args())
    assert entries and all(isinstance(e, SubtitleEntry) for e in entries)
    # clean_text drove the cue, offset by chunk start (10.0)
    assert entries[0].start >= 10.0
    assert "おはよう" in "".join(e.text for e in entries)


def test_production_metadata_chunks_preserves_raw_speech_regions_on_replay():
    raw = {
        "chunks": [
            {
                "start": 10.0,
                "end": 14.0,
                "clean_text": "こんにちは。",
                "speech_regions": [[0.5, 3.5]],
                "sentinel": {"status": "COLLAPSED"},
                "recovery": {"applied": True, "strategy": "vad_guided"},
            }
        ]
    }

    chunks = production_metadata_chunks(raw, [])

    assert chunks == [
        {
            "start": 10.0,
            "end": 14.0,
            "language": "ja",
            "text": "こんにちは。",
            "segments": 0,
            "seconds": 0.0,
            "speech_regions": [[0.5, 3.5]],
            "sentinel": {"status": "COLLAPSED"},
            "recovery": {"applied": True, "strategy": "vad_guided"},
        }
    ]


def _aligned_raw(text: str, items: list[dict], *, backend: str = "anime") -> dict:
    chunk = {
        "start": 0.0, "end": 8.0, "keep_lo": 0.0, "keep_hi": 8.0,
        "speech_regions": [], "regroup_regions": [], "items": items,
    }
    if backend == "anime":
        chunk.update({"raw_text": text, "clean_text": text})
    else:
        chunk.update({"language": "Japanese", "text": text})
    return {
        "text_backend": backend, "timestamp_mode": "aligner_fallback",
        "chunk_seconds": 30.0, "chunk_overlap_seconds": 3.0, "duration": 8.0,
        "context": "", "chunks": [chunk],
    }


def test_anime_forced_alignment_keeps_one_source_unit_across_aligner_gap():
    text = "一緒にイきましょう…"
    chars = list("一緒にイきましょう")
    items = []
    for i, char in enumerate(chars):
        shift = 2.6 if i >= 5 else 0.0
        items.append({"text": char, "start": i * 0.2 + shift, "end": i * 0.2 + shift + 0.15})

    entries = entries_from_raw(
        _aligned_raw(text, items),
        _shaping_args(text_backend="anime", phrase_max_chars=80),
    )

    assert [e.text for e in entries] == [text]
    assert entries[0].start == pytest.approx(0.0)
    assert entries[0].end > 4.0


def test_anime_forced_alignment_preserves_hard_source_sentence_boundaries():
    text = "大丈夫ですか？はい。"
    chars = list("大丈夫ですかはい")
    items = [
        {"text": char, "start": i * 0.2, "end": i * 0.2 + 0.15}
        for i, char in enumerate(chars)
    ]

    entries = entries_from_raw(
        _aligned_raw(text, items),
        _shaping_args(text_backend="anime", phrase_max_chars=80),
    )

    assert [e.text for e in entries] == ["大丈夫ですか？", "はい。"]


def test_anime_forced_alignment_retains_80_character_safety_cap():
    text = "あ" * 90
    items = [
        {"text": char, "start": i * 0.05, "end": i * 0.05 + 0.04}
        for i, char in enumerate(text)
    ]

    entries = entries_from_raw(
        _aligned_raw(text, items),
        _shaping_args(
            text_backend="anime",
            phrase_max_chars=80,
            collapse_filler_repetition=False,
        ),
    )

    assert [len(e.text) for e in entries] == [80, 10]


def test_qwen_alignment_still_splits_large_internal_gap():
    text = "今日は仕事明日は休み"
    chars = list(text)
    items = []
    for i, char in enumerate(chars):
        shift = 2.5 if i >= 5 else 0.0
        items.append({"text": char, "start": i * 0.2 + shift, "end": i * 0.2 + shift + 0.15})

    entries = entries_from_raw(
        _aligned_raw(text, items, backend="qwen"),
        _shaping_args(text_backend="qwen", phrase_max_chars=80, phrase_max_internal_gap=1.5),
    )

    assert [e.text for e in entries] == ["今日は仕事", "明日は休み"]


@pytest.mark.parametrize(("word_start", "expected"), [
    (3.0, ["開始。", "今日は仕事明日は休み。"]),
    (5.0, ["開始。", "今日は仕事", "明日は休み。"]),
])
def test_qwen_alignment_requires_gap_before_character_duration_cap(word_start, expected):
    raw = _aligned_raw(
        "開始。今日は仕事明日は休み。",
        [
            {"text": "開始", "start": 0.0, "end": 0.4},
            {"text": "今日は仕事", "start": 2.5, "end": 3.0},
            {"text": "明日は休み", "start": word_start, "end": 7.5},
        ],
        backend="qwen",
    )

    entries = entries_from_raw(raw, _shaping_args(
        text_backend="qwen", phrase_max_chars=80, phrase_max_internal_gap=1.5,
    ))

    assert [entry.text for entry in entries] == expected
    assert entries[-1].end == pytest.approx(7.5)


@pytest.mark.parametrize("backend", ["anime", "qwen"])
def test_alignment_claims_short_frame_tail_before_display_floor(backend):
    raw = _aligned_raw(
        "もぐ",
        [{"text": "もぐ", "start": 1.36, "end": 1.60}],
        backend=backend,
    )
    raw["chunks"][0].update({"end": 1.692, "keep_hi": 1.692})

    entries = entries_from_raw(
        raw,
        _shaping_args(
            text_backend=backend,
            phrase_max_chars=80,
            min_duration=0.8,
        ),
    )

    assert [e.text for e in entries] == ["もぐ"]
    assert entries[0].start == pytest.approx(1.36)
    assert entries[0].end == pytest.approx(2.16)


def test_entries_from_raw_anime_vad_only_rebuilds_from_speech_regions():
    raw = {
        "text_backend": "anime", "timestamp_mode": "aligner_fallback",
        "chunk_seconds": 30.0, "chunk_overlap_seconds": 3.0, "duration": 20.0,
        "context": "",
        "chunks": [{
            "start": 10.0, "end": 20.0, "keep_lo": 10.0, "keep_hi": 20.0,
            "raw_text": "おはようございます", "clean_text": "おはようございます。",
            "speech_regions": [[1.0, 4.0]], "raw_items": [], "items": [],
            "recovered_items": [], "sentinel": {}, "recovery": {"applied": False},
        }],
    }
    entries = entries_from_raw(raw, _shaping_args(text_backend="anime", timestamp_mode="vad_only"))
    assert len(entries) == 1
    assert entries[0].start == pytest.approx(10.0)
    assert entries[0].end == pytest.approx(20.0)
    assert entries[0].text == "おはようございます。"


def test_entries_from_raw_qwen_schema_uses_final_items():
    raw = {
        "text_backend": "qwen", "timestamp_mode": "aligner_fallback",
        "chunk_seconds": 30.0, "chunk_overlap_seconds": 3.0, "duration": 20.0,
        "context": "",
        "chunks": [{
            "start": 10.0, "end": 20.0, "keep_lo": 10.0, "keep_hi": 20.0,
            "language": "Japanese", "text": "おはようございます。",
            "speech_regions": [[2.0, 5.0]],
            "raw_items": [{"text": c, "start": 0.0, "end": 0.0} for c in "おはようございます"],
            "recovered_items": [{"text": c, "start": 2.0 + i * 0.2, "end": 2.1 + i * 0.2}
                                for i, c in enumerate("おはようございます")],
            "sentinel": {"status": "COLLAPSED"}, "recovery": {"applied": True, "strategy": "vad_guided"},
            "items": [{"text": c, "start": 2.0 + i * 0.2, "end": 2.1 + i * 0.2}
                      for i, c in enumerate("おはようございます")],
        }],
    }

    entries = entries_from_raw(raw, _shaping_args())

    assert entries
    assert entries[0].start == pytest.approx(12.0)
    assert "おはよう" in "".join(e.text for e in entries)


def test_entries_from_raw_qwen_context_merge_regroups_only_within_frame_regions():
    raw = {
        "text_backend": "qwen", "timestamp_mode": "aligner_fallback",
        "chunk_seconds": 30.0, "chunk_overlap_seconds": 3.0, "duration": 10.0,
        "context": "",
        "chunks": [{
            "start": 0.0, "end": 2.0, "keep_lo": 0.0, "keep_hi": 2.0,
            "language": "Japanese", "text": "あ。い。",
            "regroup_regions": [[0.0, 0.7], [0.7, 2.0]],
            "items": [
                {"text": "あ", "start": 0.0, "end": 0.5},
                {"text": "い", "start": 0.9, "end": 1.4},
            ],
        }],
    }

    entries = entries_from_raw(raw, _shaping_args(
        text_backend="qwen",
        phrase_max_chars=80,
        phrase_max_internal_gap=1.5,
    ))

    assert [e.text for e in entries] == ["あ。", "い。"]


def test_entries_from_raw_qwen_vad_only_rebuilds_from_speech_regions():
    raw = {
        "text_backend": "qwen", "timestamp_mode": "aligner_fallback",
        "chunk_seconds": 30.0, "chunk_overlap_seconds": 3.0, "duration": 20.0,
        "context": "",
        "chunks": [{
            "start": 10.0, "end": 20.0, "keep_lo": 10.0, "keep_hi": 20.0,
            "language": "Japanese", "text": "おはようございます。",
            "speech_regions": [[1.0, 4.0]],
            "raw_items": [{"text": c, "start": 0.0, "end": 0.0} for c in "おはようございます"],
            "items": [{"text": c, "start": 6.0 + i * 0.2, "end": 6.1 + i * 0.2}
                      for i, c in enumerate("おはようございます")],
        }],
    }

    entries = entries_from_raw(raw, _shaping_args(timestamp_mode="vad_only"))

    assert entries
    assert entries[0].start == pytest.approx(11.0)
    assert entries[-1].end <= 14.0 + 1e-6
    assert "おはよう" in "".join(e.text for e in entries)


def test_transcribe_qwen_vad_only_skips_forced_aligner_and_uses_speech_regions(monkeypatch, tmp_path):
    calls = {}

    class FakeQwenModel:
        def __init__(self):
            self.max_new_tokens = 256
            self.generation_config = types.SimpleNamespace()

        @classmethod
        def from_pretrained(cls, *args, **kwargs):
            calls["from_pretrained"] = kwargs
            return cls()

        def transcribe(self, *, audio, context, language, return_time_stamps):
            calls["return_time_stamps"] = return_time_stamps
            assert return_time_stamps is False
            return [types.SimpleNamespace(text="おはようございます。", language="Japanese", time_stamps=None)]

    monkeypatch.setitem(sys.modules, "qwen_asr", types.SimpleNamespace(Qwen3ASRModel=FakeQwenModel))
    monkeypatch.setattr(
        "transcribe_ja_srt_qwen.load_full_audio",
        lambda _path: (np.zeros(16000 * 20, dtype=np.float32), 16000),
    )
    job = ChunkJob(10.0, 14.0, 10.0, 14.0)
    job.speech = [Interval(1.0, 3.0)]
    monkeypatch.setattr("transcribe_ja_srt_qwen.build_qwen_jobs", lambda *_args: ([job], "whisperseg"))

    args = _shaping_args(
        audio=tmp_path / "audio.wav",
        model=tmp_path / "qwen",
        forced_aligner=tmp_path / "aligner",
        dtype="float32",
        device="cpu",
        batch_size=1,
        max_new_tokens=256,
        max_tokens_per_second=0.0,
        min_tokens_floor=64,
        repetition_penalty=1.0,
        chunk_seconds=30.0,
        chunk_overlap_seconds=3.0,
        vad_backend="whisperseg",
        scene_backend="none",
        vad_pad_seconds=0.2,
        vad_pre_context_seconds=0.0,
        vad_post_context_seconds=0.5,
        vad_max_leading_silence=0.5,
        context="",
        no_default_context=True,
        language="Japanese",
        timestamp_mode="vad_only",
        stepdown=False,
    )

    entries, _chunks, raw = transcribe_qwen(args)

    assert calls["from_pretrained"]["forced_aligner"] is None
    assert calls["from_pretrained"]["forced_aligner_kwargs"] is None
    assert calls["return_time_stamps"] is False
    assert entries
    assert entries[0].start == pytest.approx(11.0)
    assert entries[-1].end <= 13.0 + 1e-6
    assert raw["chunks"][0]["sentinel"] == {"status": "N/A", "reason": "vad_only"}
    assert raw["chunks"][0]["recovery"] == {"applied": False, "strategy": "vad_only"}
    assert raw["chunks"][0]["raw_items"] == []
    assert raw["chunks"][0]["items"]


def test_collapse_repeated_phrases_tames_runaway_only():
    # runaway repetition collapses to `keep` copies (default 2)
    assert collapse_repeated_phrases("行く" * 7 + "。") == "行く行く。"
    assert collapse_repeated_phrases("だめ" * 4 + "だ。") == "だめだめだ。"
    assert collapse_repeated_phrases("気持ちいい" * 5) == "気持ちいい" * 2
    assert collapse_repeated_phrases("あ" * 6) == "ああ"  # single-char flood (len-1 unit)
    # genuine 2-3x emphasis and normal text are untouched (threshold 4)
    assert collapse_repeated_phrases("行く行く。") == "行く行く。"
    assert collapse_repeated_phrases("行く行く行く。") == "行く行く行く。"
    assert collapse_repeated_phrases("普通の文です。") == "普通の文です。"
    # knobs
    assert collapse_repeated_phrases("行く" * 7, threshold=4, keep=1) == "行く"
    assert collapse_repeated_phrases("行く" * 3, threshold=3, keep=2) == "行く行く"


def test_reframe_collapsed_jobs_preserves_outer_keep_window(monkeypatch):
    """Step-down re-frame: sub-jobs use absolute coords and inherit the collapsed job's
    outer keep window at the first/last edge, with interior boundaries their own frames."""
    class _Seg:
        def __init__(self, start, end):
            self.start, self.end = start, end

    class _FakeVAD:
        def __init__(self, **kwargs):
            pass

        def segment(self, clip, sample_rate):
            # two sub-frames inside the collapsed 10s clip: [0.5,3.0] and [4.0,6.0]
            return [[_Seg(0.5, 3.0)], [_Seg(4.0, 6.0)]]

        def cleanup(self):
            pass

    created = {}

    def make_vad(**kw):
        created.update(kw)
        return _FakeVAD()

    monkeypatch.setattr(whisperseg_vad, "WhisperSegVAD", make_vad)
    monkeypatch.setattr(whisperseg_vad, "resolve_model_path", lambda p: p)

    job = ChunkJob(10.0, 20.0, 10.0, float("inf"))  # last frame → keep_hi open
    args = _shaping_args(
        whisperseg_model="x.onnx", whisperseg_threshold=0.35, whisperseg_max_speech=5.0,
        whisperseg_max_group=6.0, whisperseg_chunk_threshold=1.0,
        whisperseg_min_frame_seconds=0.1, stepdown_fallback_group=3.0,
        whisperseg_hard_max_speech=8.0, whisperseg_soft_split_lookback=1.0,
    )
    subs = reframe_collapsed_jobs(np.zeros(16000 * 20, dtype=np.float32), 16000, [job], args)

    assert len(subs) == 2
    assert subs[0].start == pytest.approx(10.5)   # 10.0 + 0.5, absolute
    assert subs[1].end == pytest.approx(16.0)     # 10.0 + 6.0
    assert subs[0].keep_lo == 10.0                # first sub inherits job.keep_lo
    assert subs[1].keep_hi == float("inf")        # last sub inherits job.keep_hi (open)
    assert subs[0].keep_hi == pytest.approx(13.0)  # interior boundary = own frame end
    assert subs[1].keep_lo == pytest.approx(14.0)  # interior boundary = own frame start
    # speech stored clip-relative to each sub-frame
    assert subs[0].speech[0].start == pytest.approx(0.0)
    assert created["hard_max_speech_duration_s"] == 3.0


def test_entries_from_raw_skips_superseded_stepdown_chunk():
    """--from-raw must drop a collapsed chunk that step-down replaced, so replay matches
    the live pipeline (which removed the collapsed cues). The superseded chunk carries
    well-timed items on purpose: without the skip it would emit cues, proving the skip."""
    raw = {
        "text_backend": "qwen", "timestamp_mode": "aligner_fallback",
        "chunk_seconds": 30.0, "chunk_overlap_seconds": 3.0, "duration": 20.0,
        "context": "",
        "chunks": [
            {  # original collapsed frame, replaced by step-down
                "start": 10.0, "end": 20.0, "keep_lo": 10.0, "keep_hi": 20.0,
                "language": "Japanese", "text": "だめだめまた", "pass": "main",
                "superseded_by_stepdown": True,
                "items": [{"text": c, "start": 1.0 + i * 0.2, "end": 1.1 + i * 0.2}
                          for i, c in enumerate("だめだめまた")],
            },
            {  # tighter step-down re-frame
                "start": 12.0, "end": 15.0, "keep_lo": 12.0, "keep_hi": 15.0,
                "language": "Japanese", "text": "ただいま", "pass": "stepdown",
                "items": [{"text": c, "start": 0.5 + i * 0.2, "end": 0.6 + i * 0.2}
                          for i, c in enumerate("ただいま")],
            },
        ],
    }

    entries = entries_from_raw(raw, _shaping_args())
    joined = "".join(e.text for e in entries)

    assert "だめ" not in joined  # superseded chunk skipped despite well-timed items
    assert "ただいま" in joined  # step-down cues kept


def test_entries_from_raw_qwen_aligner_only_uses_raw_items():
    raw = {
        "text_backend": "qwen", "timestamp_mode": "aligner_fallback",
        "chunk_seconds": 30.0, "chunk_overlap_seconds": 3.0, "duration": 20.0,
        "context": "",
        "chunks": [{
            "start": 10.0, "end": 20.0, "keep_lo": 10.0, "keep_hi": 20.0,
            "language": "Japanese", "text": "おはようございます。",
            "raw_items": [{"text": c, "start": 1.0 + i * 0.1, "end": 1.05 + i * 0.1}
                          for i, c in enumerate("おはようございます")],
            "items": [{"text": c, "start": 2.0 + i * 0.2, "end": 2.1 + i * 0.2}
                      for i, c in enumerate("おはようございます")],
        }],
    }

    entries = entries_from_raw(raw, _shaping_args(timestamp_mode="aligner_only"))

    assert entries
    assert entries[0].start == pytest.approx(11.0)


# ---- anime ellipsis-soft sentence splitting ----

def test_split_units_no_longer_splits_on_ellipsis():
    # WJ-aligned punctuation: … is not a sentence end for either backend, so a
    # short line stays whole instead of shattering at every ellipsis.
    assert split_into_units("会長、やめて…て…", 26) == ["会長、やめて…て…"]


def test_split_units_ellipsis_soft_keeps_line_whole():
    # anime backend: … is not a hard end; a short line stays one cue.
    assert split_into_units("会長、やめて…て…", 26, ellipsis_hard=False) == ["会長、やめて…て…"]


def test_split_units_ellipsis_soft_still_hard_breaks_on_period():
    assert split_into_units("はい。うん。", 26, ellipsis_hard=False) == ["はい。", "うん。"]


def test_split_units_ellipsis_soft_breaks_overlong_at_ellipsis():
    long = "あ" * 20 + "…" + "い" * 20  # 41 content chars, over max_chars=26
    out = split_into_units(long, 26, ellipsis_hard=False)
    assert len(out) >= 2
    assert out[0].endswith("…")  # soft-cut landed on the …


def test_repeat_filter_preserves_numeric_values():
    for amount in ("10000円", "５００００円", "12121212円", "1,000,000,000,000円"):
        assert collapse_repeated_phrases(amount) == amount


def test_nearby_genuine_cues_survive_even_with_identical_frame_text():
    from transcribe_ja_srt_qwen import drop_same_start_piles

    first = anime_vad_only_frame_entry("そう。", 1.0, 1.04)[0]
    second = anime_vad_only_frame_entry("そう。", 1.04, 4.54)[0]
    assert [e.text for e in drop_same_start_piles([first, second])] == ["そう。", "そう。"]
    first = SubtitleEntry(1, 1.04, "先。")
    second = SubtitleEntry(1.04, 4.54, "後ろの長い文章。")
    assert drop_same_start_piles([first, second]) == [first, second]


def test_qwen_skipped_symbols_preserve_next_sentence_and_its_timing():
    entries = aligned_entries("前♪。次。", [("前", 0.2, 0.3), ("次", 1, 1.1)])
    assert [(e.text, e.start) for e in entries] == [("前♪。", 0.2), ("次。", 1)]
    assert entries[0].end == pytest.approx(0.3)


@pytest.mark.parametrize("backend", ["anime", "qwen"])
def test_only_exclusively_owned_frame_keeps_grid_overrun(backend):
    raw = _aligned_raw("最後。", [{"text": "最後", "start": 2, "end": 2.04}], backend=backend)
    chunk = raw["chunks"][0]
    chunk.update(end=2., keep_hi=2.)
    args = _shaping_args(text_backend=backend, phrase_max_chars=80, timestamp_mode="aligner_only")
    assert [e.text for e in entries_from_raw(raw, args)] == ["最後。"]
    chunk["end"] = 3.0  # Same ownership boundary, but another tile owns its right context.
    assert entries_from_raw(raw, args) == []


def test_quiet_hysteresis_band_keeps_speech_and_padding_does_not_hide_gap():
    vad = whisperseg_vad.WhisperSegVAD("unused.onnx", threshold=.35)
    probs = np.r_[np.ones(20), 0, np.full(100, .25), 0, np.ones(20)]
    spans = vad._probs_to_segments(probs, len(probs) * .02)
    assert len(spans) == 1
    assert spans[0].end == pytest.approx(len(probs) * .02)
    probs = np.r_[np.ones(50), np.zeros(40), np.ones(50)]
    spans = vad._probs_to_segments(probs, len(probs) * .02)
    assert len(group_segments(spans, 10, .5)) == 2


def test_qwen_oom_and_empty_stepdown_preserve_live_and_replayed_cues(monkeypatch, tmp_path):
    import torch
    import transcribe_ja_srt_qwen as asr

    events = []
    jobs = [ChunkJob(0, 2, 0, 2), ChunkJob(2, 4, 2, 4)]

    class Model:
        generation_config = types.SimpleNamespace()

        @classmethod
        def from_pretrained(cls, *args, **kwargs):
            events.append("load")
            return cls()

        def transcribe(self, *, audio, **kwargs):
            events.append(len(audio))
            if len(audio) > 1:
                raise torch.cuda.OutOfMemoryError("test batch")
            return [types.SimpleNamespace(text="明日。", language="Japanese",
                                          time_stamps=types.SimpleNamespace(items=[_RawItem("明日", .1, .6)]))]

    def frame(*_):
        events.append("frame")
        return jobs, "whisperseg"

    monkeypatch.setitem(sys.modules, "qwen_asr", types.SimpleNamespace(Qwen3ASRModel=Model))
    monkeypatch.setattr(asr, "load_full_audio", lambda _: (np.zeros(64000, dtype=np.float32), 16000))
    monkeypatch.setattr(asr, "build_qwen_jobs", frame)
    monkeypatch.setattr(asr, "_time_aligned_job", lambda job, items, args: ({"status": "COLLAPSED"}, {}, items))
    monkeypatch.setattr(asr, "reframe_collapsed_jobs", lambda *args: [])
    args = asr.build_parser().parse_args([str(tmp_path / "audio.wav"), str(tmp_path / "out.srt"),
                                          "--batch-size", "2", "--stepdown"])
    asr.normalize_runtime_args(args)
    entries, _, raw = transcribe_qwen(args)
    assert events == ["frame", "load", 2, 1, 1]
    assert [e.text for e in entries] == ["明日。", "明日。"]
    assert entries_from_raw(raw, args) == entries


def test_qwen_unaligned_suffix_preserves_multiple_sentences_in_source_order():
    raw = _aligned_raw("前。大丈夫。明日。", [{"text": "前", "start": .1, "end": .3}], backend="qwen")
    entries = entries_from_raw(raw, _shaping_args(text_backend="qwen", phrase_max_chars=3))
    assert "".join(entry.text for entry in entries) == "前。大丈夫。明日。"
    assert all(entry.end > entry.start for entry in entries)


def test_vad_only_exact_boundary_starts_in_next_speech_region():
    items = vad_only_items_for_text("あい", 3, [Interval(0, 1), Interval(2, 3)])
    assert [(i.start_time, i.end_time) for i in items] == [(0, 1), (2, 3)]


def test_split_segment_does_not_include_token_past_duration_budget():
    from transcribe_ja_srt_qwen import _split_segment

    tokens = [("あ", 0, .5, False), ("い", .6, 1.1, False)]
    assert _split_segment(tokens, 80, 1) == [[tokens[0]], [tokens[1]]]


def test_replay_infers_anime_and_vad_only_from_dump(monkeypatch, tmp_path):
    import json

    raw = _aligned_raw("前。次。", [], backend="anime")
    raw["timestamp_mode"] = "vad_only"
    dump = tmp_path / "raw.json"
    dump.write_text(json.dumps(raw), encoding="utf-8")
    output = tmp_path / "out.srt"
    monkeypatch.setattr(sys, "argv", ["transcribe", "unused.wav", str(output), "--from-raw", str(dump)])
    transcribe_main()
    assert output.read_text(encoding="utf-8").count("-->") == 1
    assert "前。次。" in output.read_text(encoding="utf-8")


def test_mixed_stepdown_keeps_cues_in_empty_subframe_and_raw_replay(monkeypatch):
    import transcribe_ja_srt_qwen as asr

    def result(text, items):
        return types.SimpleNamespace(text=text, language="Japanese", time_stamps=types.SimpleNamespace(items=items))

    batches = iter([
        [result("前半台詞。後半台詞。", [_RawItem("前半台詞", .1, .8), _RawItem("後半台詞", 2.5, 3.2)])],
        [result("訂正台詞。", [_RawItem("訂正台詞", .1, .8)]), result("", [])],
    ])
    model = types.SimpleNamespace(generation_config=types.SimpleNamespace(), transcribe=lambda **_: next(batches))
    factory = types.SimpleNamespace(from_pretrained=lambda *args, **kwargs: model)
    monkeypatch.setitem(sys.modules, "qwen_asr", types.SimpleNamespace(Qwen3ASRModel=factory))
    monkeypatch.setattr(asr, "load_full_audio", lambda _: (np.zeros(64000, dtype=np.float32), 16000))
    monkeypatch.setattr(asr, "build_qwen_jobs", lambda *_: ([ChunkJob(0, 4, 0, 4)], "whisperseg"))
    monkeypatch.setattr(asr, "_time_aligned_job", lambda job, items, args: ({"status": "COLLAPSED"}, {}, items))
    monkeypatch.setattr(asr, "reframe_collapsed_jobs", lambda *_: [
        ChunkJob(0, 2, 0, 2, retry_parent=0), ChunkJob(2, 4, 2, 4, retry_parent=0),
    ])
    args = asr.build_parser().parse_args(["audio.wav", "out.srt", "--phrase-max-chars", "4", "--stepdown"])
    asr.normalize_runtime_args(args)
    entries, chunks, raw = transcribe_qwen(args)
    assert [e.text for e in entries] == ["訂正台詞。", "後半台詞。"]
    assert asr.entries_from_raw(raw, args) == entries
    assert sum(chunk["segments"] for chunk in asr.production_metadata_chunks(raw, chunks)) == 2


def test_partial_stepdown_replaces_only_covered_subframe_and_preserves_later_cues(monkeypatch):
    import transcribe_ja_srt_qwen as asr

    def result(text, items):
        return types.SimpleNamespace(text=text, language="Japanese", time_stamps=types.SimpleNamespace(items=items))

    batches = iter([
        [result("前半台詞。後半台詞。", [_RawItem("前半台詞", 0.5, 1.5), _RawItem("後半台詞", 5.0, 7.0)])],
        [result("訂正前半。", [_RawItem("訂正前半", 0.5, 1.5)])],
    ])
    model = types.SimpleNamespace(generation_config=types.SimpleNamespace(), transcribe=lambda **_: next(batches))
    factory = types.SimpleNamespace(from_pretrained=lambda *args, **kwargs: model)
    monkeypatch.setitem(sys.modules, "qwen_asr", types.SimpleNamespace(Qwen3ASRModel=factory))
    monkeypatch.setattr(asr, "load_full_audio", lambda _: (np.zeros(16000 * 8, dtype=np.float32), 16000))
    monkeypatch.setattr(asr, "build_qwen_jobs", lambda *_: ([ChunkJob(0.0, 8.0, 0.0, 8.0)], "whisperseg"))
    monkeypatch.setattr(asr, "_time_aligned_job", lambda job, items, args: ({"status": "COLLAPSED"}, {}, items))
    monkeypatch.setattr(asr, "reframe_collapsed_jobs", lambda *_: [ChunkJob(0.0, 2.0, 0.0, 2.0, retry_parent=0)])
    args = asr.build_parser().parse_args(["audio.wav", "out.srt", "--phrase-max-chars", "4", "--stepdown"])
    asr.normalize_runtime_args(args)
    entries, chunks, raw = transcribe_qwen(args)
    assert [e.text for e in entries] == ["訂正前半。", "後半台詞。"]
    assert asr.entries_from_raw(raw, args) == entries
    assert sum(chunk["segments"] for chunk in asr.production_metadata_chunks(raw, chunks)) == 2


def test_transcribe_qwen_batches_in_chronological_order(monkeypatch):
    import transcribe_ja_srt_qwen as asr

    seen_batches: list[list[float]] = []
    texts_by_len = {16000: "短い。", 48000: "長い台詞。", 32000: "中くらい。"}

    def fake_transcribe(*, audio, language, return_time_stamps, context):
        seen_batches.append([round(len(clip) / float(sr), 1) for clip, sr in audio])
        out = []
        for clip, _sr in audio:
            text = texts_by_len[len(clip)]
            out.append(types.SimpleNamespace(
                text=text,
                language="Japanese",
                time_stamps=types.SimpleNamespace(items=[_RawItem(text[:-1], 0.1, 0.6)]),
            ))
        return out

    model = types.SimpleNamespace(generation_config=types.SimpleNamespace(), transcribe=fake_transcribe)
    factory = types.SimpleNamespace(from_pretrained=lambda *args, **kwargs: model)
    monkeypatch.setitem(sys.modules, "qwen_asr", types.SimpleNamespace(Qwen3ASRModel=factory))
    monkeypatch.setattr(asr, "load_full_audio", lambda _: (np.zeros(16000 * 10, dtype=np.float32), 16000))
    jobs = [
        ChunkJob(0.0, 1.0, 0.0, 1.0),
        ChunkJob(2.0, 5.0, 2.0, 5.0),
        ChunkJob(6.0, 8.0, 6.0, 8.0),
    ]
    monkeypatch.setattr(asr, "build_qwen_jobs", lambda *_: (jobs, "whisperseg"))
    args = asr.build_parser().parse_args(["audio.wav", "out.srt", "--batch-size", "2"])
    asr.normalize_runtime_args(args)
    entries, chunks, raw = transcribe_qwen(args)

    assert seen_batches == [[1.0, 3.0], [2.0]]
    assert [e.text for e in entries] == ["短い。", "長い台詞。", "中くらい。"]
    assert [(c.start, c.end) for c in chunks] == [(0.0, 1.0), (2.0, 5.0), (6.0, 8.0)]
    assert [(c["start"], c["end"]) for c in raw["chunks"]] == [(0.0, 1.0), (2.0, 5.0), (6.0, 8.0)]
    assert asr.entries_from_raw(raw, args) == entries


def test_transcribe_anime_batches_in_chronological_order(monkeypatch):
    import transcribe_ja_srt_qwen as asr

    seen_gen_batches: list[list[float]] = []
    seen_align_batches: list[list[float]] = []
    texts_by_len = {16000: "短い。", 48000: "長い台詞。", 32000: "中くらい。"}

    class FakeTensor:
        def __init__(self, lengths):
            self.lengths = lengths

        def to(self, *_args, **_kwargs):
            return self

    class FakeProcessor:
        @classmethod
        def from_pretrained(cls, *_args, **_kwargs):
            return cls()

        def __call__(self, clips, **_kwargs):
            lengths = [len(c) for c in clips]
            seen_gen_batches.append([round(n / 16000.0, 1) for n in lengths])
            return types.SimpleNamespace(input_features=FakeTensor(lengths))

        def batch_decode(self, ids, **_kwargs):
            return [texts_by_len[n] for n in ids]

    class FakeWhisperModel:
        @classmethod
        def from_pretrained(cls, *_args, **_kwargs):
            return cls()

        def to(self, *_args, **_kwargs):
            return self

        def generate(self, *, input_features, **_kwargs):
            return list(input_features.lengths)

    class FakeAligner:
        @classmethod
        def from_pretrained(cls, *_args, **_kwargs):
            return cls()

        def align(self, *, audio, text, language):
            seen_align_batches.append([round(len(clip) / float(sr), 1) for clip, sr in audio])
            return [
                types.SimpleNamespace(items=[_RawItem(t[:-1], 0.1, 0.6)])
                for t in text
            ]

    from contextlib import nullcontext

    fake_torch = types.SimpleNamespace(
        float16="float16",
        float32="float32",
        bfloat16="bfloat16",
        cuda=types.SimpleNamespace(is_available=lambda: False, OutOfMemoryError=RuntimeError),
        no_grad=nullcontext,
    )
    monkeypatch.setitem(sys.modules, "torch", fake_torch)
    monkeypatch.setitem(
        sys.modules,
        "transformers",
        types.SimpleNamespace(
            WhisperForConditionalGeneration=FakeWhisperModel,
            WhisperProcessor=FakeProcessor,
        ),
    )
    qwen_pkg = types.ModuleType("qwen_asr")
    qwen_pkg.__path__ = []
    qwen_inf = types.ModuleType("qwen_asr.inference")
    qwen_inf.__path__ = []
    qwen_fa = types.ModuleType("qwen_asr.inference.qwen3_forced_aligner")
    qwen_fa.Qwen3ForcedAligner = FakeAligner
    monkeypatch.setitem(sys.modules, "qwen_asr", qwen_pkg)
    monkeypatch.setitem(sys.modules, "qwen_asr.inference", qwen_inf)
    monkeypatch.setitem(sys.modules, "qwen_asr.inference.qwen3_forced_aligner", qwen_fa)
    monkeypatch.setattr(asr, "load_full_audio", lambda _: (np.zeros(16000 * 10, dtype=np.float32), 16000))
    jobs = [
        ChunkJob(0.0, 1.0, 0.0, 1.0),
        ChunkJob(2.0, 5.0, 2.0, 5.0),
        ChunkJob(6.0, 8.0, 6.0, 8.0),
    ]
    monkeypatch.setattr(asr, "build_whisperseg_jobs", lambda *_: jobs)
    args = asr.build_parser().parse_args([
        "audio.wav", "out.srt", "--text-backend", "anime", "--batch-size", "2", "--device", "cpu",
    ])
    asr.normalize_runtime_args(args)
    entries, chunks, raw = asr.transcribe_anime(args)

    assert seen_gen_batches == [[1.0, 3.0], [2.0]]
    assert seen_align_batches == [[1.0, 3.0], [2.0]]
    assert [e.text for e in entries] == ["短い。", "長い台詞。", "中くらい。"]
    assert [(c.start, c.end) for c in chunks] == [(0.0, 1.0), (2.0, 5.0), (6.0, 8.0)]
    assert [(c["start"], c["end"]) for c in raw["chunks"]] == [(0.0, 1.0), (2.0, 5.0), (6.0, 8.0)]
    assert asr.entries_from_raw(raw, args) == entries


def test_transcribe_anime_skips_aligner_load_when_no_speech_clips(monkeypatch):
    import transcribe_ja_srt_qwen as asr

    monkeypatch.setattr(asr, "load_full_audio", lambda _: (np.zeros(16000, dtype=np.float32), 16000))
    args = asr.build_parser().parse_args([
        "audio.wav", "out.srt", "--text-backend", "anime", "--device", "cpu",
    ])
    asr.normalize_runtime_args(args)
    entries, chunks, raw = asr.transcribe_anime(
        args,
        prepared_jobs=([], "whisperseg"),
        prepared_text=([], 0, 0.0, None),
        aligner_for_file=lambda _a: pytest.fail("Should not load aligner when there are no speech clips"),
    )
    assert entries == []
    assert chunks == []
    assert raw["text_batch_splits"] == 0


def test_qwen_short_reply_survives_final_overlap_trim():
    from transcribe_ja_srt_qwen import finalize_qwen_entries

    raw = _aligned_raw("待って。", [{"text": "待って", "start": 1.76, "end": 2.0}], backend="qwen")
    raw["chunks"][0].update(end=2.0, keep_hi=2.0)
    second = _aligned_raw("どうしたの？", [{"text": "どうしたの", "start": 0, "end": 1.2}], backend="qwen")
    second["chunks"][0].update(start=2.0, keep_lo=2.0)
    raw["chunks"].extend(second["chunks"])
    cues = entries_from_raw(raw, _shaping_args(text_backend="qwen", min_duration=0.8))
    args = _finalize_args("--min-cue-seconds", "0.3")
    result = finalize_qwen_entries(cues, args)
    assert [c.text for c in result] == ["待って。", "どうしたの？"]
    assert result[0].end == result[1].start == 2.0
    for noise in ("あ…", "…", "♪"):
        cues = [SubtitleEntry(0, 0.8, noise), SubtitleEntry(0.1, 1.0, "次。")]
        assert [e.text for e in finalize_qwen_entries(cues, args)] == ["次。"]


@pytest.mark.parametrize("cap", [8.0, 4.0])
def test_scene_reconciliation_limits_continuous_speech_without_gaps(cap):
    groups = _reconcile_semantic_scene_groups(
        [(0, [SpeechSegment(12.7, 20.35, "audio_end", 13.0, 20.35)]),
         (1, [SpeechSegment(19.65, 27.3, "silence", 19.65, 27.0)])],
        max_group_duration_s=10.0, chunk_threshold_s=0.5, hard_max_speech_s=cap,
    )
    assert groups[0][0].start == 12.7 and groups[-1][-1].end == 27.3
    assert all(group[-1].speech_end - group[0].speech_start <= cap for group in groups)
    for first, second in zip(groups, groups[1:]):
        assert first[-1].end == second[0].start
        assert first.right_boundary_reason == second.left_boundary_reason == "hard_max_speech"
