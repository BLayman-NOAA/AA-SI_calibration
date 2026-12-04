"""Calibration extraction and pipeline orchestration.

Provides functions for extracting calibration parameters from echopype EchoData objects, 
and converting between standardized and comparison formats
"""

import echopype as ep
from pathlib import Path
import numpy as np
import xarray as xr
import matplotlib.pyplot as plt
import hashlib
import json
import os
import re
import tempfile

from aa_si_calibration.utils import CalibrationFlags

from aa_si_calibration import _artifacts
from aa_si_calibration import _console
from aa_si_calibration import _storage
from aa_si_calibration.raw_reader_api import process_raw_folder, save_yaml
from aa_si_calibration import manufacturer_file_parsers
from aa_si_calibration import standardized_file_lib
from aa_si_calibration.averaging import calibration_coverage
from aa_si_calibration.calibration_checks import print_warnings, sphere_warnings
from aa_si_calibration.mapping_algorithm import (
    DEFAULT_TOLERANCES,
    load_raw_configs,
    load_calibration_data_from_single_files,
    build_mapping,
    save_mapping_files,
    print_mapping_preview,
    handle_unused_calibration_files,
    resolve_conflicts_interactive,
    check_for_conflicts,
    apply_conflict_choices,
    describe_conflicts,
    print_conflict_report,
    check_required_calibration_params,
    verify_calibration_file_usage,
    keys_are_file_stems,
)
from aa_si_calibration.standardized_file_lib import (
    remap_to_short_keys,
    print_short_key_summary,
    calibration_key_to_filename,
)
from aa_si_calibration.provenance import (
    build_calibration_provenance,
    save_calibration_provenance,
    print_provenance_summary,
)
import yaml



def get_pulse_length_indicies(transmit_duration, pulse_length_table):
    """Find indices for pulse lengths that match transmit durations within tolerance.
    
    Args:
        transmit_duration: Array of transmit durations for each frequency
        pulse_length_table: 2D table of pulse lengths organized by frequency and pulse length
        
    Returns:
        list: Indices of matching pulse lengths for each frequency
    """
    indicies = []
    # for every row in table
    for i in range(len(pulse_length_table)):
        frequency_list = pulse_length_table[i]
        # check for match with corresponding transmit duration at that frequency
        for k in range(len(frequency_list)):
            pulse_length = frequency_list[k]
            if(abs(pulse_length - transmit_duration[i]) < .000001):
                # append indicies of matches
                indicies.append(k)
                break
    return indicies


def check_parameter_changes(parameter_data, parameter_name, channels, changes, flags):
    """Helper function to check for parameter changes across pings and channels.
    
    Args:
        parameter_data: 2D array of parameter values [channel][ping]
        parameter_name: Name of the parameter being checked
        channels: Array of channel names
        changes: List to append change info to
        flags: Dictionary to append change info to
    """
    if parameter_data is not None:
        for ch_idx in range(len(parameter_data)):
            for i in range(1, len(parameter_data[ch_idx])):
                if parameter_data[ch_idx][i] != parameter_data[ch_idx][i-1]:
                    change_info = {
                        "parameter": parameter_name,
                        "ping_index": i,
                        "channel": channels[ch_idx] if channels is not None else f"channel_{ch_idx}",
                        "value_before": parameter_data[ch_idx][i-1],
                        "value_after": parameter_data[ch_idx][i]
                    }
                    changes.append(change_info)
                    flags["data_irregularities"]["across_pings"].append(change_info)
                    print(f"WARNING: \nParameter '{change_info['parameter']}' changed on {change_info['channel']} "
                          f"at ping {change_info['ping_index']}: "
                          f"{change_info['value_before']} -> {change_info['value_after']}")


def _safe_extract(echodata, group, field, flags, call_values=True):
    """Extract a parameter from echodata, returning None and logging on failure."""
    try:
        data = echodata[group][field]
        return data.values if call_values else data
    except (KeyError, AttributeError):
        flags["missing_parameters"].append(f"{group}/{field}")
        return None


def extract_netcdf_calibration_parameters(echodata, output_logs_folder):
    """Extract calibration and environmental parameters from echopype netCDF data.
    
    This function extracts various calibration parameters that are supported by echopype,
    including environmental parameters (sound speed, absorption) and calibration parameters
    (gain correction, SA correction, equivalent beam angle).
    
    Args:
        echodata: Echopype EchoData object containing sonar data
        output_logs_folder: Path to folder for saving log files
        
    Returns:
        dict: Dictionary containing:
            - env_params: Environmental parameters (sound_speed, sound_absorption)
            - cal_params: Calibration parameters (gain_correction, sa_correction, equivalent_beam_angle)
            - other_params: Other parameters (channels, transmit_duration, frequency_nominal)
            - channels: Array of channel names
    """
    flags = CalibrationFlags(output_logs_folder)
    if "data_irregularities" not in flags or not isinstance(flags["data_irregularities"], dict):
        flags["data_irregularities"] = {"across_frequencies": [], "across_pings": []}
    flags["data_irregularities"].setdefault("across_frequencies", [])
    flags["data_irregularities"].setdefault("across_pings", [])

    sound_speed_num = _safe_extract(echodata, "Environment", "sound_speed_indicative", flags)
    absorption_num = _safe_extract(echodata, "Environment", "absorption_indicative", flags)
    transmit_duration_num = _safe_extract(echodata, "Sonar/Beam_group1", "transmit_duration_nominal", flags)

    try:
        pulse_length_table = echodata["Vendor_specific"].pulse_length.values
        pulse_length_indicies = get_pulse_length_indicies(transmit_duration_num[:,0], pulse_length_table)
    except (KeyError, AttributeError):
        flags["missing_parameters"].append("Vendor_specific/pulse_length")
        pulse_length_table = None
        pulse_length_indicies = None

    try:
        gain_correction_table = echodata["Vendor_specific"].gain_correction.values
        gain_correction_num = [gain_correction_table[i][pulse_length_indicies[i]] for i in range(len(gain_correction_table))]
    except (KeyError, AttributeError, IndexError):
        flags["missing_parameters"].append("Vendor_specific/gain_correction")
        gain_correction_num = None

    try:
        sa_correction_table = echodata["Vendor_specific"].sa_correction.values
        sa_correction_num = [sa_correction_table[i][pulse_length_indicies[i]] for i in range(len(sa_correction_table))]
    except (KeyError, AttributeError, IndexError):
        flags["missing_parameters"].append("Vendor_specific/sa_correction")
        sa_correction_num = None

    equivalent_beam_angle_num = _safe_extract(echodata, "Sonar/Beam_group1", "equivalent_beam_angle", flags)
    channels = _safe_extract(echodata, "Sonar/Beam_group1", "channel", flags)
    frequency_nominal = _safe_extract(echodata, "Sonar/Beam_group1", "frequency_nominal", flags)
    sonar_software_version = _safe_extract(echodata, "Sonar", "sonar_software_version", flags, call_values=False)
    beamwidth_twoway_athwartship = _safe_extract(echodata, "Sonar/Beam_group1", "beamwidth_twoway_athwartship", flags)
    beamwidth_twoway_alongship = _safe_extract(echodata, "Sonar/Beam_group1", "beamwidth_twoway_alongship", flags)
    angle_offset_athwartship = _safe_extract(echodata, "Sonar/Beam_group1", "angle_offset_athwartship", flags)
    angle_offset_alongship = _safe_extract(echodata, "Sonar/Beam_group1", "angle_offset_alongship", flags)
    angle_sensitivity_athwartship = _safe_extract(echodata, "Sonar/Beam_group1", "angle_sensitivity_athwartship", flags)
    angle_sensitivity_alongship = _safe_extract(echodata, "Sonar/Beam_group1", "angle_sensitivity_alongship", flags)
    sample_interval = _safe_extract(echodata, "Sonar/Beam_group1", "sample_interval", flags)
    transmit_power = _safe_extract(echodata, "Sonar/Beam_group1", "transmit_power", flags)
    transmit_bandwidth = _safe_extract(echodata, "Sonar/Beam_group1", "transmit_bandwidth", flags)

    # Log missing parameters
    for param in flags["missing_parameters"]:
        print(f"Missing parameter: {param}")

    # flag differences across sound speed frequencies at first ping 
    if sound_speed_num is not None and frequency_nominal is not None:
        if not all(f == sound_speed_num[0][0] for f in sound_speed_num[:, 0]):
            print("Warning: Different sound speed values detected across frequencies:")
            for i in range(len(sound_speed_num)):
                print(f"  - Frequency {frequency_nominal[i]} Hz: sound speed = {sound_speed_num[i][0]} m/s")
                flags["data_irregularities"]["across_frequencies"].append(f"Different sound speed values across frequencies: {frequency_nominal[i]} Hz has {sound_speed_num[i][0]} m/s")

    # check for change in parameters across pings and log to JSON
    changes = []

    # Use helper function for each parameter
    check_parameter_changes(sample_interval, "sample_interval", channels, changes, flags)
    check_parameter_changes(transmit_duration_num, "transmit_duration", channels, changes, flags)
    check_parameter_changes(transmit_power, "transmit_power", channels, changes, flags)
    check_parameter_changes(transmit_bandwidth, "transmit_bandwidth", channels, changes, flags)
    check_parameter_changes(absorption_num, "absorption", channels, changes, flags)
    check_parameter_changes(sound_speed_num, "sound_speed", channels, changes, flags)

    flags.save()

    # Process parameters for return (handle None values)
    if sound_speed_num is not None:
        sound_speed_num = sound_speed_num[0][0]
    if absorption_num is not None:
        absorption_num = absorption_num[:, 0]
    if transmit_duration_num is not None:
        transmit_duration_num = transmit_duration_num[:, 0]
    if sample_interval is not None:
        sample_interval = sample_interval[:, 0]
    if transmit_power is not None:
        transmit_power = transmit_power[:, 0]
    if transmit_bandwidth is not None:
        transmit_bandwidth = transmit_bandwidth[:, 0]

    env_params = {
        "sound_speed": sound_speed_num,
        "sound_absorption": absorption_num
    }

    cal_params = {
        "gain_correction": gain_correction_num,
        "sa_correction": sa_correction_num,
        "equivalent_beam_angle": equivalent_beam_angle_num,
        "beamwidth_athwartship": beamwidth_twoway_athwartship,
        "beamwidth_alongship": beamwidth_twoway_alongship,
        "angle_offset_athwartship": angle_offset_athwartship,
        "angle_offset_alongship": angle_offset_alongship,
        "angle_sensitivity_athwartship": angle_sensitivity_athwartship,
        "angle_sensitivity_alongship": angle_sensitivity_alongship
    }

    other_params = {
        "channel": channels,
        "transmit_duration_nominal": transmit_duration_num,
        "frequency_nominal": frequency_nominal,
        "sample_interval": sample_interval,
        "transmit_power": transmit_power,
        "sonar_software_version": sonar_software_version,
        "transmit_bandwidth": transmit_bandwidth
    }

    return {
        "env_params" : env_params,
        "cal_params" : cal_params,
        "other_params" : other_params,
        "channel" : channels
    }


#: Standardized field name -> where the same value sits in the structure
#: extract_netcdf_calibration_parameters returns. Only the fields
#: extract_standardized_calibration_parameters reads are listed; anything
#: absent falls back to None, which is what a calibration file missing that
#: field would give.
_STORED_FIELD_SOURCES = {
    "gain_correction": ("cal_params", "gain_correction"),
    "sa_correction": ("cal_params", "sa_correction"),
    "equivalent_beam_angle": ("cal_params", "equivalent_beam_angle"),
    "beamwidth_transmit_major": ("cal_params", "beamwidth_athwartship"),
    "beamwidth_transmit_minor": ("cal_params", "beamwidth_alongship"),
    "echoangle_major": ("cal_params", "angle_offset_athwartship"),
    "echoangle_minor": ("cal_params", "angle_offset_alongship"),
    "echoangle_major_sensitivity": ("cal_params", "angle_sensitivity_athwartship"),
    "echoangle_minor_sensitivity": ("cal_params", "angle_sensitivity_alongship"),
    "absorption_indicative": ("env_params", "sound_absorption"),
    "frequency": ("other_params", "frequency_nominal"),
    "transmit_duration_nominal": ("other_params", "transmit_duration_nominal"),
    "transmit_power": ("other_params", "transmit_power"),
    "transmit_bandwidth": ("other_params", "transmit_bandwidth"),
    "sample_interval": ("other_params", "sample_interval"),
}


def _stored_channel_value(values, index):
    """One channel's value out of a per-channel array, as a plain Python type."""
    if values is None:
        return None
    value = values[index]
    if hasattr(value, "tolist"):
        value = value.tolist()
    return standardized_file_lib.json_safe(value)


def _stored_channel_data(stored, index, filename):
    """One channel's recorded values under the standardized field names.

    These are the values the raw file carries itself, which is what echopype
    calibrates with when no calibration file is supplied at all.
    """
    data = {
        std_key: _stored_channel_value(stored[group].get(field), index)
        for std_key, (group, field) in _STORED_FIELD_SOURCES.items()
    }
    # One value for the file rather than one per channel.
    data["sound_speed_indicative"] = standardized_file_lib.json_safe(
        stored["env_params"].get("sound_speed")
    )
    data["source_filenames"] = [filename]
    data["source_file_type"] = ".raw"
    return data


def _beam_group(echodata, waveform_mode, encode_mode):
    """The beam group echopype calibrates for these modes."""
    from echopype.echodata.simrad import retrieve_correct_beam_group  # noqa: PLC0415

    return retrieve_correct_beam_group(echodata, waveform_mode, encode_mode)


def _unwrap(value):
    """Unwrap single-element list/tuple to scalar."""
    if isinstance(value, (list, tuple)) and len(value) == 1:
        return value[0]
    return value


def _is_frequency_dependent(cal_data):
    """Whether a calibration record holds values at several frequency points."""
    frequency = cal_data.get("frequency")
    return isinstance(frequency, (list, tuple)) and len(frequency) > 1


def _nominal_frequency(cal_data):
    """The single frequency a channel is described by in other_params."""
    if not _is_frequency_dependent(cal_data):
        return _unwrap(cal_data.get("frequency"))
    nominal = cal_data.get("nominal_transducer_frequency")
    if nominal is not None:
        return nominal
    start, end = cal_data.get("frequency_start"), cal_data.get("frequency_end")
    if start is not None and end is not None:
        return (start + end) / 2
    return None


#: How echopype carries a broadband channel's nominal-frequency value to
#: frequency f when it fills the value itself: value, nominal frequency and f
#: in, value at f out. echopype uses a value it is given as is, so an FM record
#: that holds only the nominal value is carried the same way here.
_NOMINAL_SCALING = {
    "equivalent_beam_angle": lambda value, nominal, f: value + 20 * np.log10(nominal / f),
    "beamwidth_transmit_major": lambda value, nominal, f: value * nominal / f,
    "beamwidth_transmit_minor": lambda value, nominal, f: value * nominal / f,
    "echoangle_major_sensitivity": lambda value, nominal, f: value * f / nominal,
    "echoangle_minor_sensitivity": lambda value, nominal, f: value * f / nominal,
}


def _per_frequency(cal_data, std_key):
    """A parameter's values at each frequency point of an FM record.

    A value the record holds per point is used as it is. A single value of a
    field in _NOMINAL_SCALING is the value at the record's nominal transducer
    frequency, and is carried to each point the way echopype carries its own.

    Returns:
        tuple | None: ``(frequencies, values)`` as float arrays, with null as
        NaN, or None when the record is not FM or holds no usable value.
    """
    if not _is_frequency_dependent(cal_data):
        return None
    freq = np.array(cal_data["frequency"], dtype=float)
    values = cal_data.get(std_key)
    if isinstance(values, (list, tuple)) and len(values) == len(freq):
        return freq, np.array([np.nan if v is None else v for v in values], dtype=float)
    value = _unwrap(values)
    nominal = cal_data.get("nominal_transducer_frequency")
    scale = _NOMINAL_SCALING.get(std_key)
    if scale is None or not isinstance(value, (int, float)) or not nominal:
        return None
    return freq, scale(float(value), float(nominal), freq)


def _frequency_curves(channel_data_list, channel_ids, std_key):
    """One calibration parameter as the frequency-dependent form echopype takes.

    Args:
        channel_data_list: One standardized record per channel.
        channel_ids: The channels, in the same order.
        std_key: The standardized field name.

    Returns:
        xr.DataArray | None: Dims ``(cal_channel_id, cal_frequency)`` over the
        union of the FM channels' frequency points, or None when no channel has
        this parameter per frequency. An FM channel's row is its values at its
        own points (see :func:`_per_frequency`), interpolated onto the union
        within the span of those points and NaN outside it. A channel with one
        value is that value at every frequency.
    """
    curves = []
    for cal_data in channel_data_list:
        curve = _per_frequency(cal_data, std_key)
        if curve is not None:
            order = np.argsort(curve[0])
            curve = (curve[0][order], curve[1][order])
        curves.append(curve)
    if all(curve is None for curve in curves):
        return None

    grid = np.unique(np.concatenate([c[0] for c in curves if c is not None]))
    rows = []
    for cal_data, curve in zip(channel_data_list, curves):
        if curve is not None:
            rows.append(np.interp(grid, curve[0], curve[1], left=np.nan, right=np.nan))
            continue
        value = _unwrap(cal_data.get(std_key))
        constant = float(value) if isinstance(value, (int, float)) else np.nan
        rows.append(np.full(grid.size, constant))
    return xr.DataArray(
        np.vstack(rows),
        dims=("cal_channel_id", "cal_frequency"),
        coords={"cal_channel_id": list(channel_ids), "cal_frequency": grid},
    )


def _centre_frequency(echodata, beam_group, channel_id, cal_data):
    """A channel's transmit centre frequency, from the file or the record.

    The file's transmit band at the first ping that has one, which is where
    echopype evaluates the calibration; otherwise the middle of the
    calibration's own band.
    """
    try:
        beam = echodata[beam_group]
        start = np.asarray(beam["transmit_frequency_start"].sel(channel=channel_id).values, float)
        stop = np.asarray(beam["transmit_frequency_stop"].sel(channel=channel_id).values, float)
        centre = ((start + stop) / 2).ravel()
        centre = centre[np.isfinite(centre)]
        if centre.size:
            return float(centre[0])
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        pass
    start, end = cal_data.get("frequency_start"), cal_data.get("frequency_end")
    if start is None or end is None:
        return None
    return (start + end) / 2


def _calibration_gap_warning(filename, channel_id, cal_key, cal_data, centre):
    """The warning for a channel whose centre frequency its calibration misses.

    Returns:
        str | None: The warning, or None when the calibration covers the
        centre frequency, or the centre is unknown.
    """
    if centre is None:
        return None
    coverage = calibration_coverage(cal_data)
    if any(low <= centre <= high for low, high in coverage):
        return None
    below = [high for _, high in coverage if high < centre]
    above = [low for low, _ in coverage if low > centre]
    gap = (
        f"between {max(below):.0f} and {min(above):.0f} Hz" if below and above
        else f"outside its band of {coverage[0][0]:.0f}-{coverage[-1][1]:.0f} Hz"
        if coverage else "anywhere"
    )
    return (
        f"WARNING: {filename} channel {channel_id} is calibrated with {cal_key}, "
        f"which has no calibration at the channel's centre frequency of "
        f"{centre:.0f} Hz ({gap}). echopype interpolates across the gap, which "
        f"may be a sphere's target strength null; outside the band it gives NaN."
    )


def _is_unset(value):
    """Whether a calibration parameter has no value on any channel."""
    if value is None:
        return True
    return isinstance(value, list) and all(item is None for item in value)


def _warn_partly_set(cal_params, channel_ids, filename):
    """Report parameters with a value on some channels and none on others.

    echopype takes such a parameter as given, and a step that needs it on
    every channel stops at a channel without it. Sv does not read the angle
    parameters, so a gap in one of those only matters to a run that computes
    split-beam angles.
    """
    partly_set = {
        name: [
            str(channel_id)
            for channel_id, item in zip(channel_ids, value) if item is None
        ]
        for name, value in cal_params.items()
        if isinstance(value, list) and not _is_unset(value)
        and any(item is None for item in value)
    }
    if not partly_set:
        return
    _console.console_print(
        f"\nWARNING: {filename} has {len(partly_set)} calibration parameter(s) "
        f"with a value on some channels and none on others. They are passed on "
        f"as they are, and a step that needs one on every channel, such as the "
        f"split-beam angles, stops at a channel without it:"
    )
    for name, without in partly_set.items():
        _console.console_print(f"  - {name}: no value on {', '.join(without)}")


def extract_standardized_calibration_parameters(
    calibration_dict, mapping_dict, filename=None, echodata=None, raw_file_path=None,
    unmapped_channels="warn", output_logs_folder=None, waveform_mode=None,
    encode_mode=None, omit_unset=False,
):
    """Extract standardized calibration parameters in the comparison format.

    Reverses the per-channel standardized format stored in *calibration_dict*
    back into the ``(cal_params, env_params, other_params)`` structure used by
    :func:`comparison.run_full_calibration_comparison` and
    :func:`print_calibration_values`, and accepted by
    ``echopype.calibrate.compute_Sv``.

    This is the inverse of
    :func:`standardized_file_lib.convert_params_to_standardized_names`.

    When any channel's calibration is frequency dependent (FM, with several
    frequency points), each per-frequency parameter is returned as an
    ``xr.DataArray`` with dims ``(cal_channel_id, cal_frequency)``, the form
    echopype interpolates at each ping's centre frequency. A channel whose
    centre frequency falls outside the bands its calibration covers is
    reported on the terminal, since echopype then interpolates across a gap
    that may be a sphere null. An FM record's single equivalent beam angle,
    beam width or angle sensitivity is its value at the nominal transducer
    frequency, and is carried across the band as echopype carries its own,
    because echopype uses a supplied value as given. Parameters with one value
    per channel and no FM channel stay lists.

    Args:
        calibration_dict: ``{cal_key: {standardized_param: value, …}, …}``
            as returned by :func:`generate_standardized_cal_mapping`.
        mapping_dict: ``{filename: {channel_id: cal_key, …}, …}``
            as returned by :func:`generate_standardized_cal_mapping`.
        filename: Raw filename whose channels to extract.  If *None*, the
            first filename in *mapping_dict* is used.
        echodata: Optional EchoData object.  If provided, channel ordering
            is taken from the beam group echopype will calibrate, to
            guarantee alignment with echopype arrays.
        raw_file_path: Optional full or relative path to a raw file; its
            basename is used as *filename* when *filename* is not given
            directly. Convenience for callers (e.g. a per-file recipe step)
            that only have the raw file's path, not its bare name as it
            appears in *mapping_dict*.
        unmapped_channels: What to do about a channel the mapping does not
            cover. ``"warn"`` (the default) reports it on the terminal and
            falls back to the values the raw file itself records, which is what
            echopype would calibrate that channel with given no calibration
            file at all. ``"error"`` raises instead. The fallback needs
            *echodata*; without it a warn run raises the same way an error run
            would.
        output_logs_folder: Where the fallback writes its calibration flags.
            A temporary folder is used when omitted, which is usually what a
            per-file recipe step wants: several files reading the fallback at
            once would otherwise race on one flags file.
        waveform_mode: The ``waveform_mode`` the Sv step passes to echopype,
            ``"CW"`` or ``"BB"``. Selects the beam group whose channels are
            extracted, which matters for an EK80 file that mixes CW and FM
            channels: echopype calibrates one beam group at a time and needs
            parameters for exactly its channels. When None, the first beam
            group is used. Needs *echodata*.
        encode_mode: The ``encode_mode`` the Sv step passes to echopype,
            ``"complex"`` or ``"power"``. Given with *waveform_mode* or not
            at all.
        omit_unset: Leave out of ``cal_params`` every parameter the
            calibration gives no value for on any channel, so echopype uses
            the value the raw file records. An EK80 calibration file reports
            no angle sensitivity, and a None passed on in its place ends up in
            the Sv dataset, where echopype's split-beam angle step fails on
            it. False (the default) returns every parameter, unset or not.
            A parameter with a value on some channels and none on others is
            returned as it is either way, and reported on the terminal.

    Returns:
        dict with keys ``cal_params``, ``env_params``, ``other_params``.
        ``other_params["unmapped_channels"]`` names the channels that fell back
        to the file's own values, empty when the mapping covered every channel.

    Raises:
        ValueError: For an unknown *unmapped_channels* mode, a channel the
            mapping does not cover when there is no fallback (``"error"``
            mode, no *echodata*, a broadband extraction, whose stored values
            are CW only, or a channel outside the first beam group, which is
            the only one the stored values are read from), *waveform_mode*
            or *encode_mode* given without the other, or *waveform_mode*
            without *echodata*.
    """
    if unmapped_channels not in ("warn", "error"):
        raise ValueError(
            f"Unknown unmapped_channels mode: {unmapped_channels!r}. "
            "Use 'warn' or 'error'."
        )
    if (waveform_mode is None) != (encode_mode is None):
        raise ValueError(
            "waveform_mode and encode_mode select a beam group together; give "
            "both or neither."
        )
    if waveform_mode is not None and echodata is None:
        raise ValueError("waveform_mode selects a beam group, so it needs echodata.")
    if filename is None and raw_file_path is not None:
        filename = Path(raw_file_path).name
    if filename is None:
        filename = next(iter(mapping_dict))

    file_channels = mapping_dict[filename]

    # Determine channel ordering
    beam_group = "Sonar/Beam_group1"
    if waveform_mode is not None:
        beam_group = _beam_group(echodata, waveform_mode, encode_mode)
    if echodata is not None:
        ordered_channel_ids = list(echodata[beam_group].channel.values)
    else:
        ordered_channel_ids = list(file_channels.keys())
    broadband = waveform_mode == "BB"

    # Collect per-channel standardized data, noting the channels the mapping
    # does not cover so they can fall back to the file's own values below.
    channel_data_list = []
    unmapped = []
    for index, channel_id in enumerate(ordered_channel_ids):
        cal_key = file_channels.get(channel_id)
        if cal_key is None:
            if unmapped_channels == "error" or echodata is None or broadband:
                raise ValueError(
                    f"Channel '{channel_id}' not found in mapping for "
                    f"'{filename}'"
                    + (
                        ". A broadband channel cannot fall back to the values "
                        "the raw file records, which are CW only."
                        if broadband and unmapped_channels != "error" else ""
                    )
                )
            unmapped.append((index, channel_id))
            channel_data_list.append(None)
            continue
        cal_data = calibration_dict.get(cal_key)
        if cal_data is None:
            raise ValueError(
                f"Calibration key '{cal_key}' not found in calibration_dict"
            )
        channel_data_list.append(cal_data)

    if unmapped:
        _console.console_print(
            f"\nWARNING: {filename} has {len(unmapped)} channel(s) with no "
            f"matching calibration. Falling back to the values the raw file "
            f"records for them, which is what echopype would calibrate with "
            f"given no calibration file at all:"
        )
        for _, channel_id in unmapped:
            _console.console_print(f"  - {channel_id}")
        _console.console_print(
            "  Set unmapped_channels: error on this step to stop instead."
        )
        if output_logs_folder is None:
            with tempfile.TemporaryDirectory() as logs_dir:
                stored = extract_netcdf_calibration_parameters(echodata, logs_dir)
        else:
            stored = extract_netcdf_calibration_parameters(
                echodata, output_logs_folder
            )
        # The stored values follow the first beam group's channel order.
        stored_order = list(echodata["Sonar/Beam_group1"].channel.values)
        for index, channel_id in unmapped:
            if channel_id not in stored_order:
                raise ValueError(
                    f"Channel '{channel_id}' not found in mapping for "
                    f"'{filename}', and it cannot fall back to the values the "
                    f"raw file records, which are read from the first beam "
                    f"group only."
                )
            channel_data_list[index] = _stored_channel_data(
                stored, stored_order.index(channel_id), filename
            )

    def _collect(std_key):
        """Collect a per-channel field into a list, unwrapping arrays."""
        return [_unwrap(cd.get(std_key)) for cd in channel_data_list]

    def _scalar(std_key):
        """Get a scalar field from the first channel."""
        return _unwrap(channel_data_list[0].get(std_key)) if channel_data_list else None

    def _param(std_key):
        """A calibration parameter: a frequency curve when any channel has one."""
        curve = _frequency_curves(channel_data_list, ordered_channel_ids, std_key)
        return _collect(std_key) if curve is None else curve

    for channel_id, cal_data in zip(ordered_channel_ids, channel_data_list):
        if _is_frequency_dependent(cal_data):
            centre = _centre_frequency(echodata, beam_group, channel_id, cal_data)
            warning = _calibration_gap_warning(
                filename, channel_id, file_channels.get(channel_id), cal_data, centre
            )
            if warning:
                _console.console_print(warning)

    # Reverse mapping from standardized names to comparison format names.
    # See convert_params_to_standardized_names for the forward direction.
    cal_params = {
        "gain_correction": _param("gain_correction"),
        "sa_correction": _param("sa_correction"),
        "equivalent_beam_angle": _param("equivalent_beam_angle"),
        "beamwidth_athwartship": _param("beamwidth_transmit_major"),
        "beamwidth_alongship": _param("beamwidth_transmit_minor"),
        "angle_offset_athwartship": _param("echoangle_major"),
        "angle_offset_alongship": _param("echoangle_minor"),
        "angle_sensitivity_athwartship": _param("echoangle_major_sensitivity"),
        "angle_sensitivity_alongship": _param("echoangle_minor_sensitivity"),
    }
    _warn_partly_set(cal_params, ordered_channel_ids, filename)
    if omit_unset:
        cal_params = {
            name: value for name, value in cal_params.items()
            if not _is_unset(value)
        }

    env_params = {
        "sound_speed": _scalar("sound_speed_indicative"),
        "sound_absorption": _collect("absorption_indicative"),
    }

    other_params = {
        "channel": ordered_channel_ids,
        "frequency_nominal": [_nominal_frequency(cd) for cd in channel_data_list],
        "transmit_duration_nominal": _collect("transmit_duration_nominal"),
        "transmit_power": _collect("transmit_power"),
        "transmit_bandwidth": _collect("transmit_bandwidth"),
        "sample_interval": _collect("sample_interval"),
        "source_filenames_across_channels": (
            channel_data_list[0].get("source_filenames") if channel_data_list else None
        ),
        "source_file_type": (
            channel_data_list[0].get("source_file_type") if channel_data_list else None
        ),
        "unmapped_channels": [channel_id for _, channel_id in unmapped],
    }

    return {
        "cal_params": cal_params,
        "env_params": env_params,
        "other_params": other_params,
    }


def load_standardized_calibration_parameters(
    output_base,
    filename=None,
    echodata=None,
    single_cal_subdir="single_channel_calibration_files",
    mapping_subdir="mapping_files",
    mapping_filename="channel_mapping.yaml",
):
    """Load standardized calibration files and return comparison-format parameters.

    Reads the mapping YAML and single-channel calibration ``.yaml`` files from
    the pipeline output directory, reconstructs ``calibration_dict`` and
    ``mapping_dict``, and converts them to the ``(cal_params, env_params,
    other_params)`` structure used by
    :func:`comparison.run_full_calibration_comparison`.

    This is a convenience wrapper around
    :func:`extract_standardized_calibration_parameters` for use in a fresh
    session where ``generate_standardized_cal_mapping`` has not been run.

    Args:
        output_base: Root output directory produced by the pipeline (the same
            path passed as *output_base* to
            :func:`generate_standardized_cal_mapping`).
        filename: Raw filename whose channels to extract.  If *None*, the
            first filename in the mapping is used.
        echodata: Optional EchoData object used to guarantee channel ordering
            alignment with echopype arrays.
        single_cal_subdir: Name of the subdirectory containing single-channel
            ``.yaml`` files (default ``"single_channel_calibration_files"``).
        mapping_subdir: Name of the subdirectory containing the mapping YAML
            (default ``"mapping_files"``).
        mapping_filename: Name of the mapping YAML file
            (default ``"channel_mapping.yaml"``).

    Returns:
        dict with keys:
            - ``cal_params``: Calibration parameters.
            - ``env_params``: Environmental parameters.
            - ``other_params``: Other parameters.
            - ``mapping_dict``: The loaded mapping dictionary.
            - ``calibration_dict``: The reconstructed calibration dictionary.
    """
    output_base = Path(output_base)
    cal_files_dir = output_base / single_cal_subdir
    mapping_path = output_base / mapping_subdir / mapping_filename

    if not mapping_path.exists():
        raise FileNotFoundError(f"Mapping file not found: {mapping_path}")
    if not cal_files_dir.exists():
        raise FileNotFoundError(
            f"Single-channel calibration directory not found: {cal_files_dir}"
        )

    # Load the mapping dictionary
    with open(mapping_path, "r", encoding="utf-8") as f:
        mapping_dict = yaml.safe_load(f)

    # Collect all unique calibration keys referenced by the mapping
    cal_keys = set()
    for channels in mapping_dict.values():
        cal_keys.update(channels.values())

    # Load each referenced single-channel calibration file
    calibration_dict = {}
    for cal_key in cal_keys:
        cal_file = cal_files_dir / f"{calibration_key_to_filename(cal_key)}.yaml"
        if not cal_file.exists():
            cal_file = cal_files_dir / f"{calibration_key_to_filename(cal_key)}.yml"
        if not cal_file.exists():
            raise FileNotFoundError(
                f"Calibration file not found for key '{cal_key}' "
                f"(tried .yaml and .yml) in: {cal_files_dir}"
            )
        with open(cal_file, "r", encoding="utf-8") as f:
            calibration_dict[cal_key] = yaml.safe_load(f)

    # Convert to comparison format
    result = extract_standardized_calibration_parameters(
        calibration_dict, mapping_dict, filename=filename, echodata=echodata,
    )

    result["mapping_dict"] = mapping_dict
    result["calibration_dict"] = calibration_dict
    return result


def _formatted(values, fmt):
    """One display string per channel for a calibration parameter.

    Args:
        values: A per-channel list, with None for a missing value, or a
            frequency-dependent ``xr.DataArray`` with dims
            ``(cal_channel_id, cal_frequency)``.
        fmt: Format spec for one value, such as ``".2f"``.

    Returns:
        list: Strings. A frequency curve is summarized by its point count,
        its span, and its value in the middle of the span.
    """
    if not isinstance(values, xr.DataArray):
        return ["null" if v is None else format(v, fmt) for v in values]
    lines = []
    for channel_id in values["cal_channel_id"].values:
        row = values.sel(cal_channel_id=channel_id)
        known = row.dropna("cal_frequency")
        if not known.size:
            lines.append("null")
            continue
        low = float(known["cal_frequency"].min())
        high = float(known["cal_frequency"].max())
        middle = float(known.interp(cal_frequency=(low + high) / 2))
        lines.append(
            f"{known.size} points, {low:.0f}-{high:.0f} Hz, "
            f"{format(middle, fmt)} at {(low + high) / 2:.0f} Hz"
        )
    return lines


def print_calibration_values(echodata, params, title="Calibration Values"):
    """Print formatted calibration parameters with appropriate units and formatting.
    
    Prints calibration parameters in echopype's netCDF format, organizing them by
    Environment, Sonar/Beam_group1, and Vendor_specific groups with proper units.
    
    Args:
        echodata: Echopype EchoData object for unit extraction
        params (dict): Consolidated calibration parameters dict with keys:
            - cal_params: Calibration parameters (gain_correction, sa_correction, equivalent_beam_angle, etc.)
            - env_params: Environmental parameters (sound_speed, sound_absorption)
            - other_params: Other parameters (channel, transmit_duration, frequency_nominal, etc.)
        title (str, optional): Title for the printed output. Defaults to "Calibration Values"
    """
    cal_params = params["cal_params"]
    env_params = params["env_params"]
    other_params = params["other_params"]

    # extract data
    sound_speed_num = env_params["sound_speed"]
    absorption_num = env_params["sound_absorption"]
    
    gain_correction_num = cal_params["gain_correction"]
    sa_correction_num = cal_params["sa_correction"]
    equivalent_beam_angle_num = cal_params["equivalent_beam_angle"]
    beamwidth_athwartship_num = cal_params["beamwidth_athwartship"]
    beamwidth_alongship_num = cal_params["beamwidth_alongship"]
    angle_offset_athwartship_num = cal_params["angle_offset_athwartship"]
    angle_offset_alongship_num = cal_params["angle_offset_alongship"]
    angle_sensitivity_athwartship_num = cal_params["angle_sensitivity_athwartship"]
    angle_sensitivity_alongship_num = cal_params["angle_sensitivity_alongship"]


    channels = other_params.get("channel", None)
    frequency_nominal_num = other_params["frequency_nominal"]
    transmit_duration_num = other_params.get("transmit_duration_nominal", None)
    sonar_software_version_num = other_params.get("sonar_software_version", None)
    sample_interval_num = other_params.get("sample_interval", None)
    transmit_power_num = other_params.get("transmit_power", None)
    transmit_bandwidth_num = other_params.get("transmit_bandwidth", None)


    # format numbers and retrieve units
    transmit_bandwidth = [f"{tb:.1f}" for tb in transmit_bandwidth_num]
    transmit_bandwidth_units = echodata["Sonar/Beam_group1"]["transmit_bandwidth"][0][0].units

    sample_interval = [f"{si:.6f}" for si in sample_interval_num]
    sample_interval_units = echodata["Sonar/Beam_group1"]["sample_interval"][0][0].units

    transmit_power = [f"{tp:.1f}" for tp in transmit_power_num]
    transmit_power_units = echodata["Sonar/Beam_group1"]["transmit_power"][0][0].units

    beamwidth_athwartship = _formatted(beamwidth_athwartship_num, ".2f")
    beamwidth_athwartship_units = "deg"

    beamwidth_alongship = _formatted(beamwidth_alongship_num, ".2f")
    beamwidth_alongship_units = "deg"

    angle_offset_athwartship = _formatted(angle_offset_athwartship_num, ".2f")
    angle_offset_athwartship_units = "deg"

    angle_offset_alongship = _formatted(angle_offset_alongship_num, ".2f")
    angle_offset_alongship_units = "deg"

    angle_sensitivity_athwartship = _formatted(angle_sensitivity_athwartship_num, ".2f")
    angle_sensitivity_athwartship_units = "unitless"

    angle_sensitivity_alongship = _formatted(angle_sensitivity_alongship_num, ".2f")
    angle_sensitivity_alongship_units = "unitless"

    # Sound Speed
    frequency_nominal = [f"{fn:.0f}" for fn in frequency_nominal_num]
    frequency_nominal_units = echodata["Sonar/Beam_group1"].frequency_nominal[0].units

    # Sound Speed
    sound_speed = f"{sound_speed_num:.1f}"
    sound_speed_units = echodata["Environment"].sound_speed_indicative[0][0].units

    # Absorption
    absorption = [f"{a:.4f}" for a in absorption_num]
    absorption_units = echodata["Environment"].absorption_indicative[0][0].units

    # transmit duration
    if(transmit_duration_num is not None):
        transmit_duration = [f"{td:.6f}" for td in transmit_duration_num]
        transmit_duration_units = echodata["Sonar/Beam_group1"].transmit_duration_nominal.units

    gain_correction_units = echodata["Sonar/Beam_group1"].gain_correction.units
    gain_correction = _formatted(gain_correction_num, ".2f")

    sa_correction_units = "dB"
    sa_correction = _formatted(sa_correction_num, ".2f")

    # equivalent_beam_angle
    equivalent_beam_angle = _formatted(equivalent_beam_angle_num, ".2f")

    # ICES convention is tu use "sr" for units, but the values are stored in dB re 1 sr
    equivalent_beam_angle_units = "dB re sr"


    # Print out calibration parameters
    def printValues(title, values, units):
        print(f"\t{title}: ")
        print(f"\t\tUnits: {units}")
        print('\t\t', end='')
        print(*values, sep=f' \n\t\t', end=f"  \n")
        print("")

    print(f"{title}\n\n")

    print("Environment:\n")

    print(f"\tsound_speed_indicative: {sound_speed} {sound_speed_units}\n")

    printValues("absorption_indicative", absorption, absorption_units)


    print("\nSonar/:\n")

    print(f"\tsoftware_version: {sonar_software_version_num}\n")


    print("\nSonar/Beam_group1:\n")

    if(channels is not None):
        print("\tchannel:")
        channel_str = '\n\t\t'.join(channels)
        print(f"\t\t{channel_str}\n")

    printValues("frequency", frequency_nominal, frequency_nominal_units)

    if(transmit_duration_num is not None):
        printValues("transmit_duration_nominal", transmit_duration, transmit_duration_units)

    printValues("equivalent_beam_angle", equivalent_beam_angle, equivalent_beam_angle_units)

    printValues("beamwidth_athwartship", beamwidth_athwartship, beamwidth_athwartship_units)

    printValues("beamwidth_alongship", beamwidth_alongship, beamwidth_alongship_units)

    printValues("angle_offset_athwartship", angle_offset_athwartship, angle_offset_athwartship_units)

    printValues("angle_offset_alongship", angle_offset_alongship, angle_offset_alongship_units)

    printValues("angle_sensitivity_athwartship", angle_sensitivity_athwartship, angle_sensitivity_athwartship_units)

    printValues("angle_sensitivity_alongship", angle_sensitivity_alongship, angle_sensitivity_alongship_units)

    printValues("sample_interval", sample_interval, sample_interval_units)

    printValues("transmit_power", transmit_power, transmit_power_units)

    printValues("transmit_bandwidth", transmit_bandwidth, transmit_bandwidth_units)

    print("\nVendor_specific:\n")

    printValues("gain_correction", gain_correction, gain_correction_units)

    printValues("sa_correction", sa_correction, sa_correction_units)



#: Bumped when the fingerprint's shape or the scan's output format changes, so
#: sidecars written by an older version are treated as stale rather than
#: silently trusted.
_RAW_SCAN_FINGERPRINT_VERSION = 1

#: Sidecar recording which raw files (and which window) the saved
#: raw_file_configs.yaml was scanned from.
_RAW_SCAN_FINGERPRINT_NAME = "raw_file_configs.fingerprint.json"


def _raw_scan_fingerprint(
    raw_input_folder, storage_options, file_time_start, file_time_end,
):
    """Identity of a raw scan's inputs: folder contents plus the time window.

    Folder contents are listed, never read, so this is one directory listing
    locally and one ``ls`` on a bucket. Any file added to or removed from the
    folder changes the result, including files outside the window: the listing
    is deliberately taken before the window is applied, which keeps this cheap
    at the cost of an occasional unnecessary re-scan.
    """
    return {
        "version": _RAW_SCAN_FINGERPRINT_VERSION,
        "raw_files": _storage.folder_fingerprint(
            raw_input_folder, "*.raw", storage_options,
        ),
        "file_time_start": None if file_time_start is None else str(file_time_start),
        "file_time_end": None if file_time_end is None else str(file_time_end),
    }


#: Bumped when the fingerprint's shape or the standardized format changes.
_STANDARDIZATION_FINGERPRINT_VERSION = 1

#: Sidecar recording which manufacturer files the single-channel files were
#: parsed from. Kept beside the single-channel folder rather than inside it, so
#: the ``*.yaml`` globs that read that folder do not have to skip it.
_STANDARDIZATION_FINGERPRINT_NAME = "standardization.fingerprint.json"


def _override_digest(override_channels):
    """Content hash of caller-supplied channels, for the fingerprint."""
    canonical = json.dumps(
        override_channels, sort_keys=True, separators=(",", ":"), default=str
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _standardization_fingerprint(
    cal_input_folder, storage_options, short_filenames, override_channels=None
):
    """Identity of a standardization's inputs.

    One directory listing locally, one ``ls`` on a bucket; the files are never
    read. ``short_filenames`` participates because it sets the names the
    single-channel files are written under, which are the mapping's keys.

    The override digest is present only when overrides are supplied, so a
    sidecar written without them stays byte-identical to one written before
    overrides existed and no re-parse is forced on upgrade.
    """
    fingerprint = {
        "version": _STANDARDIZATION_FINGERPRINT_VERSION,
        "cal_files": sorted(
            _storage.folder_fingerprint(cal_input_folder, "*.cal", storage_options)
            + _storage.folder_fingerprint(cal_input_folder, "*.xml", storage_options)
        ),
        "short_filenames": bool(short_filenames),
    }
    if override_channels is not None:
        fingerprint["override_digest"] = _override_digest(override_channels)
    return fingerprint


def _read_fingerprint_sidecar(path):
    """Return the fingerprint recorded at *path*, or None if unreadable.

    An unreadable sidecar means the work is redone rather than trusting
    outputs of unknown provenance.
    """
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _write_fingerprint_sidecar(path, fingerprint):
    """Record *fingerprint* at *path*.

    Called after the outputs it describes are on disk, so an interrupted run
    leaves no sidecar claiming incomplete outputs are current.
    """
    with open(path, "w", encoding="utf-8") as f:
        json.dump(fingerprint, f, indent=2)


def _calibration_dirs(output_base, *, keep_unused=False):
    """Create and return the calibration output subdirectories.

    ``unused_calibration_files`` is created only when *keep_unused*; the rest
    always are. Idempotent, so every step may call it.
    """
    output_base = Path(output_base)
    dirs = {
        "raw_configs": output_base / "raw_file_configs",
        "single_cal": output_base / "single_channel_calibration_files",
        "mapping": output_base / "mapping_files",
        "unused_cal": output_base / "unused_calibration_files",
        "logs": output_base / "logs",
    }
    for key in ("raw_configs", "single_cal", "mapping", "logs"):
        dirs[key].mkdir(parents=True, exist_ok=True)
    if keep_unused:
        dirs["unused_cal"].mkdir(parents=True, exist_ok=True)
    return dirs


def _resolve_global_params(cruise_id, record_author, global_params, caller):
    """Reconcile the explicit metadata arguments with the legacy dict form.

    Returns:
        dict with ``cruise_id`` and ``record_author``.

    Raises:
        ValueError: If the two forms disagree, or either value is missing.
        TypeError: If *global_params* is not a dict.
    """
    if global_params is not None and not isinstance(global_params, dict):
        raise TypeError("global_params must be a dict when provided")

    legacy_params = dict(global_params or {})
    resolved_cruise_id = cruise_id if cruise_id is not None else legacy_params.get("cruise_id")
    resolved_record_author = (
        record_author if record_author is not None else legacy_params.get("record_author")
    )

    if cruise_id is not None and "cruise_id" in legacy_params and legacy_params["cruise_id"] != cruise_id:
        raise ValueError(
            "cruise_id does not match global_params['cruise_id']: "
            f"{cruise_id!r} != {legacy_params['cruise_id']!r}"
        )

    if (
        record_author is not None
        and "record_author" in legacy_params
        and legacy_params["record_author"] != record_author
    ):
        raise ValueError(
            "record_author does not match global_params['record_author']: "
            f"{record_author!r} != {legacy_params['record_author']!r}"
        )

    missing_global_keys = [
        key
        for key, value in {
            "cruise_id": resolved_cruise_id,
            "record_author": resolved_record_author,
        }.items()
        if value is None
    ]
    if missing_global_keys:
        missing_keys_str = ", ".join(missing_global_keys)
        raise ValueError(
            f"{caller} requires values for "
            f"{missing_keys_str}. Provide them explicitly or via global_params."
        )

    return {
        "cruise_id": resolved_cruise_id,
        "record_author": resolved_record_author,
    }


def _frequencies_from_configs(file_configs):
    """Unique channel frequencies (Hz) across saved raw file configurations.

    Recovers the second half of :func:`process_raw_folder`'s return value from
    the configs on disk, so Step 2 can run against a reused Step 1.
    """
    return {
        channel["frequency"]
        for config in file_configs
        for channel in config.get("channels", [])
        if "frequency" in channel
    }


def _process_raw_folder_remote(
    raw_url,
    storage_options=None,
    verbose=True,
    verify_start_time=False,
    file_time_start=None,
    file_time_end=None,
):
    """Scan a remote (``gs://``) folder of .raw files one file at a time.

    Mirrors :func:`process_raw_folder`'s contract, but downloads each file to a
    private local scratch dir, scans it, and deletes the local copy before the
    next file is fetched, so local disk only ever holds one raw file. The
    filename-time filter is applied to the listing, so excluded files are never
    downloaded (the one file straddling the window's start has its trailing
    headers range-read to place it). Bucket objects are never modified or
    removed.

    Returns:
        tuple: ``(file_configs, frequencies_set)``, sorted identically to
        :func:`process_raw_folder`.
    """
    from .raw_reader_api import _config_sort_key, process_raw_file

    raw_urls = _storage.glob_url(raw_url, "*.raw", storage_options)
    if not raw_urls:
        raise FileNotFoundError(f"No .raw files found in: {raw_url}")

    if file_time_start is not None or file_time_end is not None:
        before = len(raw_urls)
        raw_urls = _storage.filter_paths_by_file_time(
            raw_urls,
            file_time_start,
            file_time_end,
            storage_options=storage_options,
            verbose=verbose,
        )
        if verbose:
            print(
                f"  Filename-time filter: {before} -> {len(raw_urls)} raw file(s) "
                f"({file_time_start} to {file_time_end})"
            )
        if not raw_urls:
            raise FileNotFoundError(
                f"No .raw files in {raw_url} within the filename-time window "
                f"({file_time_start} to {file_time_end})"
            )

    if verbose:
        print(f"Found {len(raw_urls)} raw files in {raw_url}")
        for url in raw_urls:
            print(f"  - {_storage.basename(url)}")

    file_configs = []
    frequencies_set = set()

    for url in raw_urls:
        with _storage.localized_file(url, storage_options=storage_options) as local_raw:
            file_config = process_raw_file(
                local_raw, verbose=verbose, verify_start_time=verify_start_time
            )
        # The local copy is gone by here, before the next file downloads.
        if file_config is None:
            continue

        file_configs.append(file_config)
        for ch in file_config.get("channels", []):
            if "frequency" in ch:
                frequencies_set.add(ch["frequency"])

    file_configs.sort(key=_config_sort_key)

    if verbose:
        print("\n" + "=" * 80)
        print(f"SUMMARY: Processed {len(file_configs)} files (sorted by metadata_start_time)")
        print(f"Unique frequencies found: {sorted(frequencies_set)} Hz")
        print("=" * 80)

    return file_configs, frequencies_set


#: Fields :func:`_read_config_from_prefix` cannot measure from a prefix, because
#: each is accumulated over every datagram in the file. Only the ones a given
#: instrument actually reports are cleared, so an EK80 config does not grow an
#: EK60 field, or the reverse.
_WHOLE_FILE_FIELDS = ("raw3_count", "raw0_count", "gps_data")


def _channels_are_complete(config, instrument="EK80"):
    """True when every channel's values come from the data, not just the header.

    A prefix that stops before a channel's first per-ping datagram still yields
    that channel, built from the Configuration datagram alone. On EK80 that
    shows up as missing values: no pulse length, no transmit power, and a
    pulse_form defaulted to CW that would misreport an FM channel.

    EK60 is more dangerous, because the missing values are not missing. CON0
    carries a *configured* transmit power for every channel, so a short prefix
    yields a complete-looking channel whose power is the header default rather
    than what the transceiver actually transmitted. Measured on
    HB1603_L1-D20160707-T192446, a 64 KiB prefix reports 2000 W for all five
    channels while the file's real values are 2000, 2000, 500, 300 and 750 W:
    three channels silently wrong, in a parameter that feeds straight into Sv.

    So EK60 completeness is a different question: has every channel been seen
    transmitting? RAW0 datagrams are written one per channel per ping in
    transceiver order, so a count reaching the channel count means the first
    ping cycle is complete and every channel's power has been read from a ping
    rather than from CON0. That happens at 256 KiB on the file above.

    Args:
        config (dict): Candidate configuration parsed from a prefix.
        instrument (str): "EK60" or "EK80", from
            :func:`detect_instrument_type`.

    Returns:
        bool: True when the configuration can be trusted without reading the
        rest of the file.
    """
    channels = config.get("channels")
    if not channels:
        return False
    if not all(
        channel.get("transmit_duration_nominal") is not None
        and channel.get("transmit_power") is not None
        for channel in channels
    ):
        return False
    if instrument == "EK60":
        return (config.get("raw0_count") or 0) >= len(channels)
    return True


#: First prefix tried. A CW file settles well inside this; an FM file's
#: Parameter datagrams sit behind much larger RAW3 payloads and generally do
#: not, which is what the ladder above it is for.
_PREFIX_LADDER_START = 8 * 2**20


def _prefix_ladder(max_bytes, start=None):
    """Yield doubling prefix sizes from *start* up to *max_bytes*, inclusive.

    Doubling rather than jumping straight to *max_bytes* keeps the common case
    cheap: a file whose configuration settles early pays one small read, and
    only the files that need more climb. Because the local prefix grows in
    place, climbing transfers each byte once.
    """
    n_bytes = min(start or _PREFIX_LADDER_START, max_bytes)
    while True:
        yield n_bytes
        if n_bytes >= max_bytes:
            return
        n_bytes = min(n_bytes * 2, max_bytes)


def _read_config_from_prefix(url, max_scan_bytes, storage_options, verbose=True):
    """Read a file's channel configuration from its leading bytes.

    Climbs :func:`_prefix_ladder`, extending the local prefix until the channel
    configuration is complete. Returns None when it never is, which sends the
    caller back to the whole-file read: a file that is neither EK60 nor EK80,
    one whose configuration is not settled within *max_scan_bytes*, or one that
    does not scan at all.

    What "complete" means differs by instrument, and for EK60 it is not the
    obvious test. See :func:`_channels_are_complete`.

    ``last_ping_time`` is recovered from the file's tail, which costs a few
    hundred bytes. The fields in :data:`_WHOLE_FILE_FIELDS` are cleared rather
    than reported from the prefix, where they would count only the datagrams
    that happened to fit.
    """
    from datetime import timezone

    from .raw_file_times import last_ping_time
    from .raw_reader_api import detect_instrument_type, process_raw_file

    config = None
    with _storage.localized_file_head(url, storage_options=storage_options) as fetch:
        for n_bytes in _prefix_ladder(max_scan_bytes):
            prefix = fetch(n_bytes)
            instrument = detect_instrument_type(prefix)
            if instrument not in ("EK60", "EK80"):
                return None
            candidate = process_raw_file(
                prefix, verbose=verbose, verify_start_time=False
            )
            if candidate is not None and _channels_are_complete(
                candidate, instrument
            ):
                config = candidate
                break
            # A short read means the object is exhausted, so no larger prefix
            # exists and the whole-file path is the only thing left to try.
            if prefix.stat().st_size < n_bytes:
                break

    if config is None:
        return None

    # Only clear what this instrument actually reported: assigning a field the
    # config never had would invent a key and change its shape.
    for field in _WHOLE_FILE_FIELDS:
        if field in config:
            config[field] = None
    end = last_ping_time(url, storage_options=storage_options)
    config["last_ping_time"] = (
        end.replace(tzinfo=timezone.utc).isoformat(timespec="milliseconds")
        if end is not None
        else None
    )
    return config


def read_raw_file_config(
    raw_file_path, verify_start_time=False, verbose=True, max_scan_bytes=None
):
    """Read one raw file's channel configuration.

    The single-file half of :func:`process_raw_folder`. A remote file is
    downloaded to local scratch, scanned, and the local copy deleted before
    this returns. Bucket objects are never modified.

    Args:
        raw_file_path: Path to a .raw file. May be a remote fsspec URL, which
            requires ``pip install aa-si-calibration[gcs]``.
        verify_start_time: If True, EK80 files are additionally read with the
            full SimradFileReader to verify metadata_start_time (slower).
        verbose: If True, print progress information.
        max_scan_bytes: When set, read only this many leading bytes of a remote
            EK60 or EK80 file instead of transferring it whole. This is the
            setting for scanning a survey whose raw files are large or far
            away. Falls back to the whole file whenever the prefix does not
            settle the configuration, and reports the per-file counts and
            ``gps_data`` as None because a prefix cannot measure them. Ignored
            for local files and when verify_start_time is set.

            It also bounds where the prefix ladder starts, since that begins at
            ``min(8 MiB, max_scan_bytes)``. An EK60 survey settles far inside
            8 MiB, so setting this to 1 MiB turns a cruise-wide scan into one
            small read per file rather than an 8 MiB one, and still falls back
            safely on any file the smaller prefix does not settle.

    Returns:
        dict: The file's configuration, or None when it could not be read.
        Callers accumulating these should drop the None entries.
    """
    from .raw_reader_api import _clean_value, _ensure_string_identifiers, process_raw_file

    if not _storage.is_remote(raw_file_path):
        config = process_raw_file(
            Path(raw_file_path), verbose=verbose, verify_start_time=verify_start_time
        )
    else:
        storage_options = _storage.execution_storage_options()
        config = None
        if max_scan_bytes and not verify_start_time:
            config = _read_config_from_prefix(
                str(raw_file_path), max_scan_bytes, storage_options, verbose=verbose
            )
        if config is None:
            with _storage.localized_file(
                str(raw_file_path), storage_options=storage_options
            ) as local_raw:
                config = process_raw_file(
                    local_raw, verbose=verbose, verify_start_time=verify_start_time
                )

    if config is None:
        return None
    # The normalization save_yaml applies before writing, done here so the
    # returned config is JSON-safe: a recipe checkpoints it per file, and a
    # value that is not JSON-safe falls back to pickle.
    return _ensure_string_identifiers(_clean_value(config))


def record_raw_file_configs(file_configs, output_base, verbose=True):
    """Save a set of raw file configurations as the survey's raw config file.

    The fan-in half of the raw scan. Drops the files that could not be read,
    sorts the rest into the order :func:`process_raw_folder` returns, and
    writes ``raw_file_configs/raw_file_configs.yaml`` under *output_base*.

    Args:
        file_configs: Per-file configuration dicts. None entries are dropped.
        output_base: Root directory the calibration artifacts are written under.
        verbose: If True, print progress information.

    Returns:
        dict with keys:
            - raw_file_configs: The sorted configurations that were saved.
            - frequencies: Sorted unique channel frequencies (Hz), which
              standardize_calibration_files uses to order EK60 data.
            - raw_configs_path: Full path of the file that was written.

    Raises:
        ValueError: If no readable configurations were supplied.
    """
    from .raw_reader_api import _config_sort_key

    dirs = _calibration_dirs(output_base)
    raw_configs_path = dirs["raw_configs"] / "raw_file_configs.yaml"

    configs = [config for config in file_configs if config is not None]
    if not configs:
        raise ValueError(
            "No raw file configurations to record: every scanned file was "
            "unreadable, or none were supplied."
        )
    configs.sort(key=_config_sort_key)

    frequencies = sorted(_frequencies_from_configs(configs))

    save_yaml(configs, raw_configs_path)
    _artifacts.record_artifact(raw_configs_path)

    if verbose:
        print("\n" + "=" * 80)
        print(f"SUMMARY: Recorded {len(configs)} raw file configuration(s)")
        print(f"Unique frequencies found: {frequencies} Hz")
        print("=" * 80)
        print(f"Saved raw file configurations to: {raw_configs_path}")

    return {
        "raw_file_configs": configs,
        "frequencies": frequencies,
        "raw_configs_path": str(raw_configs_path),
    }


def _payload_from_dir(single_cal_output):
    """Read a single-channel folder back as the JSON-safe channel payload.

    Used where the channels were not built in this call, so the folder is the
    only place they exist. Coercion is required, not defensive: these files
    may have been hand-edited, and an unquoted date reloads as a
    ``datetime.date`` that the checkpoint layer cannot store as JSON.
    """
    return standardized_file_lib.json_safe(
        load_calibration_data_from_single_files(single_cal_output)
    )


def _standardize_result(single_cal_output, channel_count, skipped, payload):
    """The dict :func:`standardize_calibration_files` returns.

    Args:
        single_cal_output: Folder the single-channel files are in.
        channel_count: Number of single-channel files in that folder.
        skipped: True when the existing files were reused.
        payload: ``{"channels": [...]}``, each channel carrying its
            ``_calibration_file_key``.
    """
    warnings = [
        warning
        for channel in payload["channels"]
        for warning in sphere_warnings(channel.get("_calibration_file_key"), channel)
    ]
    print_warnings(warnings)
    return {
        "single_channel_dir": str(single_cal_output),
        "channel_count": channel_count,
        "skipped": skipped,
        "single_channel_data": payload,
        "warnings": warnings,
    }


def _clear_single_channel_files(single_cal_output):
    """Delete the single-channel files so a rewrite cannot leave orphans behind.

    Returns:
        int: How many files were removed.
    """
    stale = list(single_cal_output.glob("*.yaml")) + list(
        single_cal_output.glob("*.yml")
    )
    for path in stale:
        path.unlink()
    return len(stale)


def _write_override_channels(
    override_channels,
    single_cal_output,
    fingerprint_path,
    fingerprint,
    short_filenames=True,
    verbose=True,
):
    """Write caller-supplied channels as the single-channel files.

    Replaces the parse when a caller has already reviewed and edited the
    standardized channels. The folder is cleared first because an override is
    a complete statement of the channel set: without the clear, a channel the
    caller discarded would survive as an orphan and still be matched.

    Args:
        override_channels: ``{"channels": [...]}``, or the bare channel list.
        single_cal_output: Folder the single-channel files are written to.
        fingerprint_path: Path of the standardization fingerprint sidecar.
        fingerprint: The fingerprint to record once the files are written.
        short_filenames: If True, use the compact naming scheme.
        verbose: If True, print progress information.

    Returns:
        dict: The same shape :func:`standardize_calibration_files` returns.
    """
    channels = override_channels
    if isinstance(channels, dict):
        channels = channels.get("channels", [])

    prepared = standardized_file_lib.prepare_override_channels(channels)

    _clear_single_channel_files(single_cal_output)

    saved_count, _ = standardized_file_lib.save_single_channel_files(
        prepared, single_cal_output, short_filenames=short_filenames
    )
    channels_by_stem = standardized_file_lib.assign_calibration_file_stems(
        prepared, short_filenames=short_filenames
    )

    _write_fingerprint_sidecar(fingerprint_path, fingerprint)
    _artifacts.record_artifact(single_cal_output)

    if verbose:
        print(
            f"Wrote {saved_count} supplied single-channel calibration file(s) "
            f"to: {single_cal_output}"
        )

    return _standardize_result(
        single_cal_output, saved_count, False,
        standardized_file_lib.single_channel_payload(channels_by_stem),
    )


def standardize_calibration_files(
    cal_input_folder,
    output_base,
    frequencies=None,
    cruise_id=None,
    record_author=None,
    global_params=None,
    short_filenames=True,
    overwrite=False,
    verbose=True,
    override_channels=None,
):
    """Convert manufacturer calibration files to standardized single-channel files.

    Parses the EK60 ``.cal`` or EK80 ``.xml`` files in *cal_input_folder*,
    validates them against the standardized schema, and writes one
    ``.yaml`` per channel into ``single_channel_calibration_files/`` under
    *output_base*.

    The parse is skipped when ``standardization.fingerprint.json`` shows the
    same manufacturer files already produced the files that are there. That
    sidecar answers to the manufacturer folder, so deleting a single-channel
    file does not bring it back, which is what the
    ``conflict_resolution="error"`` workflow relies on. It is written only
    after every channel file lands, so an interrupted parse redoes itself.
    Emptying the folder re-parses, as does *overwrite*.

    Args:
        cal_input_folder: Folder of manufacturer calibration files (.cal for
            EK60, .xml for EK80). May be a remote fsspec URL, which is
            downloaded to local scratch for the duration of the parse.
        output_base: Root directory the calibration artifacts are written under.
        frequencies: Channel frequencies (Hz) ordering EK60 calibration data,
            normally from :func:`record_raw_file_configs`. Recovered from the
            saved raw_file_configs.yaml when omitted; optional for EK80.
        cruise_id: Cruise identifier recorded in every generated file.
        record_author: Name recorded as the author of every generated file.
        global_params: Legacy dict form of *cruise_id* and *record_author*.
        short_filenames: If True, use compact single-channel filenames.
        overwrite: If True, re-parse even when the sidecar says the existing
            files are current.
        verbose: If True, print progress information.

    Returns:
        dict with keys:
            - single_channel_dir: Path to the single-channel output folder.
            - channel_count: Number of single-channel files now in that folder.
            - skipped: True when the existing files were reused.
            - single_channel_data: ``{"channels": [...]}``, the standardized
              channels, each carrying its ``_calibration_file_key``.
            - warnings: Warnings about those channels, as
              :func:`calibration_checks.sphere_warnings` builds them.
    """
    cal_input_remote = _storage.is_remote(cal_input_folder)
    if not cal_input_remote:
        cal_input_folder = Path(cal_input_folder)

    resolved_global_params = _resolve_global_params(
        cruise_id, record_author, global_params, "standardize_calibration_files"
    )

    dirs = _calibration_dirs(output_base)
    single_cal_output = dirs["single_cal"]
    logs_output = dirs["logs"]
    fingerprint_path = Path(output_base) / _STANDARDIZATION_FINGERPRINT_NAME

    input_options = _storage.execution_storage_options() if cal_input_remote else None
    fingerprint = _standardization_fingerprint(
        cal_input_folder, input_options, short_filenames, override_channels
    )

    previous_fingerprint = _read_fingerprint_sidecar(fingerprint_path)
    existing_cal_files = (
        list(single_cal_output.glob("*.yaml")) + list(single_cal_output.glob("*.yml"))
    )
    if (
        not overwrite
        and existing_cal_files
        and previous_fingerprint == fingerprint
    ):
        if verbose:
            print(
                f"Found {len(existing_cal_files)} single-channel calibration file(s) "
                f"already standardized from these manufacturer files in "
                f"{single_cal_output}, skipping the parse."
            )
        _artifacts.record_artifact(single_cal_output)
        return _standardize_result(
            single_cal_output, len(existing_cal_files), True,
            _payload_from_dir(single_cal_output),
        )

    if override_channels is not None:
        return _write_override_channels(
            override_channels,
            single_cal_output,
            fingerprint_path,
            fingerprint,
            short_filenames=short_filenames,
            verbose=verbose,
        )

    # An override run names its files from the caller's edited values, so the
    # names a later parse produces need not be the same set and the override's
    # files would otherwise stay behind for the mapping to glob. Clearing only
    # on that one transition leaves an ordinary local re-parse alone, which may
    # legitimately be sharing the folder with files placed there by hand.
    if previous_fingerprint and "override_digest" in previous_fingerprint:
        removed = _clear_single_channel_files(single_cal_output)
        if removed and verbose:
            print(
                f"Cleared {removed} single-channel file(s) written from supplied "
                f"channels, before re-parsing the manufacturer files."
            )

    if frequencies is None:
        frequencies = _frequencies_from_configs(
            load_raw_configs(dirs["raw_configs"] / "raw_file_configs.yaml")
        )

    # The parsers are strictly local-filesystem code, so a remote cal folder is
    # materialized locally for the duration of the parse (these files are small).
    if cal_input_remote:
        with _storage.localized_folder(
            str(cal_input_folder),
            ("*.cal", "*.xml"),
            input_options,
        ) as local_cal_folder:
            cal_params, env_params, other_params, cal_file_type = \
                manufacturer_file_parsers.extract_and_convert_calibration_params(
                    local_cal_folder,
                    nc_frequencies=frequencies,
                    output_logs_folder=logs_output,
                )
    else:
        cal_params, env_params, other_params, cal_file_type = \
            manufacturer_file_parsers.extract_and_convert_calibration_params(
                cal_input_folder,
                nc_frequencies=frequencies,
                output_logs_folder=logs_output,
            )

    if verbose:
        print(f"\nParsed {cal_file_type} calibration parameters:")
        print(f"Channels: {other_params.get('channel')}")
        print(f"Frequencies: {other_params.get('frequency_nominal')}")
        print(f"Gain corrections: {cal_params.get('gain_correction')}")
        print(f"Sa corrections: {cal_params.get('sa_correction')}")
        print(f"Equivalent beam angles: {cal_params.get('equivalent_beam_angle')}")

    saved_count, _, channel_dicts = standardized_file_lib.save_single_channel_files_from_params(
        cal_params,
        env_params,
        other_params,
        resolved_global_params,
        output_dir=single_cal_output,
        short_filenames=short_filenames,
    )

    # Written after the channel files, so an interrupted parse leaves no
    # sidecar claiming the partial set is current.
    _write_fingerprint_sidecar(fingerprint_path, fingerprint)
    _artifacts.record_artifact(single_cal_output)

    if verbose:
        print(f"\nSaved {saved_count} single-channel calibration file(s) to: {single_cal_output}")
        print("\nSingle-channel calibration files:")
        for f in sorted(single_cal_output.glob("*.yaml")):
            size_kb = f.stat().st_size / 1024
            print(f"  {f.name} ({size_kb:.1f} KB)")

    channels_by_stem = standardized_file_lib.assign_calibration_file_stems(
        channel_dicts, short_filenames=short_filenames
    )
    return _standardize_result(
        single_cal_output, saved_count, False,
        standardized_file_lib.single_channel_payload(channels_by_stem),
    )


#: What build_calibration_mapping does when a raw channel matches several
#: calibration files. "report" neither raises nor prompts, so a caller with no
#: terminal can present the choices and re-run with calibration_choices.
_CONFLICT_MODES = ("error", "interactive", "report")


def _merged_tolerances(tolerances):
    """Merge caller tolerances over the defaults, reporting what was widened.

    Merging rather than replacing means a dict naming only transmit_power keeps
    exact matching everywhere else. Replacing would silently drop the small
    float tolerance transmit_duration_nominal needs, and every channel would
    stop matching.
    """
    merged = dict(DEFAULT_TOLERANCES)
    if not tolerances:
        return merged
    merged.update(tolerances)
    widened = {
        field: (DEFAULT_TOLERANCES.get(field), value)
        for field, value in tolerances.items()
        if value != DEFAULT_TOLERANCES.get(field)
    }
    if widened:
        _console.console_print(
            "\nWARNING: calibration matching tolerance overridden. A channel "
            "that matches only under a widened tolerance was calibrated at a "
            "different setting than it is being applied to:"
        )
        for field, (default, value) in sorted(widened.items()):
            was = "no default" if default is None else f"{default:g}"
            _console.console_print(f"  - {field}: {was} -> {value:g}")
    return merged


def _warn_unmatched_channels(result):
    """Report channels no calibration file matched, on the terminal.

    An unmatched channel is not an error here: the mapping is still written for
    the channels that did match, and the step that consumes it decides whether
    to fall back or stop. It does need saying out loud, because the run
    otherwise reports success while some channels have no calibration.
    """
    if not result.unmatched_channels:
        return
    files_by_channel = {}
    for unmatched in result.unmatched_channels:
        files_by_channel.setdefault(unmatched.channel_id, []).append(
            unmatched.filename
        )
    _console.console_print(
        f"\nWARNING: {len(files_by_channel)} channel(s) matched no calibration "
        f"file. The mapping was written without them; see the step log for the "
        f"field each candidate failed on."
    )
    for channel_id, filenames in sorted(files_by_channel.items()):
        _console.console_print(
            f"  - {channel_id}: {len(filenames)} raw file(s), "
            f"e.g. {sorted(filenames)[0]}"
        )


def build_calibration_mapping(
    output_base,
    single_channel_dir=None,
    raw_configs_path=None,
    raw_file_configs=None,
    conflict_resolution="error",
    keep_unused=True,
    short_filenames=True,
    verbose=True,
    calibration_choices=None,
    tolerances=None,
    unmapped_channels=None,
    cruise_id=None,
    record_author=None,
):
    """Match each raw channel to its calibration data and save the mapping.

    Loads the raw file configurations and the standardized single-channel
    files, runs the matching algorithm, moves aside any calibration file no raw
    channel matched, resolves conflicts, writes the mapping files, and verifies
    the result.

    Reads the single-channel files from disk rather than taking them as data,
    because the mapping keys are those files' names and because this step
    rewrites that folder.

    Args:
        output_base: Root directory the calibration artifacts are written under.
        single_channel_dir: Folder of standardized single-channel files.
            Defaults to ``single_channel_calibration_files/`` under
            *output_base*.
        raw_configs_path: Path of the saved raw_file_configs.yaml. Defaults to
            ``raw_file_configs/raw_file_configs.yaml`` under *output_base*.
            Only consulted when *raw_file_configs* is not supplied.
        raw_file_configs: The raw file configurations to map. When omitted they
            are read from the saved raw_file_configs.yaml.
        conflict_resolution: ``"error"`` raises a ValueError listing the
            conflicts (default); ``"interactive"`` prompts for a choice, which
            needs a terminal; ``"report"`` neither raises nor prompts, and
            instead returns the conflicts on the ``conflicts`` key without
            writing any mapping file.
        calibration_choices: Optional ``{conflict_id: choice}`` for conflicts
            from a previous run's ``conflicts``. A choice is the calibration
            key to keep; a list of keys, or ``{"average": [keys]}``, to average
            those candidates; or ``{"merge": [items]}`` to merge them EK80
            style in priority order, where an item is a key or an
            ``{"average": [keys]}``. The sphere may differ between combined
            candidates. An average or merge is written as a new
            single-channel file. Applied in every mode before that mode's
            handler runs.
        keep_unused: If True, unused/rejected calibration files are moved to an
            ``unused_calibration_files`` subfolder instead of being deleted.
        tolerances: Per-field match tolerances, merged over
            :data:`mapping_algorithm.DEFAULT_TOLERANCES` so a partial dict
            widens only the fields it names. Widening one is a scientific
            decision, not a convenience: a calibration that matches only under
            a widened tolerance was not measured at the setting it is being
            applied to. Every override is reported on the terminal.
        unmapped_channels: The policy the step that consumes this mapping runs
            with, ``"warn"`` or ``"error"``. Informational only: it changes
            nothing about the matching, and only lets the provenance report
            state what happened to an unmatched channel rather than listing
            both possibilities. Wire it to the same value the consuming
            extract_standardized_cal_params step uses.
        cruise_id: Recorded in the provenance report when known.
        record_author: Recorded as the author of any averaged or merged record.
        short_filenames: If True, remap the returned dictionaries to compact
            keys when they are not already the single-channel file names, and
            give averaged and merged records compact keys.
        verbose: If True, print progress information.

    Returns:
        dict with keys:
            - mapping_dict: {filename: {channel_id: cal_key, ...}, ...}
            - calibration_dict: {cal_key: {param: value, ...}, ...}
            - result: The MappingResult object from build_mapping.
            - missing_params: Dict of calibration keys with missing required
              parameters (empty dict means all present).
            - unused_files: List of Path objects for calibration files not
              referenced by the mapping, including the ones this run moved
              aside (empty list means every calibration file matched a raw
              channel).
            - provenance: Per-channel account of what calibration was applied
              over which stretch of the cruise, and why. JSON-safe, so a server
              can hand it straight to a client.
            - provenance_path: Where that report was written as YAML.
            - single_channel_data: ``{"channels": [...]}``, the channels the
              mapping was built from plus any averaged records, each carrying
              its ``_calibration_file_key``. Every key in mapping_dict names
              one of them.
            - warnings: Warnings about the records averaged or merged, as
              :func:`calibration_checks.combination_warnings` builds them.
    """
    if conflict_resolution not in _CONFLICT_MODES:
        raise ValueError(
            f"Unknown conflict_resolution mode: {conflict_resolution!r}. "
            f"Use {', '.join(repr(m) for m in _CONFLICT_MODES)}."
        )
    if conflict_resolution == "interactive":
        # Checked before anything is moved, so a run that could not answer the
        # prompt fails before relocating any file.
        _console.require_console()

    dirs = _calibration_dirs(output_base, keep_unused=keep_unused)
    single_cal_output = (
        dirs["single_cal"] if single_channel_dir is None else Path(single_channel_dir)
    )
    mapping_output = dirs["mapping"]
    unused_cal_output = dirs["unused_cal"]

    if raw_file_configs is None:
        raw_file_configs = load_raw_configs(
            dirs["raw_configs"] / "raw_file_configs.yaml"
            if raw_configs_path is None
            else Path(raw_configs_path)
        )

    if verbose:
        print(f"\nLoaded {len(raw_file_configs)} raw file configurations")
        print(f"Raw files: {[f['filename'] for f in raw_file_configs]}")

    calibration_data = load_calibration_data_from_single_files(single_cal_output)

    if verbose:
        print(f"Loaded {len(calibration_data['channels'])} calibration channel(s) "
              f"from {single_cal_output}")

    requested_tolerances = dict(tolerances) if tolerances else {}
    tolerances = _merged_tolerances(tolerances)
    result = build_mapping(
        raw_file_configs, calibration_data, tolerances=tolerances, verbose=verbose
    )
    result.print_summary()
    # The per-channel NO MATCH blocks above go to the step log, where an
    # unattended run never sees them. This one line reaches the terminal.
    _warn_unmatched_channels(result)

    def _write_provenance():
        """Build, save and announce the provenance report for this mapping."""
        report = build_calibration_provenance(
            raw_file_configs, calibration_data, result, tolerances,
            requested_tolerances=requested_tolerances,
            unmapped_channels=unmapped_channels,
            cruise_id=cruise_id,
        )
        path = save_calibration_provenance(report, mapping_output)
        _artifacts.record_artifact(path)
        print_provenance_summary(report, path)
        return report, str(path)

    def _single_channel_data():
        """The channels the mapping was built from, plus the records it made.

        The standardization step's payload has never seen an average or a
        merge, so a mapping that names one has to return the record alongside
        it.
        """
        channels = {
            ch["_calibration_file_key"]: ch for ch in calibration_data["channels"]
        }
        channels.update({
            key: result.calibration_dict[key]
            for key in [*result.averaged, *result.merged]
            if key in result.calibration_dict
        })
        return standardized_file_lib.single_channel_payload(channels)

    # Runs before conflict resolution, so an "error" run has tidied the folder
    # by the time it raises.
    moved_aside = handle_unused_calibration_files(
        result, calibration_data, single_cal_output,
        keep_unused=keep_unused,
        unused_dir=unused_cal_output,
    )

    # Supplied decisions are applied in every mode, so a partial set resolves
    # what it covers and leaves the rest to be prompted, reported or raised.
    if calibration_choices:
        rejected = apply_conflict_choices(
            result, calibration_choices,
            cal_files_dir=single_cal_output,
            keep_unused=keep_unused,
            unused_dir=unused_cal_output,
            record_author=record_author,
            short_filenames=short_filenames,
        )
        moved_aside = list(moved_aside) + [
            single_cal_output / f"{calibration_key_to_filename(k)}.yaml"
            for k in sorted(rejected)
        ]

    if conflict_resolution == "interactive":
        resolve_conflicts_interactive(
            result, single_cal_output,
            keep_unused=keep_unused,
            unused_dir=unused_cal_output,
            record_author=record_author,
            short_filenames=short_filenames,
        )
    elif conflict_resolution == "report":
        if result.multiple_matches:
            # No mapping file is written while a conflict stands, so a caller
            # cannot mistake a provisional first match for a decision.
            print_conflict_report(result, cal_files_dir=single_cal_output)
            provenance, provenance_path = _write_provenance()
            return {
                "mapping_dict": {},
                "calibration_dict": {},
                "result": result,
                "missing_params": {},
                # Written even though no mapping was: the conflicting channels
                # and the stretch of cruise they cover are what a caller has to
                # weigh before answering with calibration_choices.
                "provenance": provenance,
                "provenance_path": provenance_path,
                # What this run actually moved aside. There is no mapping to
                # check against yet, so reporting an empty list here would be
                # an all-clear the run has not earned.
                "unused_files": moved_aside,
                "unused_file_names": [Path(f).name for f in moved_aside],
                "conflicts": describe_conflicts(result),
                "single_channel_data": _single_channel_data(),
                "warnings": list(result.warnings),
            }
    else:
        check_for_conflicts(result, cal_files_dir=single_cal_output)

    mapping_dict = result.mapping_dict
    calibration_dict = result.calibration_dict

    # Built from the pre-remap keys, which are the ones written into
    # channel_mapping.yaml, so a key in the report resolves there.
    provenance, provenance_path = _write_provenance()

    # Preview and save mapping files
    print_mapping_preview(result)

    mapping_path, calibration_path = save_mapping_files(
        result, mapping_output, short_filenames=short_filenames,
    )
    _artifacts.record_artifact(mapping_path)
    _artifacts.record_artifact(calibration_path)

    if verbose:
        print(f"\nSaved mapping dictionary to: {mapping_path}")
        print(f"Saved calibration dictionary to: {calibration_path}")
        print(f"\nNote: Single-channel calibration files already exist in: {single_cal_output}")

    # Keys read from the folder are already file stems. Remapping them would
    # renumber config-N over the survivors, so a returned key would name the
    # file a conflict rejected. save_mapping_files applies the same check.
    if short_filenames and not keys_are_file_stems(calibration_dict):
        mapping_dict, calibration_dict, short_map = remap_to_short_keys(
            mapping_dict, calibration_dict,
        )
        print_short_key_summary(short_map, result.calibration_dict)

    # Verification. verify_calibration_file_usage only sees what is still in
    # the folder, and handle_unused_calibration_files has already emptied it of
    # everything the mapping does not reference, so on its own it reports an
    # all-clear for exactly the channels that failed to match.
    missing_params = check_required_calibration_params(calibration_dict)
    remaining = verify_calibration_file_usage(calibration_dict, single_cal_output)
    unused_files = list(moved_aside) + [f for f in remaining if f not in moved_aside]

    return {
        "mapping_dict": mapping_dict,
        "calibration_dict": calibration_dict,
        "result": result,
        "missing_params": missing_params,
        "unused_files": unused_files,
        # Paths are not JSON-safe, so the recipe output port maps to these.
        "unused_file_names": [Path(f).name for f in unused_files],
        "conflicts": {},
        "provenance": provenance,
        "provenance_path": provenance_path,
        "single_channel_data": _single_channel_data(),
        "warnings": list(result.warnings),
    }


def _scan_and_record_raw_configs(
    raw_input_folder,
    output_base,
    verbose=True,
    verify_start_time=False,
    file_time_start=None,
    file_time_end=None,
):
    """Scan a whole folder of raw files and save their configurations.

    The folder at a time scan behind :func:`generate_standardized_cal_mapping`,
    reused only when ``raw_file_configs.fingerprint.json`` shows the saved
    configurations came from the same files and window. Recipes fan the scan
    out per file instead, with :func:`read_raw_file_config` mapped over the raw
    file list and :func:`record_raw_file_configs` collecting the results.

    Returns:
        tuple: ``(file_configs, frequencies_set)``.
    """
    raw_input_remote = _storage.is_remote(raw_input_folder)
    if not raw_input_remote:
        raw_input_folder = Path(raw_input_folder)

    dirs = _calibration_dirs(output_base)
    raw_configs_path = dirs["raw_configs"] / "raw_file_configs.yaml"
    raw_scan_fingerprint_path = dirs["raw_configs"] / _RAW_SCAN_FINGERPRINT_NAME

    input_options = _storage.execution_storage_options() if raw_input_remote else None
    scan_fingerprint = _raw_scan_fingerprint(
        raw_input_folder, input_options, file_time_start, file_time_end,
    )
    reuse_raw_configs = (
        raw_configs_path.exists()
        and _read_fingerprint_sidecar(raw_scan_fingerprint_path) == scan_fingerprint
    )

    if reuse_raw_configs:
        if verbose:
            print(f"Raw file configurations match the requested raw files and "
                  f"window, skipping Step 1: {raw_configs_path}")
        _artifacts.record_artifact(raw_configs_path)
        return load_raw_configs(raw_configs_path), None

    if raw_input_remote:
        file_configs, frequencies_set = _process_raw_folder_remote(
            str(raw_input_folder),
            storage_options=input_options,
            verbose=verbose,
            verify_start_time=verify_start_time,
            file_time_start=file_time_start,
            file_time_end=file_time_end,
        )
    else:
        # Filter the glob result up front so excluded files are never read
        # in full (the boundary file's headers are read to place it).
        local_raw_files = sorted(raw_input_folder.glob("*.raw"))
        if file_time_start is not None or file_time_end is not None:
            before = len(local_raw_files)
            local_raw_files = _storage.filter_paths_by_file_time(
                local_raw_files,
                file_time_start,
                file_time_end,
                verbose=verbose,
            )
            if verbose:
                print(
                    f"  Filename-time filter: {before} -> "
                    f"{len(local_raw_files)} raw file(s) "
                    f"({file_time_start} to {file_time_end})"
                )
            if not local_raw_files:
                raise FileNotFoundError(
                    f"No .raw files in {raw_input_folder} within the "
                    f"filename-time window ({file_time_start} to {file_time_end})"
                )
            raw_files_arg = local_raw_files
        else:
            # Let process_raw_folder glob as before (byte-identical path).
            raw_files_arg = None

        file_configs, frequencies_set = process_raw_folder(
            raw_input_folder,
            verbose=verbose,
            verify_start_time=verify_start_time,
            raw_files=raw_files_arg,
        )

    save_yaml(file_configs, raw_configs_path)
    # Written after the configs so a crash mid-scan leaves no fingerprint
    # claiming the incomplete file is current.
    _write_fingerprint_sidecar(raw_scan_fingerprint_path, scan_fingerprint)
    _artifacts.record_artifact(raw_configs_path)
    if verbose:
        print(f"\nSaved raw file configurations to: {raw_configs_path}")

    return file_configs, frequencies_set


def generate_standardized_cal_mapping(
    raw_input_folder,
    cal_input_folder,
    output_base,
    global_params=None,
    cruise_id=None,
    record_author=None,
    short_filenames=True,
    keep_unused=True,
    conflict_resolution="error",
    verbose=True,
    verify_start_time=False,
    file_time_start=None,
    file_time_end=None,
    tolerances=None,
    unmapped_channels=None,
):
    """Run the full calibration pipeline: raw config extraction, calibration
    standardization, channel-to-calibration mapping, and verification.

    A thin sequence over the public steps, which a recipe calls individually so
    each is cached on its own: :func:`read_raw_file_config` and
    :func:`record_raw_file_configs`, :func:`standardize_calibration_files`,
    then :func:`build_calibration_mapping`.

    Steps performed:
      1. Read raw file configurations and save to YAML.
      2. Parse manufacturer calibration files (EK60/EK80), validate, and save
         each channel as an individual single-channel .yaml file.
      3. Load single-channel files, match raw channels to calibration data,
         handle unused files, resolve conflicts, and save mapping files.
      4. Verify that all required calibration parameters are present and that
         every remaining single-channel file is referenced by the mapping.

    Steps 1 and 2 are skipped independently when their outputs are already
    current under *output_base*, so re-running is cheap:

      * Step 1 is reused only when the saved ``raw_file_configs.yaml`` was
        scanned from the same raw files and the same time window being asked
        for now, recorded in a ``raw_file_configs.fingerprint.json`` sidecar.
        Point *raw_input_folder* somewhere else, or move the window, and the
        scan re-runs. This is the expensive step on a ``gs://`` folder.
      * Step 2 is reused when ``standardization.fingerprint.json`` shows the
        same manufacturer files already produced the single-channel files that
        are there. Deleting one of those files does not bring it back, which is
        what the ``"error"`` conflict workflow relies on. To force a re-parse,
        delete the sidecar.

    Steps 3 and 4 always run, so the mapping files always reflect the current
    raw configs and single-channel files.

    Args:
        raw_input_folder: Path to folder containing .raw files. May be a remote
            fsspec URL (``gs://bucket/survey/raw``), in which case each raw file
            is downloaded to local scratch, scanned, and its local copy deleted
            before the next is fetched. Requires ``pip install
            aa-si-calibration[gcs]``.
        cal_input_folder: Path to folder containing manufacturer calibration
            files (.cal for EK60 or .xml for EK80). May be a remote fsspec URL;
            these files are small, so the folder is downloaded to a local
            scratch directory for the duration of the parse.
        output_base: Path to the root output directory.  Subdirectories for
            raw configs, single-channel files, mapping files, logs, and
            (optionally) unused calibration files will be created beneath it.
        global_params: Optional dict of global parameters applied to every
            single-channel file (e.g. ``{"cruise_id": "...",
            "record_author": "..."}``). Kept for backward compatibility.
        cruise_id: Optional cruise identifier to apply to every generated
            single-channel file. Overrides or validates against
            ``global_params["cruise_id"]`` when provided.
        record_author: Optional record author to apply to every generated
            single-channel file. Overrides or validates against
            ``global_params["record_author"]`` when provided.
        short_filenames: If True, use compact filenames for single-channel
            calibration files and mapping keys (default True).
        keep_unused: If True, unused/rejected calibration files are moved to
            an ``unused_calibration_files`` subfolder instead of being deleted
            (default True).
        conflict_resolution: Strategy when a raw channel matches multiple
            calibration files.  ``"interactive"`` prompts the user to choose;
            ``"error"`` raises a ValueError listing the conflicts (default).
        tolerances: Per-field match tolerances, passed through to
            :func:`build_calibration_mapping`.
        verbose: If True, print progress information (default True).
        verify_start_time: Forwarded to process_raw_folder. If True, EK80 files
            are additionally read with the full SimradFileReader to verify
            metadata_start_time (slower). Default False uses the fast single
            pass scan.
        file_time_start: Optional inclusive lower bound (ISO string or datetime)
            on each raw file's recording span, restricting which raw files are
            scanned. The span is inferred from the ``D{YYYYMMDD}-T{HHMMSS}``
            name stamps: a file's own stamp is its start and the next file's
            stamp is its end, so a file that starts before this bound but
            records into the window is kept. Should match the window used to
            select files for processing. For a remote folder the filter runs
            before any file is downloaded.
        file_time_end: Optional inclusive upper bound; see *file_time_start*.

    Returns:
        dict with keys:
            - mapping_dict: {filename: {channel_id: cal_key, ...}, ...}
            - calibration_dict: {cal_key: {param: value, ...}, ...}
            - result: The MappingResult object from build_mapping.
            - missing_params: Dict of calibration keys with missing required
              parameters (empty dict means all present).
            - unused_files: List of Path objects for calibration files not
              referenced by the mapping (empty list means all used).
            - unused_file_names: The same files as plain names, which unlike
              Path objects survive a round trip through JSON.
            - warnings: The standardization's warnings about the channels and
              their spheres, then the mapping's about combined records.
    """
    # The input folders may be URLs and are coerced by the steps that read
    # them; outputs always stay local.
    output_base = Path(output_base)

    # Validated before any I/O, so a metadata mistake does not half-write a
    # calibration folder.
    global_params = _resolve_global_params(
        cruise_id, record_author, global_params, "generate_standardized_cal_mapping"
    )

    _calibration_dirs(output_base, keep_unused=keep_unused)

    # Step 1: read raw file configurations.
    _file_configs, frequencies_set = _scan_and_record_raw_configs(
        raw_input_folder,
        output_base,
        verbose=verbose,
        verify_start_time=verify_start_time,
        file_time_start=file_time_start,
        file_time_end=file_time_end,
    )

    # Step 2: convert manufacturer files to standardized single-channel files.
    standardized = standardize_calibration_files(
        cal_input_folder,
        output_base,
        frequencies=frequencies_set,
        global_params=global_params,
        short_filenames=short_filenames,
        verbose=verbose,
    )

    # Steps 3 and 4: map, resolve conflicts, save, verify.
    mapped = build_calibration_mapping(
        output_base,
        conflict_resolution=conflict_resolution,
        keep_unused=keep_unused,
        short_filenames=short_filenames,
        verbose=verbose,
        tolerances=tolerances,
        unmapped_channels=unmapped_channels,
        cruise_id=global_params["cruise_id"],
        record_author=global_params.get("record_author"),
    )
    mapped["warnings"] = standardized["warnings"] + mapped["warnings"]
    return mapped
