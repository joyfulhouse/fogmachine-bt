"""Mode semantics (issue #7): device stores always/timer; Nimble vs Advanced
is derived from the schedule, exactly as the OEM app displays it.

Fixtures are raw query-all replies captured from a field FG11777 (issue #7);
they contain no device identifiers. The app showed "Nimble" for the first and
"Advanced" for the second: both carry mode char '1', and the only difference
is time window 01's enabled flag.
"""

from __future__ import annotations

import pytest

from custom_components.fogmachine_bt.fogmachine import protocol as p

FIELD_NIMBLE = (
    "EE1000000031,EE10011,EE10021,EE10030000000,EE10040,EE10050,"
    "EE100600000002359,EE100601108080900,EE100602109151415,"
    "EE100603115001530,EE10070000006000060,."
)
FIELD_ADVANCED = (
    "EE1000000031,EE10011,EE10021,EE10030000000,EE10040,EE10050,"
    "EE100600000002359,EE100601008080900,EE100602109151415,"
    "EE100603115001530,EE10070000006000060,."
)
# Nimble with slots 01-03 never configured (device omits those blocks).
FIELD_NIMBLE_SLOT0_ONLY = (
    "EE1000000031,EE10011,EE10021,EE10030000000,EE10040,EE10050,"
    "EE100600000002359,EE10070000006000060,."
)


def test_field_frames_derive_nimble_vs_advanced():
    nimble = p.parse_query_all(FIELD_NIMBLE)
    advanced = p.parse_query_all(FIELD_ADVANCED)
    assert nimble.mode_char == advanced.mode_char == p.MODE_TIMER
    assert nimble.mode == "nimble"
    assert advanced.mode == "advanced"
    assert p.parse_query_all(FIELD_NIMBLE_SLOT0_ONLY).mode == "nimble"


def test_field_frame_other_fields_unchanged():
    st = p.parse_query_all(FIELD_NIMBLE)
    assert st.power_on is False  # '1' = off (inverted)
    assert st.weekdays == [True] * 7
    assert st.time_customizable is True and st.freq_customizable is True
    assert st.time_entries[0] == p.TimeEntry(0, True, 0, 0, 23, 59)
    assert st.time_entries[1] == p.TimeEntry(1, False, 8, 8, 9, 0)
    assert st.freq_entries[0] == p.FreqEntry(0, True, 60, 60)
    # Running time is decoded as HHMMSS per the decompiled app. The reporter's
    # firmware reads this field as hours; that is unresolved (issue #7), so
    # this pins the current behaviour rather than endorsing it.
    assert st.running_seconds == 31


def _swap(frame: str, old: str, new: str) -> str:
    assert old in frame
    return frame.replace(old, new)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("EE10030000000", "EE10030000001"),  # Sunday off
        ("EE10040,", "EE10041,"),  # time customization off
        ("EE10050,", "EE10051,"),  # frequency customization off
        ("EE100600000002359", "EE100600100002359"),  # window 0 disabled
        ("EE100600000002359", "EE100600000002300"),  # window 0 not all-day
        ("EE100603115001530", "EE100603015001530"),  # window 3 enabled
    ],
)
def test_any_departure_from_nimble_schedule_is_advanced(old, new):
    assert p.parse_query_all(_swap(FIELD_NIMBLE, old, new)).mode == "advanced"


def test_always_mode_ignores_schedule():
    st = p.parse_query_all(_swap(FIELD_ADVANCED, "EE10021,", "EE10020,"))
    assert st.mode_char == p.MODE_ALWAYS
    assert st.mode == "always"


def test_missing_schedule_data_never_counts_as_nimble():
    st = p.parse_query_all("EE10021,.")
    assert st.mode == "advanced"


def test_legacy_char_2_still_reads_as_advanced():
    assert p.parse_query_all("EE10022,.").mode == "advanced"


def test_build_mode_never_emits_unverified_ee0202():
    assert p.build_mode(p.MODE_ALWAYS) == b"EE0200."
    assert p.build_mode(p.MODE_TIMER) == b"EE0201."
    with pytest.raises(ValueError):
        p.build_mode("2")


def test_legacy_name_to_char_mapping_never_yields_ee0202():
    # sources/ha-scan/ble_verify.py (immutable, not edited) re-sends the
    # current mode via {name: char} from MODE_NAMES. With derived names this
    # must re-send always/nimble correctly and refuse "advanced", never
    # emitting EE0202.
    to_char = {name: char for char, name in p.MODE_NAMES.items()}
    assert p.build_mode(to_char["always"]) == b"EE0200."
    assert p.build_mode(to_char["nimble"]) == b"EE0201."
    with pytest.raises(ValueError):
        p.build_mode(to_char["advanced"])
