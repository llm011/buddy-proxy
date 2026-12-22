"""共享 .env 解析器测试：诊断和启动加载必须共用同一套词法。"""

from __future__ import annotations

import json

from buddy_proxy.core.dotenv import parse_dotenv_text, read_dotenv_pairs


def test_parses_basic_values_and_full_line_comments():
    pairs = parse_dotenv_text(
        "# leading comment\n"
        "PLAIN=value\n"
        "EMPTY=\n"
        "  SPACED_KEY = spaced value  \n"
    )

    assert pairs == [
        ("PLAIN", "value"),
        ("EMPTY", ""),
        ("SPACED_KEY", "spaced value"),
    ]


def test_parses_quoted_values_and_escaped_quotes():
    pairs = parse_dotenv_text(
        'SINGLE=\'it\\\'s ok\'\n'
        'DOUBLE="say \\"hello\\""\n'
    )

    assert pairs == [
        ("SINGLE", "it\\'s ok"),
        ("DOUBLE", 'say \\"hello\\"'),
    ]


def test_multiline_json_keeps_braces_and_brackets_inside_strings():
    text = (
        "TRAE_PAT_BEARER_PROFILES=[\n"
        '  {"id": "a", "bearer": "head}tail[mix", "note": "# not comment"},\n'
        '  {"id": "b", "bearer": "quote \\"x\\""}\n'
        "]\n"
        "AFTER=ok\n"
    )

    pairs = parse_dotenv_text(text)

    assert [key for key, _ in pairs] == ["TRAE_PAT_BEARER_PROFILES", "AFTER"]
    profiles = json.loads(pairs[0][1])
    assert [item["id"] for item in profiles] == ["a", "b"]
    assert profiles[0]["bearer"] == "head}tail[mix"
    assert profiles[0]["note"] == "# not comment"
    assert profiles[1]["bearer"] == 'quote "x"'
    assert pairs[1] == ("AFTER", "ok")


def test_preserves_duplicate_keys_in_order():
    pairs = parse_dotenv_text("KEY=first\nKEY=second\nOTHER=third\nKEY=third-key\n")

    assert pairs == [
        ("KEY", "first"),
        ("KEY", "second"),
        ("OTHER", "third"),
        ("KEY", "third-key"),
    ]


def test_read_dotenv_pairs_missing_file_returns_empty(tmp_path):
    assert read_dotenv_pairs(tmp_path / "missing.env") == []


def test_read_dotenv_pairs_reads_utf8(tmp_path):
    path = tmp_path / ".env"
    path.write_text("NAME=账号-中文\n", encoding="utf-8")

    assert read_dotenv_pairs(path) == [("NAME", "账号-中文")]
