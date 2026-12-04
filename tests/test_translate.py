from translation_common import (
    Entry,
    GlossaryTerm,
    clean_translation,
    glossary_issues,
    is_context_sensitive_short_text,
    matched_glossary_terms,
    normalize_source,
    padded_time,
    parse_srt,
    write_terms_report,
)


TEST_GLOSSARY = (
    GlossaryTerm(
        source="中央公園",
        target="中央公园",
        note="地名术语；不要译为车站名。",
        forbidden=("中央公园站",),
    ),
)


def test_clean_translation_strips_tags_and_labels():
    assert clean_translation("<target>你好</target>") == "你好"
    assert clean_translation("译文：你好") == "你好"
    assert clean_translation("翻译结果: 你好") == "你好"
    assert clean_translation("```\n你好\n```") == "你好"


def test_clean_translation_preserves_all_body_lines():
    for raw in (
        "今天下雨。\n明天再去吧。",
        "```text\n今天下雨。\n明天再去吧。\n```",
        "<target>今天下雨。\n明天再去吧。</target>",
        "<context>此前的对话</context>\n<current>今天下雨。\n明天再去吧。</current>",
    ):
        assert clean_translation(raw) == "今天下雨。明天再去吧。"


def test_clean_translation_rejects_ambiguous_explanations_and_numbering():
    for raw in ("你好。\n解释：这是问候语。", "[001] 你好\n[002] 世界", "<target>甲</target><target>乙</target>"):
        assert clean_translation(raw) == ""


def test_clean_translation_keeps_decimal_numbers():
    assert clean_translation("3.14 是圆周率的近似值。") == "3.14 是圆周率的近似值。"
    assert clean_translation("3.14 is an approximation.\nUse it here.", line_separator=" ") == (
        "3.14 is an approximation. Use it here."
    )


def test_is_context_sensitive_short_text():
    assert is_context_sensitive_short_text("はい") is True
    assert is_context_sensitive_short_text("……") is True
    assert is_context_sensitive_short_text("え？") is True
    assert is_context_sensitive_short_text("今日はいい天気ですね") is False


def test_normalize_source_leaves_text_unchanged_without_replacements():
    assert normalize_source("今日はいい天気ですね") == "今日はいい天気ですね"


def test_matched_glossary_terms_uses_current_source_only():
    terms = (
        GlossaryTerm("ご主人様", "主人", ""),
        GlossaryTerm("主人", "老公", ""),
        GlossaryTerm("中央公園", "中央公园", ""),
    )

    assert [term.source for term in matched_glossary_terms("ご主人様です", terms)] == ["ご主人様"]
    assert matched_glossary_terms("書類にサインをもらいたいのですが。", terms) == ()


def test_glossary_issues_reports_forbidden_translation_without_fixing():
    issues = glossary_issues("中央公園", "中央公园站。", TEST_GLOSSARY)

    assert [issue.source for issue in issues] == ["中央公園"]
    assert glossary_issues("中央公園", "中央公园。", TEST_GLOSSARY) == []
    assert glossary_issues("駅に行きます", "去车站。", TEST_GLOSSARY) == []


def test_write_terms_report(tmp_path):
    path = tmp_path / "terms.txt"
    entry = Entry("1", "00:00:01,000 --> 00:00:02,000", "中央公園", 1.0, 2.0)

    write_terms_report(path, [(entry, "中央公园站。", [TEST_GLOSSARY[0]])])

    report = path.read_text(encoding="utf-8")
    assert "Terminology review report" in report
    assert "source: 中央公園" in report
    assert "translation: 中央公园站。" in report


def test_padded_time_keeps_default_timing():
    entry = Entry("1", "00:00:01,000 --> 00:00:02,000", "こんにちは", 1.0, 2.0)
    assert padded_time(entry, None, lead_out=0.0, min_display=0.0) == "00:00:01,000 --> 00:00:02,000"


def test_padded_time_clamps_to_next_entry():
    entry = Entry("1", "00:00:01,000 --> 00:00:02,000", "こんにちは", 1.0, 2.0)
    next_entry = Entry("2", "00:00:02,300 --> 00:00:03,000", "またね", 2.3, 3.0)
    assert padded_time(entry, next_entry, lead_out=1.0, min_display=0.0) == "00:00:01,000 --> 00:00:02,260"


def test_parse_srt_preserves_timing_settings(tmp_path):
    path = tmp_path / "input.srt"
    path.write_text(
        "1\n00:00:01,000 --> 00:00:02,000 position:50%\nこんにちは\n\n",
        encoding="utf-8",
    )
    entry = parse_srt(path)[0]
    assert padded_time(entry, None, lead_out=0.5, min_display=0.0) == (
        "00:00:01,000 --> 00:00:02,500 position:50%"
    )


def test_clean_translation_preserves_spoken_countdowns():
    for line in ("1、2、3！", "3. 2. 1.", "３、２、１！"):
        assert clean_translation(line) == line
    assert clean_translation("1. 你好\n2. 再见") == ""


def test_lexical_short_replies_use_context_and_glossary_terms_match_occurrences():
    from translation_common import DEFAULT_GLOSSARY, relevant_terms, glossary_issues
    for line in ("行く", "誰？", "好き", "嘘", "ここ"):
        assert not is_context_sensitive_short_text(line)
    assert [t.source for t in relevant_terms("ご主人様。\n私の主人です。", DEFAULT_GLOSSARY)] == ["ご主人様", "主人"]
    assert not relevant_terms("主人公です。", DEFAULT_GLOSSARY)
    assert not glossary_issues("ご主人様。私の主人。", "主人。我丈夫。", DEFAULT_GLOSSARY)


def test_goshujin_rule_distinguishes_female_master_and_bare_husband():
    from translation_common import DEFAULT_GLOSSARY, glossary_issues, relevant_terms

    assert not relevant_terms("女主人が話した。", DEFAULT_GLOSSARY)
    source = "女主人が私の主人と話した。"
    assert [term.source for term in relevant_terms(source, DEFAULT_GLOSSARY)] == ["主人"]
    assert not glossary_issues(source, "女主人和我丈夫说话了。", DEFAULT_GLOSSARY)


def test_load_glossary_file_supports_galtransl_tsv_and_json(tmp_path):
    from translation_common import load_glossary_file

    txt = tmp_path / "terms.txt"
    txt.write_text(
        "\ufeff# comment\n"
        "お兄ちゃん->哥哥 #亲昵称呼\n"
        "先生\t老师\t学校语境\n"
        "先輩\t学长\n",
        encoding="utf-8",
    )
    loaded = load_glossary_file(txt)
    assert [(t.source, t.target, t.note) for t in loaded] == [
        ("お兄ちゃん", "哥哥", "亲昵称呼"),
        ("先生", "老师", "学校语境"),
        ("先輩", "学长", ""),
    ]

    js = tmp_path / "terms.json"
    js.write_text(
        '[{"src": "主人", "dst": "老公", "info": "夫妻", "forbidden": ["主人"]},'
        ' {"source": "先輩", "target": "前辈", "note": "职场"}]',
        encoding="utf-8",
    )
    loaded_json = load_glossary_file(js)
    assert [(t.source, t.target, t.note, t.forbidden) for t in loaded_json] == [
        ("主人", "老公", "夫妻", ("主人",)),
        ("先輩", "前辈", "职场", ()),
    ]


def test_load_glossary_file_rejects_invalid_entries(tmp_path):
    import pytest
    from translation_common import load_glossary_file

    bad = tmp_path / "bad.txt"
    bad.write_text("not a valid line\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"expected 'source->target \[#note\]' or tab-separated"):
        load_glossary_file(bad)


def test_resolve_glossary_merges_overrides_and_supports_no_glossary(tmp_path):
    from translation_common import DEFAULT_GLOSSARY, resolve_glossary

    custom = tmp_path / "custom.txt"
    custom.write_text("主人->老公 #口语\n新詞->新词\n", encoding="utf-8")

    merged = resolve_glossary(custom, no_glossary=False)
    by_source = {term.source: term for term in merged}
    assert by_source["主人"].target == "老公"
    assert by_source["新詞"].target == "新词"
    assert "契約" in by_source
    assert len(merged) == len(DEFAULT_GLOSSARY) + 1

    replaced = resolve_glossary(custom, no_glossary=True)
    assert [t.source for t in replaced] == ["主人", "新詞"]
    assert resolve_glossary(None, no_glossary=True) == ()
