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


NATIVE = ('X:1\nT:\nM:4/4\nL:1/16\nQ:1/4=96\nK:D\n'
          '% intro\nV: Vocal\nz16|z16|\nV: Ins\nZ2|\n'
          '% verse\nV: Vocal\n"Em"b4a4f4e2d2|"A"[K:A]^d3f3e6z4|\n'
          'V: Ins\nZ2|\n')


def test_native_meter_change_aligns_the_retained_voices_and_updates_timing():
    changed = edit_score(NATIVE, bpm=120, trim_intro_blocks=1, meter='3/4')
    assert 'M:3/4\nL:1/32\nQ:1/4=120' in changed
    assert '% intro' not in changed
    # 24 32nd-notes per bar. The second bar rounds its shared pulses to 5, 9, 18, 24.
    assert '"Em"b6a6f6e3d3|"A"[K:A]^d4-^df4e8-ez6|' in changed
    assert changed.endswith('V: Ins\nZ2|\n')
    assert score_info(changed)['duration_seconds'] == 3


def test_noninteger_meter_ratio_rounds_shared_onsets_without_dropping_notes_or_ties():
    native = ('M:3/4\nL:1/16\nQ:1/4=90\nK:C\n'
              '[V:Vocal] ^c3-cz3zC4|\nw: la la\n'
              '[V:Ins] G4ABcdz4| % simultaneous fourth and eighth ticks\n')
    changed = edit_score(native, bpm=90, trim_intro_blocks=0, meter='4/4')
    assert '[V:Vocal] ^c4-cz4z2C4-C|' in changed
    assert 'w: la la' in changed
    assert '[V:Ins] G4-GA2Bcd2z4z|' in changed
    assert '% simultaneous fourth and eighth ticks' in changed


def test_changing_meter_pins_implicit_unit_and_preserves_existing_line_endings():
    native = ('M:2/4\r\nQ:1/4=90\r\nK:C\r\n'
              '[V:Vocal] C4 D4|\r\n[V:Ins] C8|\r\n')
    changed = edit_score(native, bpm=90, trim_intro_blocks=0, meter='4/4')
    assert changed == native.replace('M:2/4', 'M:4/4\r\nL:1/16').replace('C4 D4', 'C8 D8').replace('[V:Ins] C8', '[V:Ins] C16')


def test_compound_meter_preserves_note_lengths_when_beat_totals_match():
    native = NATIVE.replace('4/4', '3/4').replace('z16', 'z12').replace('b4a4f4e2d2', 'b3a3f3e2d').replace('^d3f3e6z4', '^d3f3e3z3')
    assert edit_score(native, bpm=96, trim_intro_blocks=0, meter='6/8') == native.replace('3/4', '6/8')


def test_unrecognized_meter_notation_and_incomplete_measures_keep_the_original_available():
    for unsupported in (NATIVE.replace('b4a4', '(3b2c2d2'), NATIVE.replace('b4a4', 'b4'),
                        NATIVE.replace('L:1/16', 'L:3/32')):
        with pytest.raises(ValueError):
            edit_score(unsupported, bpm=96, trim_intro_blocks=0, meter='3/4')
        assert edit_score(unsupported, bpm=96, trim_intro_blocks=0, meter='4/4') == unsupported
    with pytest.raises(ValueError):
        edit_score(NATIVE, bpm=96, trim_intro_blocks=0, meter='5/7')
