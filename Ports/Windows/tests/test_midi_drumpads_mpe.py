from lemmingsstudio.core.model import DrumVoiceID as V
from lemmingsstudio.core.settings import Settings
from lemmingsstudio.midi import drumpads as dp
from lemmingsstudio.midi.mpe import MPEMode, MPESettings, pitch_bend_status, poly_pressure_status, timbre_status


def test_preset_lookup_and_gm_fallback():
    P = dp.DrumPadPreset
    assert dp.voice_for(36, P.generalMIDI, "", 0) is V.kick
    assert dp.voice_for(40, P.generalMIDI, "", 0) is V.snare
    assert dp.voice_for(43, P.mpkMini, "", 0) is V.sub808
    assert dp.voice_for(48, P.mpc16, "", 0) is V.tom
    # transpose: pad 48 with transpose +12 → 36 kick
    assert dp.voice_for(48, P.generalMIDI, "", 12) is V.kick
    # unmapped in preset → GM voice of the *incoming* note
    assert dp.voice_for(42 + 12, P.mpkMini, "", 12) is V.crash
    assert dp.voice_for(60, P.generalMIDI, "", 0) is None


def test_custom_parser_separators_and_names():
    text = "# comment\n36: kick\n37=Rim\n38,snare\n39\tclap\n42 closed hat\n46: 6\nbad line\nx: kick\n50: nope\n"
    m = dp.parse_custom_map(text)
    assert m == {36: V.kick, 37: V.rim, 38: V.snare, 39: V.clap, 42: V.closedHat, 46: V.openHat}


def test_default_custom_map_and_generator():
    m = dp.parse_custom_map(dp.DEFAULT_CUSTOM_MAP)
    assert m[36] is V.kick and m[35] is V.sub808 and len(m) == 10
    assert dp.parse_custom_map(dp.generate_custom_map(m)) == m
    assert dp.generate_custom_map({38: V.snare, 36: V.kick}) == "36: kick\n38: snare"


def test_custom_preset_and_assignments():
    a = dp.assignments(dp.DrumPadPreset.custom, "40: clap\n36: kick", 2)
    assert [(x.note, x.voice) for x in a] == [(38, V.kick), (42, V.clap)]
    assert dp.voice_for(42, dp.DrumPadPreset.custom, "40: clap", 2) is V.clap
    assert dp.voice_for(36, dp.DrumPadPreset.custom, "40: clap", 0) is None
    gm = dp.assignments(dp.DrumPadPreset.generalMIDI, "", 0)
    assert gm[0].note == 35 and len(gm) == 12


def test_learn_and_routing_status():
    text, preset, status = dp.learn(50, V.ride, "36: kick", 2)
    assert text == "36: kick\n48: ride" and preset is dp.DrumPadPreset.custom
    assert status == "Learned pad 50 → Ride"
    assert dp.routed_note(40, dp.DrumPadPreset.generalMIDI, "", 0) == (38, "Pad 40 → Snare")
    assert dp.routed_note(70, dp.DrumPadPreset.generalMIDI, "", 0) == (70, "Pad 70 → unmapped")


def test_custom_text_default(tmp_path):
    st = Settings(tmp_path / "s.json")
    assert dp.custom_text_from_settings(st) == dp.DEFAULT_CUSTOM_MAP


def test_mpe_accepts():
    assert MPESettings(MPEMode.off).accepts(9)
    assert MPESettings(MPEMode.singleChannel).accepts(0)
    z = MPESettings(MPEMode.lowerZone, member_channel_start=1, member_channel_end=7)
    assert not z.accepts(0) and z.accepts(1) and z.accepts(7) and not z.accepts(8)
    assert MPEMode.upperZone.is_mpe and not MPEMode.off.is_mpe


def test_mpe_from_settings_defaults(tmp_path):
    st = Settings(tmp_path / "s.json")
    s = MPESettings.from_settings(st)
    assert s == MPESettings()
    st.update({"mpeMode": "MPE Upper Zone", "mpePitchBendRange": 0, "mpeMemberChannelEnd": 0})
    s = MPESettings.from_settings(st)
    assert s.mode is MPEMode.upperZone and s.bend_range_semitones == 48 and s.member_channel_end == 15


def test_mpe_status_strings():
    assert pitch_bend_status(0.5, 0, 48) == "Pitch bend ch 1: 2400 cents"
    assert timbre_status(1.0, 2) == "CC74 timbre ch 3: 127"
    assert poly_pressure_status(0.5, 60, 1) == "Poly pressure ch 2 note 60: 63"
