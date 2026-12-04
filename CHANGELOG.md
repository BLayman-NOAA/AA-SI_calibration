# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Fixed: a prefix scan that ends inside an XML datagram
- The datagram walker in `raw_reader_api` stops at an XML0 or NME0 datagram
  the file ends inside, instead of passing on the cut piece. The prefix scan
  reads a file's leading 8 MiB first, and on HB2407 D20240905-T051837 that cut
  left 4 bytes of an XML0 body, which the recovering parser turned into no
  element at all: `read_raw_file_config` failed with "'NoneType' object has no
  attribute 'tag'". A whole file reads as before. An XML0 datagram with no
  element in it is now skipped too.

### Changed: the last ping time of a remote raw file is one request
- `last_ping_time` fetches the last 256 KiB of a remote file in one request
  and walks back to the last ping in memory. It used to make two requests per
  record, and an EK80 file ends with a run of navigation and motion records
  after its last ping, so the walk cost 8 to 26 requests per file. On 12
  RL2307 files read from a workstation it went from 1.8 s to 0.15 s per file,
  which is most of the per-file cost of the prefix scan. A ping datagram
  larger than the held tail costs one more 16 byte read. Results are
  unchanged on 12 RL2307 and 8 HB1603 files. Mirrored in
  `aa_si_utils.raw_file_times`.

### Added: calibration parameters with no value can be left out
- `extract_standardized_calibration_parameters` takes `omit_unset`. Set, it
  leaves out of `cal_params` every parameter the calibration gives no value
  for on any channel, so echopype uses the value the raw file records. An EK80
  calibration file reports no angle sensitivity (HB2407's leave the element
  empty); passed on as None it ended up in the Sv dataset, where echopype's
  split-beam angle step failed on it. The default, False, returns every
  parameter as before.

### Changed: the archive keeps only the calibrations the mapping uses
- `save_calibration_archive` writes to `Standardized_Reports/` only the channel
  files the mapping names and the sources of any record it averaged or merged.
  It used to write every channel it was given, so an archive saved from the
  mapping step's data (the metadata UI's route) also held the unused
  calibrations, while one read from the outputs folder lacked the sources of
  combined records. Reading the folder now also reads
  `unused_calibration_files/`, where the mapping sets those sources aside.
- Reading the outputs folder passes over an empty `unused_calibration_files/`,
  which is how the mapping leaves it when nothing was averaged or merged.
- A calibration file key found in both `single_channel_calibration_files/`
  and `unused_calibration_files/` is archived from the single-channel folder,
  which holds the newer copy. Duplicate keys in data the caller passes are
  still refused.
- A source of an averaged or merged record that the provenance names and the
  channels lack is reported on the terminal, and the archive is written
  without it. A mapping run with `keep_unused=False` deletes those sources.

### Changed: a parameter set on some channels only is reported
- `extract_standardized_calibration_parameters` prints a warning naming each
  calibration parameter that has a value on some channels and none on others,
  and the channels without one. The values are returned as before, with or
  without `omit_unset`. Sv does not read the angle parameters and still
  computes; split-beam angles need a value on every channel.

### Changed: averaging across spheres, coverage from measured points, warnings as data
- An average may combine calibrations made with different spheres, as a merge
  already could. `sphere_diameter` and `sphere_material` left the fields every
  source must share; the average keeps the diameter when the sources share it
  and joins the materials.
- Where a calibration record has values is read from its own frequency points:
  a step more than 2.5 times the usual one is a gap (`measured_frequency_bands`).
  A record's `valid_frequency_bands` no longer decides it, so a record without
  them no longer counts as covering the gaps around its sphere's nulls, which
  an average used to interpolate across. An averaged or merged record still
  stores the bands it covers and is read from them. Merge holes now run point
  to point, slightly wider than the EK80 band edges.
- New `calibration_checks` module. `standardize_calibration_files` returns
  `warnings`: `sphere_size` (ka above 16.5) and `coverage_gap`.
  `build_calibration_mapping` returns `warnings`: `different_spheres`,
  `overlap_difference` (above 0.5 dB) and `merge_hole`, and lists them on the
  calibration's provenance entry. Each warning is a JSON-safe dict with
  `code`, `severity`, `calibration_key`, `band_hz`, `value` and `message`.
  Cautions are printed to the terminal and notes to the run log.
- New `sphere_model` module: the theoretical target strength of a tungsten
  carbide or copper calibration sphere (MacLennan 1981), checked against ICES
  CRR 326 and the curves the EK80 software stores. Standardizing uses it for a
  `near_null` warning wherever an error of 0.5% in the sphere's size or sound
  speeds changes its target strength by more than 0.25 dB. Adds `scipy` to the
  dependencies.
- The conflict prompt, the conflict report and `describe_conflicts` show each
  candidate's sphere and the frequencies it covers (`coverage_hz`).
- `merge_hole_warning` was removed; its message is the `merge_hole` warning.

### Added
- The pipeline is callable as separate steps: `read_raw_file_config` (one raw
  file), `record_raw_file_configs` (sort and save the survey's configurations),
  `standardize_calibration_files`, and `build_calibration_mapping`.
  `generate_standardized_cal_mapping` is unchanged and is now a thin sequence
  over them. Splitting them lets a caller cache, resume, or re-run each stage
  on its own.
- `standardization.fingerprint.json`, recording which manufacturer files
  produced the single-channel files. Step 2 previously skipped whenever the
  output directory was non-empty, so a parse interrupted part way through left
  a partial set that the next run treated as complete. The sidecar is written
  only after every channel file lands. It answers to the manufacturer folder,
  so deleting a single-channel file still does not bring it back, which the
  `conflict_resolution="error"` workflow depends on; emptying the folder
  re-parses.
- `conflict_resolution="interactive"` now works inside a recipe step. The
  conflict options go to the terminal rather than only the captured run log,
  and a run with no interactive input fails before any calibration file is
  moved. Standalone and notebook callers are unaffected: with no recipe step in
  play the prompt is the builtin `input()`.

- Remote (`gs://`) raw and calibration **input folders** in
  `generate_standardized_cal_mapping`, detected by URL scheme. Remote raw files
  are scanned one at a time (each downloaded to local scratch, read for channel
  config, then the local copy deleted before the next — the deep readers stay
  strictly local); a remote calibration folder is bulk-localized for the parse.
  New `gcs` extra (`pip install aa-si-calibration[gcs]`) provides fsspec/gcsfs;
  new `aa_si_calibration._storage` helper module.
- `process_raw_file` (single-file public entry point) and `_config_sort_key`,
  factored out of `process_raw_folder` (which is unchanged for local callers
  and gained an optional pre-resolved `raw_files` argument).
- Optional filename-datetime filtering (`file_time_start` / `file_time_end`)
  on `generate_standardized_cal_mapping`, matching the datetime encoded in each
  raw file's name; out-of-window remote files are never downloaded.
- Averaging calibration candidates. A conflict in `calibration_choices` can be
  answered with a list of candidate keys, and the interactive prompt accepts
  `1,2`. The candidates are averaged into a new single-channel file keyed
  `<dates>__<frequency>__average-<digest>` with `is_averaged` set, and the
  conflict's channels are mapped to it. Gain, Sa correction and equivalent beam
  angle are averaged in the linear domain, and FM records over the union of
  their frequency points as pyEchoLab does. Calibrations that differ in
  hardware, settings or sphere are refused. New `averaging` module,
  `average_calibration_records` and `average_candidates`.
- `build_calibration_mapping` returns `single_channel_data`, which includes any
  averaged record, and takes `record_author` for it.
- The provenance report marks averaged calibration files, lists what went into
  each with the gain and Sa correction spread between them, and counts
  `calibration_files_averaged`.
- Schema field `is_averaged`.
- Merging calibration candidates, as the EK80 software merges calibrations
  made with different spheres. A conflict in `calibration_choices` can be
  answered with `{"merge": [keys]}`: the calibrations are taken in the order
  given, the first is used wherever its sphere is valid, and each later one
  fills only what the earlier ones leave. The merged record holds only
  measured points, every field at a point taken from the calibration that
  measured it, and is never averaged where the calibrations overlap. The
  sphere may differ; every other setting must match, and only FM records can
  be merged. A merge item may be `{"average": [keys]}`, so a pre- and
  post-cruise pair can be averaged and merged over a second sphere in one
  choice; only the merged record is written. `{"average": [keys]}` is also
  accepted as the explicit form of a list. The interactive prompt accepts
  `1>2` to merge with 1 first and `(1,2)>3` to average and then merge. The
  merged file is keyed `<dates>__<frequency>__merge-<digest>`, the digest
  taken over the keys in order. Frequencies no calibration covers are
  reported as a warning, never refused. New `merge_calibration_records`,
  `merge_candidates`, `merge_coverage` and `calibration_coverage`.
- Schema fields `is_merged` and `valid_frequency_bands`. The bands are read
  from `ValidFrequencyBands` in an EK80 calibration file and written only on
  FM records, so CW and EK60 standardized files are unchanged.
- The provenance report marks merged calibration files with the calibration
  that supplies each band, the `holes_hz` none covers, the gain and Sa
  correction spread where they overlap, and the ordered sources, a nested
  average described through its own sources. It counts
  `calibration_files_merged`.
- `extract_standardized_calibration_parameters` returns a frequency-dependent
  calibration as an `xr.DataArray` with dims `(cal_channel_id,
  cal_frequency)`, the form `echopype.calibrate.compute_Sv` interpolates at
  each ping's centre frequency, and warns when a channel's centre frequency
  falls outside the bands its calibration covers. An FM record's single
  equivalent beam angle, beam width or angle sensitivity is its value at the
  nominal transducer frequency, and is carried across the band the way
  echopype carries its own, since echopype uses a supplied value as given.
  New `waveform_mode` and
  `encode_mode` select the beam group echopype calibrates, so a file mixing
  CW and FM channels is extracted one group at a time. The comparison
  functions forward both modes to echopype.

### Changed
- `calibration_date` is a list of strings in the schema, one entry per
  calibration behind the record. Single-channel files and `override_channels`
  carrying the old single string are still accepted and read as a one-item
  list, and a one-date key, file name or conflict id is unchanged.
- `DEFAULT_TOLERANCES` moved to `constants`; `mapping_algorithm` still
  exports it.

### Deprecated
- Nothing yet

### Removed
- Nothing yet

### Fixed
- Averaging no longer interpolates an FM calibration across the gaps between
  its valid frequency bands, which are the bands inhibited around its sphere's
  nulls. A source has values only between its own points inside each band, so
  such a gap is filled from the other sources rather than bridged. Records
  without valid bands average as before. A record none of whose points lies
  in its valid bands is refused rather than averaged into nothing.
- An FM calibration reached echopype as a nested list it cannot use; it is
  now passed in the frequency-dependent form echopype accepts.
- `print_calibration_values` failed on a null calibration value, such as the
  angle sensitivities EK80 records leave empty.
- `build_calibration_mapping` returned a mapping that named the rejected
  candidate. With `short_filenames`, it remapped keys that were already
  single-channel file names, renumbering `config-N` over whatever survived a
  conflict, so choosing `config-2` came back as `config-1`. The archive call
  accepted that mapping, because `config-1` was still in `single_channel_data`.
  `channel_mapping.yaml` on disk was right; only the returned dictionaries were
  wrong. The returned keys are now remapped only when they are not file names,
  the same check `save_mapping_files` already made.
- Resolving a conflict removed a calibration file that a raw channel outside
  the conflict had matched on its own, leaving `channel_mapping.yaml` naming a
  key with no file. A rejected key is now kept while any channel is still
  mapped to it.
- Filename-time filtering pulled in a stale raw file from before a gap between
  survey legs. Inferring a file's end from the next file's start stamp assumes
  recording ran continuously, so the last file before a gap looked like it
  recorded for the whole gap and was kept as if it straddled the window start.
  `_storage.filter_paths_by_file_time` now reads the real last ping from the one
  file whose verdict depends on that inference, via the new `raw_file_times`
  module (stdlib-only, deliberately mirrored from `aa_si_utils.raw_file_times`
  rather than shared, per this package's no-dependency-on-`aa_si_utils` rule).
  This also settles the chronologically last file, whose end the names cannot
  bound at all. At most one file per call is opened and only its datagram
  headers are read; for remote folders that is a couple of range requests, not
  a download. Pass `verify_boundary=False` to keep the filter name-only.
- `file_time_start` / `file_time_end` filtering missed raw files that start
  before the window but record into it, because only each file's own name
  stamp (its recording *start*) was compared against the window.
  `_storage.filter_paths_by_file_time` now keeps a file when its span (own
  stamp → next file's stamp) overlaps the window; the chronologically last
  file has no inferred end and still uses the own-stamp rule. Matches the
  same fix in `aa_si_utils.data_retrieval`.

### Security
- Nothing yet

## [0.1.0] - YYYY-MM-DD

### Added
- Initial release
- Basic package structure with src layout
- Development tooling (pytest, black, pylint, pre-commit)

<!--
=============================================================================
CHANGELOG GUIDELINES
=============================================================================

When adding entries, use the following categories:
- Added: for new features
- Changed: for changes in existing functionality
- Deprecated: for soon-to-be removed features
- Removed: for now removed features
- Fixed: for any bug fixes
- Security: in case of vulnerabilities

Each release should have a version number and date in the format:
## [X.Y.Z] - YYYY-MM-DD

Link definitions should be added at the bottom (optional)
