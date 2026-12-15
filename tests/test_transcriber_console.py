"""transcriber/console.py: the color of each talkgroup."""
from tacn_scanner.transcriber.console import TalkgroupColors


def test_talkgroup_colors_follow_whitelist_order(tmp_path):
    wl = tmp_path / "whitelist.tsv"
    wl.write_text("# comment\n1027\n1029  # Baker\n\n1027\nabc\n1051\tnote\n")
    c = TalkgroupColors(str(wl))
    assert c.order == {1027: 0, 1029: 1, 1051: 2}
    P, S = TalkgroupColors.PALETTE, TalkgroupColors.STEP
    assert [c.code(1027), c.code("1029"), c.code(1051)] == [P[0], P[S], P[2 * S % len(P)]]
    assert c.code(5) == P[5 * S % len(P)]            # not in the whitelist: by tgid
    assert c.code(None) == c.code("x") == P[0]
    assert c.paint(1027, "[h]", "text") == f"\033[1;38;5;{P[0]}m[h]\033[22m text\033[0m"


def test_talkgroup_colors_every_palette_color_before_repeating(tmp_path):
    wl = tmp_path / "whitelist.tsv"
    wl.write_text("\n".join(str(1000 + i) for i in range(24)))
    c = TalkgroupColors(str(wl))
    assert len({c.code(1000 + i) for i in range(24)}) == 24
    assert TalkgroupColors(str(tmp_path / "missing")).order == {}
