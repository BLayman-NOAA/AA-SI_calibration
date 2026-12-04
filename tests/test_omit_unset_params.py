# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: NOAA Fisheries
"""Calibration parameters the calibration gives no value for can be left out.

An EK80 calibration file reports no angle sensitivity (HB2407's leave the
element empty), so the standardized record holds null. Passed to echopype as
None it lands in the Sv dataset and the split-beam angle step fails on it;
left out, echopype uses the value the raw file records.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from aa_si_calibration import calibration as calibration_module

CH_18 = "WBT 400479-15 ES18_ES"
CH_38 = "WBT 400528-15 ES38-7_ES"
EK60_RAW = (
    Path(__file__).parent.parent
    / "notebooks/example_data/ek60_raw_file_input_folder/D20160725-T205832.raw"
)

ANGLE_SENSITIVITIES = ("angle_sensitivity_athwartship", "angle_sensitivity_alongship")


def _record(frequency, gain, major_sensitivity=None):
    return {
        "gain_correction": [gain],
        "sa_correction": [-0.1],
        "equivalent_beam_angle": -20.7,
        "beamwidth_transmit_major": [6.3],
        "beamwidth_transmit_minor": [6.3],
        "echoangle_major": [-0.15],
        "echoangle_minor": [0.24],
        "echoangle_major_sensitivity": major_sensitivity,
        "echoangle_minor_sensitivity": None,
        "absorption_indicative": 0.009,
        "sound_speed_indicative": 1492.4,
        "frequency": [frequency],
        "transmit_duration_nominal": 0.001024,
        "transmit_power": 1000.0,
        "source_filenames": ["CalibrationDataFile.xml"],
        "source_file_type": ".xml",
    }


def _extract(calibration_dict, **kwargs):
    return calibration_module.extract_standardized_calibration_parameters(
        calibration_dict,
        {"a.raw": {CH_18: "cal-18", CH_38: "cal-38"}},
        filename="a.raw",
        **kwargs,
    )


def test_unset_parameters_are_returned_by_default():
    out = _extract({"cal-18": _record(18000.0, 23.0), "cal-38": _record(38000.0, 27.2)})

    for name in ANGLE_SENSITIVITIES:
        assert out["cal_params"][name] == [None, None]


def test_omit_unset_leaves_them_out_and_keeps_the_rest():
    out = _extract(
        {"cal-18": _record(18000.0, 23.0), "cal-38": _record(38000.0, 27.2)},
        omit_unset=True,
    )

    for name in ANGLE_SENSITIVITIES:
        assert name not in out["cal_params"]
    assert out["cal_params"]["gain_correction"] == [23.0, 27.2]
    assert out["cal_params"]["angle_offset_athwartship"] == [-0.15, -0.15]
    assert len(out["cal_params"]) == 7


def test_a_parameter_set_on_one_channel_is_kept():
    out = _extract(
        {
            "cal-18": _record(18000.0, 23.0),
            "cal-38": _record(38000.0, 27.2, major_sensitivity=[18.0]),
        },
        omit_unset=True,
    )

    assert out["cal_params"]["angle_sensitivity_athwartship"] == [None, 18.0]
    assert "angle_sensitivity_alongship" not in out["cal_params"]


@pytest.fixture
def printed(monkeypatch):
    lines = []
    monkeypatch.setattr(
        calibration_module._console, "console_print",
        lambda *a, **_k: lines.append(" ".join(map(str, a))),
    )
    return lines


@pytest.mark.parametrize("omit_unset", [False, True])
def test_a_parameter_set_on_one_channel_is_reported(printed, omit_unset):
    out = _extract(
        {
            "cal-18": _record(18000.0, 23.0),
            "cal-38": _record(38000.0, 27.2, major_sensitivity=[18.0]),
        },
        omit_unset=omit_unset,
    )

    assert out["cal_params"]["angle_sensitivity_athwartship"] == [None, 18.0]
    assert "WARNING: a.raw has 1 calibration parameter(s)" in printed[0]
    assert printed[1:] == [f"  - angle_sensitivity_athwartship: no value on {CH_18}"]


def test_parameters_unset_on_every_channel_are_not_reported(printed):
    _extract({"cal-18": _record(18000.0, 23.0), "cal-38": _record(38000.0, 27.2)})

    assert printed == []


@pytest.mark.slow
@pytest.mark.skipif(not EK60_RAW.exists(), reason="EK60 example data not available")
def test_sv_is_computed_with_an_angle_parameter_set_on_some_channels(printed):
    import echopype as ep

    echodata = ep.open_raw(EK60_RAW, sonar_model="EK60")
    beam = echodata["Sonar/Beam_group1"]
    channels = [str(ch) for ch in beam.channel.values]
    records = {
        f"cal-{index}": _record(
            float(frequency), 25.0, major_sensitivity=[21.9] if index else None
        )
        for index, frequency in enumerate(beam["frequency_nominal"].values)
    }

    out = calibration_module.extract_standardized_calibration_parameters(
        records,
        {EK60_RAW.name: dict(zip(channels, records))},
        filename=EK60_RAW.name,
        echodata=echodata,
        omit_unset=True,
    )
    ds_Sv = ep.calibrate.compute_Sv(
        echodata, cal_params=out["cal_params"], env_params=out["env_params"]
    )

    assert np.isfinite(ds_Sv["Sv"].values).mean() > 0.9
    assert printed[1:] == [
        f"  - angle_sensitivity_athwartship: no value on {channels[0]}"
    ]
