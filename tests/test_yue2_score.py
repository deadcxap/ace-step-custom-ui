import pytest

from app.yue_score import edit_score, score_info


SCORE = '''X:1
M:6/8
Q:1/4=90
K:C
% intro
V: Vocal
z3 | z3 |
V: Ins
GAB | GAB |
% verse
[V:Vocal] A2B | C3 |]
w: ta da da
[V:Ins] ABC | DEF |]
'''


def test_score_timing_and_trimming_preserve_both_voices_and_song_structure():
    meta = score_info(SCORE)
    assert meta == {"tempo": 90, "bars": 4, "meter": "6/8", "beats_per_bar": 3,
                    "intro_blocks": 1, "bars_per_intro_block": [2], "duration_seconds": 8}
    changed = edit_score(SCORE, bpm=120, trim_intro_blocks=1)
    assert changed.split("% verse")[-1] == SCORE.split("% verse")[-1]
    assert 'z3 | z3' not in changed and 'GAB' not in changed and "w: ta da da" in changed
    assert score_info(changed)["duration_seconds"] == 3
    assert edit_score(SCORE, bpm=90, trim_intro_blocks=0) == SCORE
    for tempo, trim in ((1, 0), (90, 2), (90, -1)):
        with pytest.raises(ValueError):
            edit_score(SCORE, bpm=tempo, trim_intro_blocks=trim)
    with pytest.raises(ValueError):
        score_info(SCORE.replace("GAB | GAB |", "GAB |"))


def test_score_over_four_minutes_trims_exactly_six_four_bar_intro_blocks():
    rest = 'V: Vocal z2 | z2 | z2 | z2 |\nV: Ins C2 | D2 | E2 | F2 |\n'
    verse = 'V: Vocal G2 | E2 | C2 | A2 |\nw: la la la la\nV: Ins [CE]2 | z2 | [CE]2 | z2 |\n'
    abc = ('X:1\nM:2/4\nQ:1/4=80\nK:C\nV: Vocal name="Singer"\nV: Ins clef=treble\n'
           + '% intro\n' + rest * 6 + '% verse\n' + verse * 36 + 'V: Vocal z2 |]\nV: Ins D2 |]\n')
    meta = score_info(abc)
    assert meta['bars_per_intro_block'] == [4] * 6
    assert meta['bars'] == 169 and meta['duration_seconds'] == pytest.approx(253.5)
    abc = edit_score(abc, bpm=100, trim_intro_blocks=6)
    assert abc.count('w:') == 36
    meta = score_info(abc)
    assert meta['bars'] == 145 and meta['duration_seconds'] == pytest.approx(174)
    assert not meta['intro_blocks']


def test_native_voice_headers_chords_and_multibar_rests():
    head = ('X:1\nT:\nM:4/4\nL:1/16\nQ:1/4=96\n'
            'V: Vocal clef=treble name="Vocal Melody" snm="Vocal"\n'
            'V: Ins clef=treble name="Ins Melody" snm="Inst."\nK:D\n')
    intro = '% intro\nV: Vocal\n"D"z16|"G"z16|"D"z16|"G"z16|\nV: Ins\nf16|d16|f16|d16|\n'
    rest = '% verse\n' + ('V: Vocal\n"D"d16|"G"g16|"D"d16|"G"g16|\nV: Ins\nZ4|\n' * 2
                           + 'V: Vocal\n"D"d12z4|"D"z16|\nV: Ins\nZ2|\n')
    abc = head + intro + rest
    assert score_info(abc)['duration_seconds'] == 35
    trimmed = edit_score(abc, bpm=120, trim_intro_blocks=1)
    assert trimmed == head.replace('1/4=96', '1/4=120') + rest
    assert score_info(trimmed)['duration_seconds'] == 20
