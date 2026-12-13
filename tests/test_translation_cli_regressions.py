import importlib
import json
import sys

import pytest

from translation_common import parse_srt, review_chinese_translation, vocalisation_fallback


class Completions:
    def __init__(self, outputs):
        self.outputs = iter(outputs)

    def create_chat_completion(self, **kwargs):
        return {"choices": [{"message": {"content": next(self.outputs)}}]}


def run_translator(monkeypatch, tmp_path, backend, sources, completions, *extra, spacing=3):
    module = importlib.import_module(f"translate_srt_{backend}")
    source = tmp_path / "input.srt"
    output = tmp_path / "output.srt"
    model = tmp_path / "stub.gguf"
    model.touch()
    source.write_text("".join(
        f"{index}\n00:00:{index * spacing:02},000 --> 00:00:{index * spacing + 1:02},000\n{text}\n\n"
        for index, text in enumerate(sources, 1)
    ), encoding="utf-8")
    llm = Completions(completions)
    monkeypatch.setattr(module, "Llama", lambda **kwargs: llm)
    monkeypatch.setattr(sys, "argv", [
        "translate", str(source), "--output", str(output), "--model-path", str(model),
        "--lead-out-seconds", "0", "--min-display-seconds", "0", *extra,
    ])
    module.main()
    entries = parse_srt(output)
    assert [(e.index, e.start, e.end) for e in entries] == [
        (str(i), float(i * spacing), float(i * spacing + 1)) for i in range(1, len(sources) + 1)
    ]
    return entries, output


def test_galtransl_overflow_fallback_keeps_cue_ownership(monkeypatch, tmp_path):
    entries, _ = run_translator(
        monkeypatch, tmp_path, "galtransl", ["今日は雨ですが、出かけます。", "明日は休みです。"],
        ["今天下雨，\n但我还是要出门。\n明天休息。", "今天下雨，\n但我还是要出门。", "明天休息。"],
        "--batch-size", "2",
    )
    assert [e.text for e in entries] == ["今天下雨，但我还是要出门。", "明天休息。"]


@pytest.mark.parametrize("backend", ["galtransl", "sakura"])
def test_unresolved_terms_reach_report_without_corruption(monkeypatch, tmp_path, backend):
    entries, output = run_translator(
        monkeypatch, tmp_path, backend, ["契約を結ぶ。"], ["缔结契约。", "缔结契约。"],
    )
    assert entries[0].text == "缔结契约。"
    report = output.with_suffix(".terms.txt").read_text(encoding="utf-8")
    assert "[1]" in report and "缔结契约。" in report and "契約->合同" in report


@pytest.mark.parametrize("backend", ["galtransl", "sakura", "sugoi"])
def test_cli_retries_ambiguous_body_and_preserves_multiline(monkeypatch, tmp_path, backend):
    english = backend == "sugoi"
    text = "It is raining.\nLet's go tomorrow." if english else "今天下雨。\n明天再去吧。"
    replies = ["Hello.\nExplanation: a greeting." if english else "你好。\n解释：这是问候语。", text]
    if english:
        replies.insert(0, "invalid batch")  # Sugoi first tries numbered batch mode.
    entries, _ = run_translator(monkeypatch, tmp_path, backend, ["雨です。明日行きましょう。"], replies)
    assert entries[0].text == ("It is raining. Let's go tomorrow." if english else "今天下雨。明天再去吧。")


@pytest.mark.parametrize("backend", ["galtransl", "sakura"])
def test_empty_translation_marks_review_and_continues(monkeypatch, tmp_path, backend):
    extra = ("--batch-size", "1") if backend == "galtransl" else ()
    entries, output = run_translator(monkeypatch, tmp_path, backend,
                                    ["こんにちは。", "何をしている？", "さようなら。"],
                                    ["你好。", "", "", "再见。"], *extra)
    assert [e.text for e in entries] == ["你好。", "【翻译待复核】", "再见。"]
    review = json.loads(output.with_suffix(".review.json").read_text(encoding="utf-8"))
    assert review["review_count"] == 1
    assert review["cues"][0]["id"] == "2"
    assert review["cues"][0]["source"] == "何をしている？"
    assert review["cues"][0]["candidate"] == ""
    assert review["cues"][0]["action"] == "review_placeholder"
    assert not list(tmp_path.glob("*.part"))


@pytest.mark.parametrize("backend", ["galtransl", "sakura"])
@pytest.mark.parametrize("source,invalid,expected,issue", [
    ("ぃぃ…", "ぃぃ…", "咿咿…", "kana_residue"),
    ("ミクに会った。", "见到了ミク。", "见到了ミク。", "kana_residue"),
    ("こんにちは。", "好" * 60, "【翻译待复核】", "degenerate"),
])
def test_persistent_quality_risks_keep_cue_and_record_review(monkeypatch, tmp_path, backend, source, invalid, expected, issue):
    extra = ("--batch-size", "1") if backend == "galtransl" else ()
    # Both translators use three attempts for kana, two for degeneration.
    attempts = 3 if issue == "kana_residue" else 2
    entries, output = run_translator(monkeypatch, tmp_path, backend,
                                    [source, "さようなら。"], [invalid] * attempts + ["再见。"], *extra)
    assert [e.text for e in entries] == [expected, "再见。"]
    review = json.loads(output.with_suffix(".review.json").read_text(encoding="utf-8"))
    assert review["review_count"] == 1
    assert review["cues"][0]["candidate"] == invalid
    assert issue in review["cues"][0]["issues"]
    assert review["cues"][0]["source"] == source


@pytest.mark.parametrize("source", ["いい。", "はい！", "うん", "ううん。", "ええ", "会いたい。",
                                    "ハイ", "はいはい", "イイ", "いい、いい"])
def test_vocalisation_fallback_does_not_invent_lexical_dialogue(source):
    assert vocalisation_fallback(source) is None


def test_source_supported_repetition_is_retained_for_review(tmp_path):
    from translation_common import Entry
    entry = Entry("1", "00:00:00,000 --> 00:00:01,000", "だめ" * 10, 0, 1)
    rows = []
    translated = "不行" * 10
    assert review_chinese_translation(entry, translated, rows) == translated
    assert rows[0]["action"] == "retained_source_repetition"


@pytest.mark.parametrize("backend", ["galtransl", "sakura"])
def test_clean_rerun_clears_previous_review(monkeypatch, tmp_path, backend):
    run_translator(monkeypatch, tmp_path, backend, ["ぃぃ…"], ["ぃぃ…"] * 3)
    entries, output = run_translator(monkeypatch, tmp_path, backend, ["こんにちは。"], ["你好。"])
    assert entries[0].text == "你好。"
    assert json.loads(output.with_suffix(".review.json").read_text(encoding="utf-8"))["review_count"] == 0


def test_sugoi_exhausted_quality_retries_continue_remaining_cues(monkeypatch, tmp_path):
    entries, output = run_translator(monkeypatch, tmp_path, "sugoi", ["こんにちは。", "さようなら。"],
                                    ["[001] こんにちは。", "こんにちは。", "こんにちは。", "[001] こんにちは。",
                                     "[001] Goodbye."], "--batch-size", "1")
    assert [e.text for e in entries] == ["[Translation needs review]", "Goodbye."]
    assert json.loads(output.with_suffix(".review.json").read_text(encoding="utf-8"))["review_count"] == 1


@pytest.mark.parametrize("backend", ["galtransl", "sakura"])
def test_real_model_exception_preserves_previous_output(monkeypatch, tmp_path, backend):
    output = tmp_path / "output.srt"
    output.write_text("previous output", encoding="utf-8")
    # The stub model runs out of responses: a model failure must still fail the job.
    with pytest.raises(StopIteration):
        run_translator(monkeypatch, tmp_path, backend, ["こんにちは。", "さようなら。"],
                       ["你好。"], *(("--batch-size", "1") if backend == "galtransl" else ()))
    assert output.read_text(encoding="utf-8") == "previous output"
    assert not list(tmp_path.glob("*.part"))


@pytest.mark.parametrize("backend", ["galtransl", "sakura"])
def test_empty_retry_preserves_the_candidate_for_review(monkeypatch, tmp_path, backend):
    source = "ミクに会った。"
    initial = "见到了ミク。"
    entries, output = run_translator(monkeypatch, tmp_path, backend, [source], [initial, "", ""])
    assert entries[0].text == initial
    review = json.loads(output.with_suffix(".review.json").read_text(encoding="utf-8"))
    assert review["cues"][0]["candidate"] == initial


@pytest.mark.parametrize("backend", ["galtransl", "sakura", "sugoi"])
def test_context_overflow_marks_one_cue_and_keeps_following_cues(monkeypatch, tmp_path, backend):
    from translation_llm import TranslationContextOverflow

    original = Completions.create_chat_completion
    def limited(self, **kwargs):
        if "長" * 512 in kwargs["messages"][-1]["content"]:
            raise TranslationContextOverflow
        return original(self, **kwargs)

    monkeypatch.setattr(Completions, "create_chat_completion", limited)
    responses = ["[001] Hello.", "[001] Goodbye."] if backend == "sugoi" else ["你好。", "再见。"]
    extra = ["--batch-size", "3"] if backend != "sakura" else []
    entries, output = run_translator(monkeypatch, tmp_path, backend, ["こんにちは。", "長" * 512, "さようなら。"],
                                    responses, *extra)
    assert len(entries) == 3
    review = json.loads(output.with_suffix(".review.json").read_text(encoding="utf-8"))
    assert [cue["id"] for cue in review["cues"]] == ["2"]


def test_sakura_adjacent_check_resets_between_scenes(monkeypatch, tmp_path):
    entries, _ = run_translator(
        monkeypatch, tmp_path, "sakura", ["向こうにいます。", "誰かがいる。"],
        ["在那边。", "在那边。"], spacing=15,
    )
    assert [e.text for e in entries] == ["在那边。", "在那边。"]


def test_sakura_adjacent_retry_rejects_glossary_violation_and_keeps_cache(monkeypatch, tmp_path):
    entries, _ = run_translator(
        monkeypatch, tmp_path, "sakura", ["向こうにいます。", "主人がいる。", "主人がいる。"],
        ["在那边。", "在那边。", "主人在那边。"], "--context-size", "0",
    )
    assert [e.text for e in entries] == ["在那边。", "在那边。", "在那边。"]


def test_translation_llama_budgets_rendered_string_with_control_tokens(monkeypatch):
    from contextlib import ExitStack
    from types import SimpleNamespace

    from translation_llm import Llama, TranslationContextOverflow, TranslationLlama

    llm = object.__new__(TranslationLlama)
    llm._stack = ExitStack()
    llm._model = SimpleNamespace(
        add_bos_token=lambda: True, token_cls=lambda: -1,
        add_eos_token=lambda: False, token_sep=lambda: 3,
    )
    llm.n_ctx = lambda: 8
    llm.token_bos = lambda: 1
    llm.tokenize = lambda text, *, add_bos, special: [2] * len(text.decode("utf-8"))
    monkeypatch.setattr(Llama, "create_completion", lambda self, prompt, **kwargs: prompt)
    with pytest.raises(TranslationContextOverflow):
        llm.create_completion("日本語", max_tokens=4)
    assert llm.create_completion("日本語", max_tokens=3) == "日本語"
    assert llm.create_completion([1, 2, 2, 2, 3], max_tokens=3) == [1, 2, 2, 2, 3]


@pytest.mark.parametrize("backend", ["galtransl", "sakura"])
def test_custom_glossary_cli_flag_overrides_and_replaces_terms(monkeypatch, tmp_path, backend):
    glossary = tmp_path / "custom.json"
    glossary.write_text(
        json.dumps([{"src": "契約", "dst": "约定", "forbidden": ["契约"]}], ensure_ascii=False),
        encoding="utf-8",
    )
    entries, output = run_translator(
        monkeypatch,
        tmp_path,
        backend,
        ["契約を結ぶ。"],
        ["缔结契约。", "缔结契约。"],
        "--glossary",
        str(glossary),
    )
    assert entries[0].text == "缔结契约。"
    report = output.with_suffix(".terms.txt").read_text(encoding="utf-8")
    assert "契約->约定" in report

    # --no-glossary with --glossary uses only the custom glossary (drops built-in terms).
    entries_only, output_only = run_translator(
        monkeypatch,
        tmp_path,
        backend,
        ["主人と話す。"],
        ["和主人说话。"],
        "--no-glossary",
        "--glossary",
        str(glossary),
    )
    assert entries_only[0].text == "和主人说话。"
    report_only = output_only.with_suffix(".terms.txt").read_text(encoding="utf-8")
    assert "No terminology issues detected." in report_only


def test_staged_translation_loads_once_resets_each_video_and_closes(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from pipeline_runtime import CancellationToken
    from staged_translation import StagedTranslation
    from translate_srt_galtransl import build_parser

    model_path = tmp_path / "model.gguf"
    model_path.touch()
    calls = []

    class FakeModel:
        def reset_for_file(self, seed):
            calls.append(("reset", seed))

        def close(self):
            calls.append(("close",))

    def load_model(args):
        calls.append(("load", args.model_path))
        return FakeModel()

    def translate_file(args, model_for_file, check_cancelled, report):
        check_cancelled()
        model_for_file(args)
        calls.append(("translate", args.input.name))
        if args.input.name == "bad.srt":
            raise ValueError("invalid video subtitle")

    module = SimpleNamespace(build_parser=build_parser, load_model=load_model, translate_file=translate_file)
    monkeypatch.setattr("staged_translation.importlib.import_module", lambda _: module)
    with StagedTranslation("galtransl") as session:
        for source, seed in (("A", 12), ("bad", 99), ("B", 34)):
            argv = [f"{source}.srt", "--output", "out.srt", "--model-path", str(model_path), "--seed", str(seed)]
            if source == "bad":
                with pytest.raises(ValueError, match="invalid video subtitle"):
                    session.translate(argv, CancellationToken(), lambda _: None)
            else:
                session.translate(argv, CancellationToken(), lambda _: None)
    assert calls == [
        ("load", model_path), ("reset", 12), ("translate", "A.srt"),
        ("reset", 99), ("translate", "bad.srt"), ("reset", 34), ("translate", "B.srt"), ("close",),
    ]


@pytest.mark.parametrize("seed", [0, -1, 42])
def test_translation_llama_reset_clears_kv_and_restores_initial_seed(monkeypatch, seed):
    from types import SimpleNamespace

    from translation_llm import LLAMA_DEFAULT_SEED, Llama, TranslationLlama

    calls = []

    def fake_init(self, *, model_path, seed):
        self._seed = seed or LLAMA_DEFAULT_SEED
        self._ctx = SimpleNamespace(kv_cache_clear=lambda: calls.append("kv"))

    monkeypatch.setattr(Llama, "__init__", fake_init)
    monkeypatch.setattr(Llama, "close", lambda self: None)
    model = TranslationLlama("stub.gguf", seed=seed)
    assert model._seed == seed
    model.reset = lambda: calls.append("reset")
    model.set_cache = lambda value: calls.append(("cache", value))
    model._seed = 123
    model.reset_for_file(seed)
    assert model._seed == seed
    assert calls == ["reset", "kv", ("cache", None)]


def test_staged_translation_rejects_replaced_weights(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from pipeline_runtime import CancellationToken
    from staged_translation import StagedTranslation, TranslationSessionError
    from translate_srt_galtransl import build_parser

    model_path = tmp_path / "model.gguf"
    model_path.write_bytes(b"original")
    model = SimpleNamespace(reset_for_file=lambda _: None, close=lambda: None)
    module = SimpleNamespace(
        build_parser=build_parser, load_model=lambda _: model,
        translate_file=lambda args, model_for_file, *_: model_for_file(args),
    )
    monkeypatch.setattr("staged_translation.importlib.import_module", lambda _: module)
    argv = ["input.srt", "--output", "output.srt", "--model-path", str(model_path)]
    with StagedTranslation("galtransl") as session:
        session.translate(argv, CancellationToken(), lambda _: None)
        model_path.write_bytes(b"different model")
        with pytest.raises(TranslationSessionError, match="configuration changed"):
            session.translate(argv, CancellationToken(), lambda _: None)
        assert session.model is None
