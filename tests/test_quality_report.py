import json
import wave
from types import SimpleNamespace

from quality_report import (
    Entry,
    adjacent_duplicate_candidates,
    build_report,
    parse_srt,
    percentile,
    possible_japanese_text_left,
    reference_recall,
    reference_segments,
)
from transcribe_ja_srt_qwen import ChunkResult, production_metadata_chunks


def test_percentile():
    assert percentile([], 0.5) == 0.0
    assert percentile([1, 2, 3, 4, 5], 0.5) == 3
    assert percentile([1, 2, 3, 4], 0.5) == 2.5


def test_parse_srt_skips_blocks_without_timecode(tmp_path):
    path = tmp_path / "x.srt"
    path.write_text(
        "1\n00:00:01,000 --> 00:00:02,000\nhello\n\n"
        "2\nnotatimecode\nbad\n",
        encoding="utf-8",
    )
    entries = parse_srt(path)
    assert len(entries) == 1
    assert entries[0].text == "hello"
    assert entries[0].start == 1.0
    assert entries[0].end == 2.0


def test_parse_srt_accepts_timecode_settings(tmp_path):
    path = tmp_path / "settings.srt"
    path.write_text(
        "1\n00:00:01,000 --> 00:00:02,500 position:50%\nhello\n\n",
        encoding="utf-8",
    )

    entries = parse_srt(path)

    assert len(entries) == 1
    assert entries[0].start == 1.0
    assert entries[0].end == 2.5


def test_parse_srt_missing_file_returns_empty(tmp_path):
    assert parse_srt(tmp_path / "missing.srt") == []


def test_adjacent_duplicate_candidates_flags_zh_dup_when_ja_differs():
    ja = [Entry("1", 0, 1, "A"), Entry("2", 1, 2, "B")]
    zh = [Entry("1", 0, 1, "译"), Entry("2", 1, 2, "译")]
    candidates = adjacent_duplicate_candidates(ja, zh)
    assert len(candidates) == 1


def test_adjacent_duplicate_candidates_ignores_when_ja_also_duplicates():
    ja = [Entry("1", 0, 1, "A"), Entry("2", 1, 2, "A")]
    zh = [Entry("1", 0, 1, "译"), Entry("2", 1, 2, "译")]
    assert adjacent_duplicate_candidates(ja, zh) == []


def test_adjacent_duplicate_check_ignores_trailing_stops_but_keeps_questions():
    ja = [Entry("1", 0, 1, "ん、"), Entry("2", 1, 2, "ん。"), Entry("3", 2, 3, "ん？")]
    zh = [Entry(e.index, e.start, e.end, "嗯。") for e in ja]
    assert adjacent_duplicate_candidates(ja, zh) == ["2->3: zh duplicate while ja differs"]


def test_duplicate_check_excludes_ambiguous_ids_on_both_sides():
    ja = [Entry("1", 0, 1, "A"), Entry("2", 1, 2, "B")]
    zh = [Entry("1", 0, 1, "译"), Entry("2", 1, 2, "译")]
    assert adjacent_duplicate_candidates([*ja, ja[1]], zh) == []
    assert adjacent_duplicate_candidates(ja, [*zh, zh[1]]) == []


def test_possible_japanese_text_left_flags_kana_and_non_simplified_cjk():
    entries = [
        Entry("1", 0, 1, "这里是简体中文，双方状态很好，争取写清楚，保持安静，回到旧地方"),
        Entry("2", 1, 2, "関係者？"),
        Entry("3", 2, 3, "こんにちは"),
    ]

    candidates = possible_japanese_text_left(entries)

    assert [(item.index, reason) for item, reason in candidates] == [
        ("2", "non_simplified_cjk"),
        ("3", "kana"),
    ]


def _report_args(tmp_path):
    return SimpleNamespace(
        ja_srt=None,
        zh_srt=None,
        audio=None,
        qwen_metadata=None,
        reference_srt=[],
        vad_backend="auto",
        whisperseg_model="models/whisperseg/model.onnx",
        whisperseg_max_speech=5.0,
        whisperseg_max_group=5.0,
        whisperseg_chunk_threshold=0.5,
        whisperseg_threshold=0.35,
        whisperseg_min_frame_seconds=0.1,
        min_gap_seconds=10.0,
        min_speech_seconds=2.0,
        subtitle_pad_seconds=0.5,
        max_samples=20,
    )


def test_build_report_lists_possible_japanese_or_traditional_left(tmp_path):
    zh = tmp_path / "zh.srt"
    zh.write_text(
        "1\n00:00:01,000 --> 00:00:02,000\n関係者？\n\n"
        "2\n00:00:03,000 --> 00:00:04,000\n你好\n\n",
        encoding="utf-8",
    )
    args = _report_args(tmp_path)
    args.zh_srt = zh

    report = build_report(args)

    assert "possible_japanese_or_traditional_left: 1" in report
    assert "possible non_simplified_cjk at 1" in report


def test_build_report_lists_qwen_metadata(tmp_path):
    qwen_meta = tmp_path / "sample.ja.srt.meta.json"
    qwen_meta.write_text(
        """{
          "mode": "vad",
          "vad_chunks": true,
          "vad_threshold": 0.1,
          "batch_size": 24,
          "entries": 3,
          "elapsed_seconds": 120.0,
          "chunks": [
            {"start": 0.0, "end": 10.0, "text": "こんにちは", "segments": 2, "seconds": 4.0},
            {"start": 20.0, "end": 25.0, "text": "", "segments": 0, "seconds": 2.0}
          ]
        }""",
        encoding="utf-8",
    )
    args = _report_args(tmp_path)
    args.qwen_metadata = qwen_meta

    report = build_report(args)

    assert "[Qwen ASR Metadata]" in report
    assert "mode: vad" in report
    assert "vad_threshold: 0.1" in report
    assert "chunk_count: 2" in report
    assert "empty_text_chunks: 1" in report
    assert "segments_from_chunks: 2" in report
    assert "entries_after_postprocess: 3" in report


def test_build_report_can_use_metadata_speech_regions_for_audio_gaps(tmp_path):
    ja = tmp_path / "candidate.ja.srt"
    ja.write_text(
        "1\n00:00:00,000 --> 00:00:01,000\n最初\n\n"
        "2\n00:00:06,000 --> 00:00:07,000\n最後\n\n",
        encoding="utf-8",
    )
    qwen_meta = tmp_path / "candidate.ja.srt.meta.json"
    metadata_chunks = production_metadata_chunks(
        {
            "chunks": [
                {
                    "start": 2.0,
                    "end": 5.0,
                    "text": "抜け候補",
                    "speech_regions": [[0.5, 2.5]],
                    "sentinel": {"status": "OK"},
                    "recovery": {"applied": False},
                }
            ]
        },
        [
            ChunkResult(
                start=2.0,
                end=5.0,
                language="ja",
                text="抜け候補",
                segments=1,
                seconds=0.1,
            )
        ],
    )
    qwen_meta.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "chunks": metadata_chunks,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    args = _report_args(tmp_path)
    args.ja_srt = ja
    args.qwen_metadata = qwen_meta
    args.vad_backend = "metadata"
    args.min_gap_seconds = 1.0
    args.min_speech_seconds = 1.0

    metrics: dict = {}
    report = build_report(args, metrics)

    assert "[Audio-aware subtitle gaps]" in report
    assert "vad_backend: metadata" in report
    assert "vad_speech_total_s: 2.0" in report
    assert "subtitle_gaps_with_vad_speech: 1" in report
    assert metrics["vad_backend"] == "metadata"
    assert metrics["gaps_with_vad_speech"] == 1
    assert metadata_chunks[0]["sentinel"] == {"status": "OK"}
    assert metadata_chunks[0]["recovery"] == {"applied": False}


def test_reference_recall_uses_reading_normalization():
    candidate = [Entry("1", 1.0, 2.0, "乾杯")]
    reference = reference_segments([Entry("1", 1.0, 2.0, "かんぱい")], min_reading=3)

    hit, total, missed = reference_recall(candidate, reference, pad=0.5, threshold=0.34)

    assert (hit, total, missed) == (1, 1, [])


def test_build_report_lists_reference_aware_comparison(tmp_path):
    ja = tmp_path / "candidate.ja.srt"
    ja.write_text(
        "1\n00:00:01,000 --> 00:00:02,000\n乾杯\n\n",
        encoding="utf-8",
    )
    ref = tmp_path / "ref.srt"
    ref.write_text(
        "1\n00:00:01,000 --> 00:00:02,000\nかんぱい\n\n"
        "2\n00:00:05,000 --> 00:00:06,000\nまたね\n\n",
        encoding="utf-8",
    )
    args = _report_args(tmp_path)
    args.ja_srt = ja
    args.reference_srt = [f"ref={ref}"]
    args.reference_pad_seconds = 0.5
    args.reference_match_threshold = 0.34
    args.reference_min_reading_chars = 3

    metrics: dict = {}
    report = build_report(args, metrics)

    assert "[Reference-aware ASR comparison]" in report
    assert "ref: recall=50.0% (1/2)" in report
    assert "missed ref 00:00:05.000 -> 00:00:06.000 またね" in report
    assert metrics["reference_ref_recall"] == 0.5


def test_build_report_fills_metrics_dict(tmp_path):
    ja = tmp_path / "x.ja.srt"
    ja.write_text(
        "1\n00:00:01,000 --> 00:00:02,000\nこんにちは\n\n"
        "2\n00:00:03,000 --> 00:00:04,000\nさようなら\n\n",
        encoding="utf-8",
    )
    zh = tmp_path / "x.zh.srt"
    zh.write_text(
        "1\n00:00:01,000 --> 00:00:02,000\n你好\n\n"
        "2\n00:00:03,000 --> 00:00:04,000\n你好\n\n",
        encoding="utf-8",
    )
    qwen_meta = tmp_path / "x.ja.srt.meta.json"
    qwen_meta.write_text(
        '{"entries": 2, "elapsed_seconds": 90.0, "chunks": []}',
        encoding="utf-8",
    )
    args = _report_args(tmp_path)
    args.ja_srt = ja
    args.zh_srt = zh
    args.qwen_metadata = qwen_meta

    metrics: dict = {}
    build_report(args, metrics)

    assert metrics["ja_entries"] == 2
    assert metrics["zh_entries"] == 2
    assert metrics["kana_left"] == 0
    assert metrics["adjacent_duplicates"] == 1
    assert metrics["asr_elapsed_min"] == 1.5


def test_report_empty_output_checks_leading_and_trailing_vad(tmp_path):
    ja = tmp_path / "empty.srt"
    ja.write_text("", encoding="utf-8")
    audio = tmp_path / "audio.wav"
    with wave.open(str(audio), "wb") as stream:
        stream.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        stream.writeframes(b"\0" * 32000 * 10)
    metadata = tmp_path / "meta.json"
    metadata.write_text(json.dumps({"chunks": [{"start": 0, "speech_regions": [[0, 2], [8, 10]]}]}), encoding="utf-8")
    args = _report_args(tmp_path)
    args.ja_srt, args.audio, args.qwen_metadata = ja, audio, metadata
    args.vad_backend, args.min_gap_seconds, args.min_speech_seconds = "metadata", 1, 1
    metrics = {}
    build_report(args, metrics)
    assert metrics["ja_input"]["status"] == "empty"
    assert metrics["vad_speech_coverage"] == 0
    assert metrics["vad_speech_uncovered_s"] == 4
    assert metrics["gaps_with_vad_speech"] == 1
    ja.write_text("1\n00:00:04,000 --> 00:00:05,000\nはい\n", encoding="utf-8")
    build_report(args, metrics)
    assert metrics["gaps_with_vad_speech"] == 2


def test_report_missing_file_is_explicit_and_not_perfect(tmp_path):
    args = _report_args(tmp_path)
    args.ja_srt = tmp_path / "missing.srt"
    metrics = {}
    report = build_report(args, metrics)
    assert "ja_input_status: missing" in report
    assert metrics["true_cer"] is None


def test_duplicate_check_does_not_pair_deleted_or_renumbered_cues_by_position():
    ja = [Entry("1", 0, 1, "A"), Entry("2", 2, 3, "B"), Entry("3", 4, 5, "B")]
    kept_ids = [Entry("2", 2, 3, "译"), Entry("3", 4, 5, "译")]
    renumbered = [Entry("1", 2, 3, "译"), Entry("2", 4, 5, "译")]
    assert adjacent_duplicate_candidates(ja, kept_ids) == []
    assert adjacent_duplicate_candidates(ja, renumbered) == []


def test_display_coverage_uses_union_not_sum_of_overlapping_cues(tmp_path):
    ja = tmp_path / "overlap.srt"
    ja.write_text("1\n00:00:00,000 --> 00:00:10,000\nA\n\n"
                  "2\n00:00:05,000 --> 00:00:10,000\nB\n", encoding="utf-8")
    args = _report_args(tmp_path)
    args.ja_srt = ja
    metrics = {}
    report = build_report(args, metrics)
    assert metrics["display_union_s"] == 10
    assert metrics["overlapping_display_s"] == 5
    assert metrics["display_coverage_in_srt_span"] == 1
    assert "display_coverage_in_srt_span: 100.0%" in report


def test_staged_quality_metrics_are_idempotent(tmp_path, monkeypatch):
    import json
    import sys

    import quality_report

    source = tmp_path / "sample.ja.srt"
    target = tmp_path / "sample.zh-s.srt"
    metrics = tmp_path / "metrics.jsonl"
    for path in (source, target):
        path.write_text("1\n00:00:00,000 --> 00:00:01,000\nSample\n")
    monkeypatch.setattr(sys, "argv", [
        "quality", "--ja-srt", str(source), "--target-srt", str(target),
        "--metrics-jsonl", str(metrics), "--metrics-key", "same-job-and-input",
    ])
    quality_report.main()
    quality_report.main()
    rows = [json.loads(line) for line in metrics.read_text().splitlines()]
    assert len(rows) == 1
    assert rows[0]["run_key"] == "same-job-and-input"


def test_sweep_matches_independent_overlap_scans_and_does_not_restart_at_zero():
    import random
    from quality_report import merged_overlap_seconds
    from srt_utils import Interval, merge_intervals, overlap_seconds

    rng = random.Random(791)
    for _ in range(80):
        def intervals():
            return merge_intervals([Interval(start, start + rng.random() * 8)
                                    for start in (rng.randrange(200) for _ in range(rng.randrange(80)))])
        queries, regions = intervals(), intervals()
        assert merged_overlap_seconds(queries, regions) == [overlap_seconds(q, regions) for q in queries]

    class Counted(list):
        reads = 0

        def __getitem__(self, key):
            self.reads += 1
            return super().__getitem__(key)

    queries = [Interval(i * 2, i * 2 + 1) for i in range(10000)]
    regions = Counted(queries)
    assert merged_overlap_seconds(queries, regions) == [1.0] * 10000
    assert regions.reads < 6 * len(regions)
    assert merged_overlap_seconds(queries, [Interval(0, 20000)]) == [1.0] * 10000
    assert merged_overlap_seconds([Interval(1, 2)], [Interval(0, 1), Interval(2, 3)]) == [0.0]


def test_quality_progress_is_opt_in_and_does_not_change_report(tmp_path, capsys, monkeypatch):
    import quality_report

    args = _report_args(tmp_path)
    args.ja_srt = args.zh_srt = tmp_path / "ja.srt"
    args.ja_srt.write_text("1\n00:00:01,000 --> 00:00:02,000\nA\n")
    args.qwen_metadata = tmp_path / "meta.json"
    args.qwen_metadata.write_text('{"chunks":[{"speech_regions":[[0,3]]}]}')
    expected = build_report(args)
    assert not capsys.readouterr().out
    args.progress = True
    assert build_report(args) == expected
    assert capsys.readouterr().out.splitlines() == [
        "[quality] structure", "[quality] coverage", "[quality] gaps", "[quality] translation",
    ]

    def segment(*args, chunk_progress):
        for i in range(1, 1001):
            chunk_progress(i, 1000)
        return []

    monkeypatch.setattr(quality_report, "speech_intervals_from_whisperseg_audio", segment)
    args.qwen_metadata.write_text("{}")
    args.audio = tmp_path / "audio.wav"
    args.audio.touch()
    assert quality_report.speech_intervals_for_report(args, {}) == ([], "whisperseg")
    lines = capsys.readouterr().out.splitlines()
    assert lines[:2] == ["[quality] vad", "[quality] vad 1/1000"]
    assert len(lines) <= 102 and lines[-1] == "[quality] vad 1000/1000"


def test_whisperseg_progress_includes_partial_chunk():
    import numpy as np
    from whisperseg_vad import WhisperSegVAD

    vad = WhisperSegVAD("mock")
    vad._chunk_samples = 640
    vad._fe = lambda *a, **kw: SimpleNamespace(input_features=[])
    vad._session = SimpleNamespace(run=lambda *a: [np.array([[0.0, 0.0]])])
    seen = []
    vad.chunk_progress = lambda current, total: seen.append((current, total))
    assert list(vad._forward(np.zeros(1300, dtype=np.float32))) == [0.5] * 5
    assert seen == [(1, 3), (2, 3), (3, 3)]


def test_metrics_append_preserves_history_and_deduplicates_concurrently(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from quality_report import append_metrics

    path = tmp_path / "metrics.jsonl"
    prefix = b'{"run_key":"old"}\r\n{"broken"'
    path.write_bytes(prefix)
    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(lambda i: append_metrics(path, {"run_key": str(i % 8), "label": "字幕"}), range(48)))
    append_metrics(path, {"run_key": "old"})
    append_metrics(path, {"label": "no-key"})
    data = path.read_bytes()
    assert data.startswith(prefix + b"\n")
    records = [json.loads(line) for line in data.splitlines()[2:]]
    assert len(records) == 9 and records[-1] == {"label": "no-key"}
    assert {r["run_key"] for r in records[:-1]} == set("01234567")


def test_partial_metrics_write_rolls_back_under_lock(tmp_path, monkeypatch):
    from pathlib import Path
    import pytest
    from quality_report import append_metrics

    path = tmp_path / "metrics.jsonl"
    initial = b'{"run_key":"previous"}\n'
    path.write_bytes(initial)
    original = Path.open

    def partial(self, *args, **kwargs):
        handle = original(self, *args, **kwargs)
        if self == path and args[:1] == ("a+b",):
            write = handle.write
            handle.write = lambda data: write(data[:4])
        return handle

    monkeypatch.setattr(Path, "open", partial)
    with pytest.raises(OSError, match="Incomplete metrics"):
        append_metrics(path, {"run_key": "new"})
    assert path.read_bytes() == initial
