"""transcriber/prompts.py: per-talkgroup prompts and recent-line context."""
import os
import time

from tacn_scanner.transcriber.prompts import CONTEXT_CHARS, DEFAULT_PROMPT, Prompts


def test_prompts_default_without_a_file(tmp_path):
    p = Prompts(str(tmp_path / "missing.json"))
    assert p.build(1027) == DEFAULT_PROMPT
    assert Prompts(None).build("not a number") == DEFAULT_PROMPT


def test_prompts_per_talkgroup_and_reloaded_when_the_file_changes(tmp_path):
    path = tmp_path / "prompts.json"
    path.write_text('{"default": "D", "groups": [{"name": "fire", "tgids": [1061, "1241"], "prompt": "F"}]}')
    p = Prompts(str(path))
    assert (p.build(1061), p.build(1241), p.build(1027), p.build(None)) == ("F", "F", "D", "D")
    path.write_text('{"groups": [{"tgids": [1027], "prompt": "L"}]}')
    os.utime(path, (time.time() + 10, time.time() + 10))
    assert (p.build(1027), p.build(1061)) == ("L", DEFAULT_PROMPT)


def test_prompts_bad_file_keeps_what_it_had(tmp_path, capsys):
    path = tmp_path / "prompts.json"
    path.write_text('{"default": "D", "groups": []}')
    p = Prompts(str(path))
    path.write_text('{"groups": [{"tgids": [1]}]}')  # no "prompt"
    os.utime(path, (time.time() + 10, time.time() + 10))
    assert p.build(1) == "D"
    assert "ignoring" in capsys.readouterr().err


def test_prompts_context_lines(tmp_path):
    p = Prompts(None, context_lines=2, context_window=60)
    p.default = "BASE"
    for i, text in enumerate(["one", "", "two", "three"]):
        p.remember(1027, 100.0 + i, text)
    p.remember(1029, 100.0, "other talkgroup")
    assert p.build(1027, 104.0) == "BASE two three"
    assert p.build(1027, 200.0) == "BASE"          # older than the window
    assert p.build(1027, 50.0) == "BASE"           # lines from after t don't count
    assert p.build(1027, recent=["a", "b", "c"]) == "BASE b c"
    assert Prompts(None).build(1027, recent=["x"]) == DEFAULT_PROMPT  # no context lines configured


def test_prompts_context_is_capped_at_a_word_boundary():
    p = Prompts(None, context_lines=1)
    p.default = "BASE"
    prompt = p.build(1, recent=["word " * 200])
    ctx = prompt[len("BASE "):]
    assert len(ctx) <= CONTEXT_CHARS and ctx.startswith("word")
