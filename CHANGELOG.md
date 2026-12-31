# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
semantic versioning. Each entry is one line: what changed and what to do about it. The full
old → new API table and output-format detail for the 0.1.0 break are in the migration guide
(*Migrating to 0.1.0* in the docs; `docs/source/migrating_0_1_0.rst`).

## [Unreleased]

### Breaking changes

- Each mission is written as two files, the OG1 file `<id>.nc` and `<id>_full.nc` with every variable (#164).
- The RBR coda oxygen is written as `DOXY` and `MOLAR_DOXY` and the RBR tridente bb700 as `BETA700`, each comment saying how the name was chosen (#164).
- `DEPTH` is missing, not 0, at GPS fixes, where no pressure was measured (#160).
- `PROFILE_DIRECTION` `_FillValue` is -127, not 0, so 0 (neither descending nor ascending) reads back as a value (#160).
- The basestation's `density` is written as `POTDENS0`; TEOS-10 `POTDENS0` only when the basestation wrote none (#160).
- QC `flag_meanings` lose the `QC_` prefix and `flag_values` are int8, not a string (#160).
- `SIGTHETA` that the basestation wrote as full density has 1000 kg m-3 subtracted, recorded in its `comment` and `conversion_units` (#161).
- The depth-averaged current QC is `DAVG_CURR_QC`, not `DAVG_CURR_EAST_QC`; the currents and displacements name it in `ancillary_variables` (#161).
- sg271's `legato_pressure` (identical to `ctd_pressure`) is no longer written as `PRES_2`; `conversion_identical_copies_dropped` names it (#161).
- The wlbb2f puck temperature is written as `eng_wlbb2f_VFtemp` in counts, not `BBP_VFTEMP` in degree_Celsius (#161).
- `PITCH_CTL` is in cm, not counts; `VOLMAX` is labelled cm3, not m^3 (#161).

### Fixed

- `DEPLOYMENT_LATITUDE`, `DEPLOYMENT_LONGITUDE` and `DEPLOYMENT_TIME` now have their OG1 attributes, including `units` and `standard_name` (#165).
- Report pages agree on loss and OG1 conformance counts, and show `DEPLOYMENT_TIME` as a date (#165).
- Time units are written `seconds since 1970-01-01T00:00:00Z`, and `TIME` has no `_FillValue` (#160).
- Integers are narrowed only when the type holds their minimum as well as their maximum; GPS positions and values of 2**24 or more stay float64 (#160).
- `DENSITY` comment says in-situ density, not "raw, uncorrected salinity" (#160).
- A dive the converter rejects is named in `conversion_rejected_dives`, and its scalars, sensors and globals are not used (#161).
- `conversion_units` and the `TIME` records of shifted and dropped timestamps cover every dive, not only the first (#161).
- The Processing page no longer says `DEPTH` is 0 m at GPS fixes (#161).
- A `from: null` unit correction now labels an unlabeled scalar too; a copy that differs from its kept variable on some dives is listed under `differs_on` (#162).

### Changed

- Tests run in parallel by default (pytest-xdist, in the `test` extra; `pytest -n 0` for one process); the coverage gate, now 91%, runs in the Ubuntu 3.11 test job (#163).

## [0.3.1] - 2026-11-11

### Added

- `files=` in `process` writes one of the two files alone (#164).
- `report` (and `process --report`) writes six linked pages beside the OG1 file, not one:
  Conversion (the summary), Variables, Processing, Phase, Basestation and OG1 format
  (`<id>_<page>.html`). Open `<id>_conversion.html`; the nav reaches the others. See *The report
  pages* in the docs.
- The Variables page: every basestation variable once beside its OG1 counterpart (fate, units,
  dtype, values, vocabulary, the steps it went through), with search and filters, including
  *candidate for OG1* (`vocabularies.OG1_CANDIDATE_VARS`).
- The Basestation page: the dive files as read, for missions of any length (dimension sizes by
  dive, variables not in every dive, parameters that change, salinity corrections, global
  attributes that differ, variables by dimension).
- The Basestation page compares the basestation's corrected and uncorrected salinity with
  salinity recomputed from its conductivity (`gsw.SP_from_C`, for the page only), overall and
  by dive.
- The conversion record (`<id>_conversion.json`) gains `input_variables`: each input variable's
  dimensions, units, dtype and value count. Convert again to fill the input side of the pages
  for older files.

### Changed

- The Conversion page is a summary (losses, flight-model inputs, sensors and calibration
  comments, one variable traced); the per-variable tables, scalars and global attributes moved
  to the Variables, Basestation and OG1 format pages. Every page shares one masthead and numbers
  its sections.
- The `process` presence line points at the Basestation page, which draws the patterns.

## [0.3.0] - 2026-11-06

### Breaking changes

- `PHASE` is assigned from the glider's state table (`gc_state_state`), or its G&C events when
  the file has no state table, or pressure alone, following the OG1 phase translation table;
  GPS fixes are surfacing (3); pairs the table does not list (the surface coast) are ignored. Files now carry surfacing, inflection (5)
  and parking (4, a loiter); before, `PHASE` was descent to the pressure maximum and ascent
  after. `PHASE` is a byte with `_FillValue` 0, `flag_values`/`flag_meanings` from the OG1
  vocabulary and `phase_calculation_method` naming the signal per dive; `PHASE_QC` is 0 (no QC)
  with the OG1 flag scale. Reconvert. See *How the phase is assigned* in the docs.
- `PROFILE_NUMBER` follows `PHASE` as OG1 defines it: one number per run of descent or ascent,
  -9999 on every other data point; it was the dive split at the pressure maximum, every data point
  numbered. `tools.add_profile_number` (and `assign_profile_number`) is removed: call
  `tools.add_phase`, then `tools.add_profiles`.
  New: `PROFILE_DIRECTION` (1/-1/0) and `SEGMENT_NUMBER` (+1 on each entry to surfacing).
- `DIVE_NUMBER` is renamed `dive_number` (lower case: not an OG1 variable). Rename it in your code.
- Each GPS fix is one data point, normally with no duplicate `TIME` at a fix (fixing `sel(TIME=)`,
  `swap_dims` and resampling on the previously non-unique index). Three duplicate sources were
  removed: the second data point `add_gps_info_to_dataset` appended per fix (now the OG1
  `LATITUDE_GPS`/`LONGITUDE_GPS`/`TIME_GPS` and the fix's surface `LATITUDE`/`LONGITUDE`/`DEPTH`
  (0 m) are written onto the one `gps_info` data point); a fix logged twice within a dive (the
  merge now drops the exact repeat instead of shifting it +0.5 s); and the same fix re-logged
  across a dive boundary (deduplicated at the mission concat, keeping the end-of-dive copy, when
  the later copy carries nothing but the fix; otherwise both are kept with a WARNING).
  `TIME_GPS` is the raw `log_gps_time`, matching its declared source even where the merge
  shifted a repeated timestamp on `TIME`. `N_MEASUREMENTS` is shorter by the removed fixes. The
  phase page still draws each dive's full set of fixes (a boundary fix dropped from one dive is
  recorded in `conversion_dropped_gps_fixes` and redrawn there). Reconvert. The raw `log_gps_*`
  engineering fields are unchanged.
- Sensor serial numbers and calibration dates are read from the calibration comments by named
  rules; files differ from 0.2.0 wherever the old parser was wrong. Reconvert. On the samples:

  | | 0.2.0 wrote | now |
  |---|---|---|
  | sg005 CTD (`SBE 24520-1 calibration 04FEB08`) | `SENSOR_CTD_245201` | `SENSOR_CTD_24520-1` |
  | sg005 WET Labs (no comment) | `SENSOR_FLUOROMETER_0000`, date `00-00-0000` | `SENSOR_FLUOROMETER_UNK`, date `UNK` |
  | sg271 tridente / coda calibration date | `backscatter_00: 2025-02-26, chlorophyll_00: …` | `2025-03-11` / `2025-03-20` (latest channel) |

  Other formats in the test table: `25281-1` and `F0012` keep their dash and letter (were
  `252811`, `0012`); `SBE#29613t1/c1` reads `29613` (was `0000`); `9/10/08` reads 10 September
  (was 9 October, day-first). An unreadable serial or date is `UNK`, never `0000`.
- Two-number dates are read by separator when both readings fit: slashes month-first
  (`9/10/08` → 10 September), dots and dashes day-first (`12.05.2012` → 12 May); the old parser
  read every such date day-first. Year-first dates (`2012-05-12`, `2012/05/12`) and
  `May 12, 2012` are read. The date must directly follow the calibration keyword (a serial label
  and `on` aside); a later date in the comment is not read.
- The old parser's placeholder values (`0000`, `00-00-0000`, `0000-00-00`, `Format Error`,
  `None Found`) are no longer written.
- `sensors.<key>.calibration_date` in `mission.yaml` must be an ISO date (`YYYY-MM-DD`);
  `seagliderOG1 validate` reports anything else as an ERROR.
- Variables passed through under their basestation names now take the canonical unit spellings
  the OG1 variables use (`g/kg` → `g kg-1`, `kg/m^3` → `kg m-3`, `degrees_Celsius` →
  `degree_Celsius`, `meters` → `m`); one in `cm/s` is converted to `m s-1` (values ×0.01, with
  `original_units`, a `comment` and a `conversion_units` entry). The same applies to the scalars and
  to OG1-named variables whose configuration gives no units (`PITCH`, `ROLL`, `HEADING` in
  `degree`). Spellings the units table does not know are left as written, and a per-dive scalar
  stored as text keeps units that would need its values converted. `glide_angle_gsm`, labelled
  `cm/s` by basestation 2.8 and 2.10 but holding degrees, is relabelled `degree` like
  `glide_angle`. `GLIDE_ANGLE` is now `degree`; the wave periods `seconds`; `DEPTH_Z` `m`.
- The pre-0.1.0 names that warned or raised through 0.1.x and 0.2.x are removed, with the
  `convertOG1` module; using one gives Python's ordinary `AttributeError` (`ImportError` for
  `from ... import`). `plotters.show_*` no
  longer accept a file path. The replacements are in *Migrating to 0.1.0*; the list is in
  *Migrating to 0.3.0*.
- No `SA` or `CT` in the output: files carry practical salinity (`PSAL`), as TEOS-10 recommends
  archiving (SA depends on the gsw version's absolute-salinity-anomaly atlas). A basestation file's
  `absolute_salinity` and `conservative_temperature`, renamed `SA`/`CT` in 0.2.0, pass through
  under those names with the basestation's own attributes. `POTDENS0` is still derived (SA and CT computed on the way, not written).
  Compute SA and CT with `gsw.SA_from_SP` and `gsw.CT_from_t` when needed.
- The variable attribute `uri` is renamed `vocabulary`, OG1's name for it. Every link names a
  current term in NERC's identifier form (`http://vocab.nerc.ac.uk/collection/OG1/current/TEMP/`):
  the OG1 term wherever OG1 has one (`TIME`, `DOXY`, `CHLA`, the irradiance, backscatter and
  attitude variables moved from P02; `TEMP_OXYGEN` → `TEMPDOXY`; `LATITUDE_GPS`/`LONGITUDE_GPS` →
  `LAT_GPS`/`LON_GPS`), P01 only where OG1 has none. Twelve links that did not resolve are fixed,
  `SA`'s link (no such OG1 term) is removed, and `DEPTH`, `PHASE`, `PROFILE_NUMBER` and
  `SOUND_VELOCITY` (`SOUNDVEL`) gain one. Read `vocabulary` instead of `uri`.
- `standard_name` is a current CF standard name on every variable: `CHLA` is
  `mass_concentration_of_chlorophyll_a_in_sea_water` (was the deprecated
  `concentration_of_chlorophyll_in_sea_water`), `OXYSAT` is
  `fractional_saturation_of_oxygen_in_sea_water`; the names that are not CF are removed from
  `ED380`, `ED490`, `GLIDER_HORZ_VELO_MODEL`, `GLIDER_VERT_VELO_MODEL`,
  `GLIDER_VERT_VELO_PRESSURE` and `VERT_CURR_MODEL`.
- The unused `HUMIDITY`, `PRESSURE_AIR`, `TEMP_AIR`, `WIND_SPEED` and `WIND_DIRECTION` entries
  are removed from the variable attributes (no basestation variable maps to them).

### Added

- A phase page, `<id>_phase.html`, is written beside the conversion page (`process --report`,
  `report`): how `PHASE` was assigned, rows per phase, one dive from the middle of the
  mission, every dive's phase shares with its depth and duration, and pitch against dP/dt.
- `POTDENS0` (TEOS-10, via gsw) is added when the basestation does not write it; `PSAL` is
  computed from conductivity only when a file has no salinity. Each carries `sources` and a
  `comment` naming the gsw functions and version, and is listed in `conversion_derived_variables`.
  Files have had no `POTDENS0` since 0.2.0.
- The conversion page's practical-salinity comparison adds salinity recomputed from `CNDC`, `TEMP`
  and `PRES`, showing the size of the basestation's salinity correction.
- `original_calibcomm` attribute on each `SENSOR_*` variable: the calibration comment exactly as
  written in the basestation file. Kept when `sensors:` corrects the serial or date.
- `sensor_calibration_dates` attribute on sensors whose comment gives one date per channel (RBR):
  every channel date, `"<channel>: <YYYY-MM-DD>"` joined by `"; "`.
- `conversion_sensor_calibration` global: per `SENSOR_*` variable, the basestation variable the
  comment came from, the serial and date rules that read it, a note, and the checks that fired.
- Checks on the parsed values, kept as written: a calibration date after the mission's first
  sample or more than 30 years before it (noted in the sensor's `comment`, logged, amber on the
  conversion page); a date with two readings chosen by convention (logged, amber); two sensors
  sharing a serial number (logged, amber).
- Two sensors that would get the same `SENSOR_*` name (e.g. two fluorometers with no serial) are
  both written, the second with its sensor key appended, and a WARNING names them; before, the
  second overwrote the first.
- A serial or date the first dive's comment leaves `UNK` is taken from the first later dive whose
  comment gives it without contradicting the first (a different serial or date), with the source
  in the sensor's `comment`.
- Conversion page "Calibration comments" table: one row per sensor, the basestation variable and
  comment beside the `SENSOR_*` variable, serial, calibration date, channel dates, rules and note.
- Docs page "How calibration comments are read": the serial and date rules and every comment the
  parser is tested against, generated from `tests/data/calibcomm_answers.csv`.
- `tests/data/calibcomm_answers.csv` (50 comments from 13 gliders, basestation 2.8, 2.10 and 3.0.6) and
  `scripts/collect_calibcomm.py`; tests that read the out-of-repo dev pack run when
  `SEAGLIDEROG1_DEV_DATA` is set.
- Offline copies of the NERC OG1 collection, the P01 terms in use and the CF standard-name table
  (`tests/data/vocabularies/`, written by `scripts/fetch_vocabularies.py`); the tests check every
  `vocabulary` link and `standard_name` against them without the network.
- Docs page "Variable vocabulary": every variable's `vocabulary` term (with its label) and
  `standard_name`, and the variables without a term, written from the configuration on every
  docs build.

### Fixed

- `PROFILE_NUMBER` carries its `vocabulary` in the file (it was in the configuration but not
  applied); `PROFILE_DIRECTION` and `SEGMENT_NUMBER` are in the configuration as OG1 variables,
  so the conversion page and `seagliderOG1 list` treat them as OG1.
- Every variable on `N_MEASUREMENTS`, `_QC` variables included, carries
  `coordinates = "TIME LONGITUDE LATITUDE DEPTH"` (OG1's coordinates in the manual's order,
  blank-separated as CF requires); the basestation's `"ctd_time longitude latitude ctd_depth"`,
  which named variables the OG1 file does not have, no longer survives on the `_QC` and a few
  other variables.
- `TEMP_OXYGEN`'s `long_name` is OG1's `TEMPDOXY` label ("Sea temperature from oxygen sensor
  ITS-90 scale"); it said "by CTD".
- Placeholder `long_name`s are replaced: `TEMP_FREQ` and `COND_FREQ` are the frequencies reported
  by the CTD temperature and conductivity sensors; `O2_FREQ` takes OG1's `FREQDOXY` label and
  term; `BBP470_REF` and `BBP700_REF` name the WET Labs BB2F `blueRef`/`redRef` as reported by
  the instrument (they read "What is this variable?" and "maybe dark counts").
- Basestation 2.10 files (`gc_state_secs` written as seconds from the dive start) no longer put rows
  in January 1970; the output name and `time_coverage_start` take the dive's real start.
- A current-year calibration date is no longer rejected, and the same comment no longer parses
  differently from one year to the next: the parser does not read today's date.

## [0.2.0] - 2026-10-24

### Breaking changes

- Density-family output values change where the basestation mislabelled their units. The
  basestation writes `density`, `density_insitu`, `sigma_t` and (on basestation 2.8) `sigma_theta`
  as `g/m^3` while holding kg m-3-magnitude values; 0.1.0 trusted the label, applied a factor, and
  wrote them 1000x too small. The label is now corrected to `kg m-3` before conversion, so no factor
  runs and the output equals the basestation value, with the basestation label kept as
  `original_units` and noted in `comment`:

  | variable | basestation label | 0.1.0 wrote | now |
  |---|---|---|---|
  | `DENSITY` (sg271) | `g/m^3` | 1.027 | 1027 |
  | `SIGMA_T` (sg271, sg005) | `g/m^3` | 0.027 | 27.3 / 27.1 |
  | `SIGTHETA` (sg005) | `g/m^3` | 0.027 | 1027 (full density; see below) |

  A file read from 0.1.0 differs; reconvert. On basestation 2.8 `sigma_theta` holds full density
  (~1027), not the anomaly its name implies; the value is **not** altered (it is left as-is and
  flagged on the conversion page, never silently changed), so `SIGTHETA` carries density magnitude
  on those files — correct it with `drop_variables` or a `mission.yaml` override.
- `gsw_sigma0` is no longer mapped to `POTDENS0`. `gsw_sigma0` is the density anomaly
  (sigma0 = potential density − 1000); OG1 `POTDENS0` is full potential density, so the mapping
  produced a `POTDENS0` ~1000 out of range. `gsw_sigma0` now passes through under its own name;
  `POTDENS0` is absent until it is derived properly in a later release. The conversion page
  recommends dropping `gsw_sigma0`.
- A basestation units spelling that no view resolves is now refused with `UnitsError` rather than
  written through unchecked. Every source units string resolves to the OG1 variable's canonical
  spelling and a factor through one view (`vocabularies.UNITS`) over the vendored units layer; add
  a new spelling there (with its source and a verified factor) or correct the label in the mission
  config.
- The wrong-quantity oxygen mappings are removed: `dissolved_oxygen → DOXY` and
  `dissolved_oxygen_sat → OXYSAT`. The sources were a per-mass concentration and a saturation
  mapped onto OG1 quantities they are not; they now pass through under their own names and are
  recommended for drop. `DOXY` comes only from `oxygen_concentration`, `OXYSAT` only from the
  percent `O2_sat` source.
- The three ad-hoc unit tables in `vocabularies` (`unit_str_format`, `unit1_to_unit2`,
  `preferred_units`) are removed; access raises naming `vocabularies.UNITS`. The three
  `tools` unit helpers (`reformat_units_str`, `reformat_units_var`, `convert_units_var`) are
  deprecated (warn, removed 0.3.0) and now resolve through `vocabularies.UNITS`: a spelling the
  view cannot relate raises `UnitsError` instead of the old silent pass-through, and the
  `unit_format` / `unit1_to_unit2` dict arguments are gone.

### Added

- `unit_corrections` mission.yaml key: per-mission units-label corrections keyed by the basestation
  variable name (`{from, to}`, with `from: null` for an unlabelled source), applied before
  conversion in origin terms and layered over the package `OG1_unit_corrections.yaml` so a mission
  entry wins on a shared key. For a one-off mislabel on one mission; the package file carries the
  systematic cross-mission defects.
- Conversion report "Unit corrections" section: one row per variable the conversion corrected (label
  fixed, value unchanged), converted (values scaled by the shown factor), or adopted an OG1 label for
  (source carried no units).

- `drop_variables` mission.yaml key: a list of variables to leave out of the output, by OG1 or
  basestation name (matched through `original_name`), the counterpart of `keep_variables`.
  OG1-mandatory variables are never dropped; a dropped variable's `_QC` companion goes with it;
  dropped names are recorded in `conversion_dropped_variables`.
- The conversion page recommends a `drop_variables` block for variables OG1 defines differently
  (first entry `gsw_sigma0`), as a copyable `mission.yaml` snippet.

### Fixed

- The basestation units-label corrections live in `config/OG1_unit_corrections.yaml`, keyed by the
  basestation variable and guarded by the label as written (so sg271's correctly-labelled
  `sigma_theta` is untouched). A value a unit conversion moved outside the OG1 variable's
  `valid_min`/`valid_max` — undoing the conversion lands it back in range — raises `UnitsError`
  (new, in `seagliderOG1.exceptions`) rather than shipping a file off by a unit factor. Values out
  of range for other reasons are left as-is and flagged on the page, never silently changed. Every
  correction is logged once per variable.
- `DELTA_TIME_S` keeps its `seconds` unit. `encode_times_og1` stripped the unit from every variable
  whose name contained `time`, including the numeric `DELTA_TIME_S` duration; it now acts only on
  datetime variables, whose CF units belong in encoding.

## [0.1.0] - 2026-10-22

### Breaking changes

- The public API is a config-first set of verbs on the top-level package: `read`, `convert`,
  `write`, `report`, `enrich`, `process`, `process_missions`, plus `mission.load` / `mission.check`.
  `process("mission.yaml")` loads a configuration and runs read + convert + write (+ report) for
  one mission, so a Python user no longer hand-merges the three global-attribute sections or
  passes a dozen keyword arguments. `to_og1` is renamed `convert` and takes a `mission=` path or
  mapping; `enrich` moved to the package (and `writers`) and takes `mission=`; the batch primitive
  `process_mission` is now internal. The conversion module `convert.py` is renamed `_convert.py`,
  the mission-config schema moved to a new `seagliderOG1.mission`, and the conversion-record
  readers are no longer a public API. See the migration guide.
- `mission.yaml` groups the user-set global attributes into three sections named for the
  conversion page's convention groups — `identity_and_discovery:`, `rights_and_access:`,
  `provenance_and_processing:` — replacing the single `deployment:` block, so the keys you fill
  name the page group they land in. `config_version` is now `3`; `validate` rejects an older
  version (and a stray `deployment:` block), naming the sections, and `seagliderOG1 init`
  regenerates a file. `program`, `program_vocabulary` and `network` leave the sections for the
  forthcoming local-config overlay (set them under `global_attributes:` until it lands); a
  `local_config:` key is reserved (must be `null` — `validate` errors on a non-null value,
  since a dropped override would make a wrong file; no `config_version` bump when the feature
  lands). `convert` / `enrich` keep their single `deployment=` mapping argument.
- The data mode defaults to `realtime` (id and file name suffix `R`) when neither the config
  nor `process --mode` sets it; it was `delayed`. `convert` defaults to `mode="realtime"`,
  and `init` writes `mode: realtime`. Set `mode: delayed` for a delayed-mode file.
- The basestation `naming_authority` (`edu.washington.apl`), `uuid` (one dive file's, written as
  `uri`), `summary` (written as `site`) and `file_version` are no longer carried into the OG1
  file: they describe the basestation files, not the OG1 dataset. `naming_authority` is an
  `identity_and_discovery:` key (written by `init`).
- When the config lists `institutions`, the basestation `institution` global (free text, a postal
  address on sg005) is no longer written as a role-less contributing institution beside them;
  the conversion page offers its registry match as an `institutions:` entry instead. Without
  config institutions it is kept as before.
- The basestation sensor-string variables keep their names (`sbe41`, `sbe43`, `wlbb2f`); they
  were written as `SeaBird SBE 41 CTD`, `Seabird SBE43F`, `Wetlabs BB2FL-VMT` (names with
  spaces). The sensor-key map moved from `OG1_variable_names.yaml` to `OG1_sensor_names.yaml`
  (`vocabularies.sensor_names`).
- `writers.write` refuses an attribute netCDF cannot store (a dict, a bool) with a `TypeError`
  naming it, before anything is written; it used to convert such attributes to text and retry.
- CLI flags in the family shape: `init [dest]` (a directory gets `mission.yaml`, a `.yaml` path is
  that file) replaces `init -o FILE`; `--raw-dir` replaces `init --from` and `process --source`;
  the `mission.yaml` key is `raw_dir` (`source:` is read with a deprecation warning for one
  release; both set is an error). `inspect` prints text only: the HTML page is `seagliderOG1
  report` (`inspect -o` / `--title` exit 2 and say so).
- The conversion record binds to its file by `id` + `tracking_id` (was `id` + `date_created`; an
  older conversion record is still read) and records the file's SHA-256.
- Raw WET Labs counts are no longer written as `BBP700` / `BBP470` (they were labelled m-1); they
  keep their basestation names (`eng_wlbb2f_redCount`, `eng_wlbb2f_blueCount`) with `units: counts`.
  A volume scattering function (`*_bb700`, m-1 sr-1) is no longer written as `BBP700` either.
- A second or later basestation variable mapping to the same OG1 name is numbered with an
  underscore (`DEPTH_2`, was `DEPTH2`); the first keeps the plain name.
- `log_VBD_MIN` is no longer mapped to `VBD_MIN_CNTS` (which `sg_cal_vbd_min_cnts` holds); it is
  written under its basestation name (was `VBD_MIN_CNTS2`).
- Public API reshaped to the OceanGliders family convention — modules, functions and arguments
  renamed (`convert.to_og1`, `writers.write`, `readers.read_mission`, …). See the migration guide
  for the full old → new table.
- Output variable dtypes changed: QC flags `int8` (`6` for unsampled, no `_FillValue`), `PHASE`
  `int8`, `PROFILE_NUMBER`/`DIVE_NUMBER`/`VBD_MIN_CNTS` `int16`, `DEPTH`/`DEPTH_Z` `float32`. A
  reader that assumes the old dtypes or tests `np.isnan` on a QC flag must adapt.
- Time units are `seconds since 1970-01-01T00:00:00Z` / `gregorian` (was `… 00:00:00` /
  `standard`); the instant is unchanged. TEMP units are `degree_Celsius` (was `Celsius`).
- Output `featureType` is `trajectory` (was `trajectoryProfile`); `Conventions` is
  `CF-1.10, ACDD-1.3, OG-1.0` (was `CF-1.10,OG-1.0`).
- Minimum Python raised to 3.11.
- Platform, contributor and institution metadata come from `mission.yaml`, not package defaults: a
  missing `PLATFORM_SERIAL_NUMBER` raises (was `sg000`); other platform fields are `"UNK"` with a
  warning (was `0000000` / a hard-coded model); no `PI` role default; no default EDMO code.
- A missing OG1-mandatory global is no longer written as a placeholder (`null` / `null@null.com`);
  `convert.to_og1` raises `MetadataError`. A config that relied on the fabricated email must set a
  real `contributor_email`.
- `global_attributes` may not set a key with a structured home in one of the three global-attribute
  sections (`validate` and the converter refuse it, naming the section); `id` is overridable under
  `identity_and_discovery:`.
- Per-dive-varying scalars are written as a JSON-string scalar variable instead of broadcast onto
  `N_MEASUREMENTS` (#117); decode the JSON to read them.

### Added

- A bundled sg271 sample mission (three dives, Drygalski Trough, PycnMix) ships inside the package:
  `readers.load_sample_basestation()` returns it, `readers.sample_mission_dir()` gives its path, and
  `seagliderOG1 init --example` writes its config pointing at the packaged dives so the demo runs from
  a `pip install`. The `init` template lists the OG1 `tracking_system` and `battery_type` vocabularies.
- A `deployment_information:` block in `mission.yaml` (`DEPLOYMENT_TIME`, `DEPLOYMENT_LATITUDE`,
  `DEPLOYMENT_LONGITUDE`) sets the OG1 deployment variables from the cruise log instead of deriving
  them from the first in-water fix; a `DEPLOYMENT_TIME` after the first data sample warns.
- The v0.0.2 names are importable for one release and warn: a renamed name (e.g.
  `readers.load_basestation_files`, `convertOG1.convert_to_OG1`, `writers.save_dataset`)
  delegates to its 0.1.0 spelling and emits a `SeagliderDeprecationWarning` naming it; a removed
  name (e.g. `convertOG1.process_and_save_data`, `vocabularies.load_default_contributors`) raises
  with a message pointing at the migration guide. All of it is removed in 0.3.0. See *Migrating
  to 0.1.0*.
- `sensors:` in `mission.yaml` (`to_og1(sensors=...)`): correct a basestation sensor record's
  `serial_number` and `calibration_date` by its sensor key; the corrected serial names the
  `SENSOR_*` variable, and its `comment` records the replaced value.
- Conversion page: a *Sensors named by OG1* table (type, maker, model, serial, calibration date,
  the variables using each sensor; amber for a placeholder or shared serial); suggestions for a
  `identity_and_discovery.id` from a conversion starting at dive 1, and for registry entries close to an
  unmatched institution name. `creator_*` / `publisher_*` are no longer suggested (OG1 uses
  `contributor_*`). The missing-globals box also lists the OG1 highly-desirable globals
  `validate` warns about, each labelled with its tier.
- `validate` reports a `global_attributes` key that belongs in a global-attribute section (naming the
  section and the lines to write) or that the converter computes, before any file is read; `process` used to
  refuse it only after loading the mission.
- Conversion page: *mission.yaml against the data*, copyable `mission.yaml` lines where the
  requested `dives` or a config platform field (serial, firmware, basestation version, WMO id)
  differs from the basestation files, where platform fields were written as `UNK` or omitted,
  where the EDMO registry resolved an institution id the config left null, and for missing ACDD
  globals (under a global-attribute section or `global_attributes:`). The conversion record records the `dives`,
  `platform` and `institutions` values `process_mission` was given.
- Three ACDD globals derived from the data: `geospatial_bounds` (lat/lon bounding box as a WKT
  polygon, latitude first), `geospatial_vertical_positive` (`down` or `up`, from the sign of mean
  DEPTH), and `time_coverage_duration`
  (end − start as an ISO 8601 duration). Recorded as `derived` in `conversion_attribute_sources`.
- `CONTRIBUTING.md`: licensing of contributions, credit and authorship, and scope.
- `seagliderOG1 draft --raw-dir DIR`: convert with no config to see what the basestation files
  hold — `<id>_draft.nc` (a `draft` global, no `OG-1.0` in `Conventions`), a draft conversion
  page with the basestation's own global attributes, the conversion record, and a proposed
  `<id>_draft_mission.yaml`. `convert.process_mission(draft=True)`.
- `seagliderOG1 report FILE.nc [-o DIR | --report-dir ROOT]` writes the conversion page;
  `process --report-dir ROOT` writes it to `ROOT/<id>/`, apart from the data.
- `seagliderOG1 enrich FILE.nc [CONFIG] [--doi DOI]` / `convert.enrich`: set globals (e.g. a DOI)
  on a written file in place; sets `date_modified`, appends `history`, renews `tracking_id`,
  keeps `date_created`, rebinds the conversion record.
- A `tracking_id` global (UUID, new on every write); `writers.file_sha256`, `writers.write_sidecar`.
- Conversion page: a conventions box under the global attributes — what `Conventions` claims, ACDD
  1.3 highly recommended / recommended present (lists from the IOOS compliance-checker 6.1.0), and
  dimensioned floating-point variables without `units`.
- `seagliderOG1` CLI: `init`, `validate`, `process`, `inspect`, `list`; `-v`/`-vv` for diagnostics.
- `seagliderOG1.contributors` module and `config/institution_registry.yaml` (EDMO codes).
- `convert.to_og1` gains `contributors=`, `institutions=`, `platform=`, `deployment=`,
  `global_attributes=`, `mode=`; `convert.name_mapping(datasets)` returns the variable-mapping table.
- Three global-attribute sections in `mission.yaml` — `identity_and_discovery:`, `rights_and_access:`,
  `provenance_and_processing:` — with `config_version: 3`.
- Optional platform variables: `PLATFORM_NAME`, `TELECOM_TYPE`, `TRACKING_SYSTEM`, `BATTERY_TYPE`,
  `BATTERY_PACK`, `platform_maker_vocabulary`.
- `required:` tier block in `config/OG1_global_attributes.yaml` → `vocabularies.REQUIRED_GLOBALS`.
- `seagliderOG1.exceptions.MetadataError`.
- `conversion_attribute_sources` global: JSON provenance of each written global (names only).
- Conversion record: per-variable `original_name` on every variable, and the `conversion_dimensions`,
  `conversion_derived_variables` and `conversion_dropped_variables` globals record each dimension's
  fate, the converter-created variables, and any `keep_variables` drops; `inspect --conversion`
  prints them from the file.
- Scalar parameters carry `storage_type` (`constant_scalar` or `per_dive_scalar`); `inspect
  --conversion` lists them in a Scalar parameters section and `inspect --parameter NAME` decodes a
  per-dive JSON scalar to a dive/value table.
- Template lines name each key's destination (variable / attribute / global); `validate` gives a
  case hint on a mis-cased key.
- `writers.write` applies lossless zlib compression to numeric variables.
- `convert.process_mission(source, output_dir, ...)`: one mission read → convert → write, the
  library form of `process`; the CLI calls it per mission.
- `seagliderOG1 list globals | platform | variables [NAME] | sensors`: the OG1 globals with
  tier and `mission.yaml` home, the `platform:` keys, the OG1 variables with their attributes
  and basestation sources, and the sensor catalogue, read from the converter's own tables.
- `process --report` (and `report:` in `mission.yaml`) writes the HTML conversion page
  `<id>_conversion.html` beside each file.
- `process` writes `<id>_conversion.json` beside each OG1 file: the input files and the dives
  each basestation variable is present and valid in. The conversion page shows it as a *Presence
  across dives* section; `process` prints a one-line summary when the dives disagree.
  `convert.presence_by_dive`, `presence_patterns`, `presence_summary`, `conversion_sidecar`.
- `data/demo_sg005/mission.yaml`: a filled-in example configuration for the bundled sample (writes
  to the gitignored `outputs/`); the demo notebook runs it through `convert.process_mission`.
- Conversion page "The OG1 file" section: the output read by what OG1 requires and names rather
  than by basestation origin — Required by OG1 (present/absent + where each came from), Named by
  OG1, a Candidate-for-OG1 tier the project curates, Carried-through families, and a "same
  quantity, more than once" comparison. `vocabularies.OG1_REQUIRED_VARS` (the upstream checker's
  list) and `vocabularies.OG1_CANDIDATE_VARS` (the project's uplift list) back it.

### Changed

- The readers (`read_mission`, `read_file`, `list_files`, `discover_missions`,
  `repair_files`) accept a `pathlib.Path` as well as a string.
- `vocabularies.VARIABLES_TO_DROP` is empty: the 24 basestation variables it removed (e.g. `density`,
  `theta`, `dissolved_oxygen_sat`, the `*_gsm` flight-model set) are now in the output. `depth` and
  `eng_depth` map to `DEPTH`, which `ctd_depth` holds, and are written as `DEPTH_2` / `DEPTH_3`.
- Conversion page reordered for a first read: a Before → after summary and the Reconciliation
  with a Meaning column first, scalar parameters last and collapsed; Presence and Dimensions
  gain percentage and Samples in columns, and each Variables group states the Valid % baseline
  its dimension sets. `<id>_conversion.json` input records gain each file's dimension lengths
  and global-attribute count (additive; an older conversion record still renders).
- `seagliderOG1 list` prints each registry as an aligned table with a header and a one-line
  summary; bare `seagliderOG1 list` names the registries; `--search TEXT` filters rows.
- Packaged config files and `vocabularies` tables renamed to whole words (package data, no API
  change): `OG1_variable_names.yaml`, `OG1_variable_attributes.yaml`, `OG1_sensor_attributes.yaml`,
  `OG1_global_attributes.yaml`; `DIMENSION_RENAMES`, `VARIABLES_TO_DROP`, `VARIABLES_AS_IS`,
  `ATTRIBUTE_ORDER`.
- Conversion retains basestation variables previously dropped, merged onto a shared time axis with
  `original_name`/`original_dimension` provenance (#117).
- Basestation `comment` is no longer renamed to `history`; `history` is a single conversion
  provenance line (the basestation per-dive processing log is not carried).
- Coverage gate floor raised from 75 to 82 (`main` is at 83%).
- Dependencies in `pyproject.toml` only (`requirements*.txt`/`environment.yml` removed); ruff-family
  config, `ruff format` replaces `black`, CI coverage gate.

### Fixed

- Conversion page: the presence-strips colorbar sits in its own column; it overlapped the strips
  (and warned "Axes that are not compatible with tight_layout").
- The `init` template no longer says `provenance_and_processing.comment` overrides a comment "derived
  from the file's history": none is derived; it overrides a `comment` global the basestation files carry.
- `data/demo_sg005/mission.yaml` names its Operator `University of Washington School of
  Oceanography`, a registry variant, so it carries the EDMO id; as `University of Washington` it
  matched no registry entry.
- The EDMO registry resolves `University of Hamburg` to EDMO 3323 (the current university) rather
  than 1156 (the dissolved Institute of Oceanography); the institute names remain as aliases.
- Conversion page: `contributing_institutions_role` and `_role_vocabulary` are grouped under
  People & institutions (were under Other).
- `date_created` is the conversion time; the basestation files' own `date_created` (sg005:
  2014-03-11) was written instead, because `OG1_global_attributes.yaml` kept it as-is.
- `date_modified` (and so `date_created`) is UTC; it was the converting machine's local time.
- `LATITUDE_GPS`, `LONGITUDE_GPS` and `TIME_GPS` carry `original_dimension: gps_info`;
  `TIME_GPS` keeps its vocabulary `long_name` (all attributes were removed).
- `PHASE`, `PROFILE_NUMBER` and `DIVE_NUMBER` take their attributes from the vocabulary
  (`PHASE` and `PROFILE_NUMBER` had none);
  `PHASE_QC`'s `long_name` was `" quality flag"`.
- Conversion is about 2.5 times faster (sg005, 5 dives: 7.5 s → 2.9 s), output unchanged:
  splitting a dive by dimension, the dtype pass and the scalar parameters rebuilt a dataset once
  per variable.
- The fate figure on the conversion page writes `->`, avoiding a missing-glyph warning.
- A sensor key in the `instrument` global with no entry in `OG1_sensor_names.yaml` is skipped
  with a warning (no `SENSOR_` variable); the conversion failed with `KeyError`.
- `init --from` and the converter read dotted version strings (`base_station_version: "3.0.6"`)
  from newer basestation files instead of failing; `init --from` also accepts one
  `pSSSDDDD*.nc` file.
- `inspect --conversion -o DIR` accepts a directory and writes `<id>_conversion.html` into it
  (was a file path only, failing with `IsADirectoryError`).
- Raw instrument count channels with no units (`*redCount`, `*blueCount`, `*fluorCount`, `*redRef`,
  `*blueRef`) are written with `units: counts`.
- The "dimensions not merged" warning is read from the conversion record and names only
  dimensions whose variables are absent (it listed merged basestation-3 dimensions).
- A unit pair with no conversion warns once, not once per dive.
- A version attribute stored as a string is written as is (`"2.10"` stayed `2.10`, was `2.1`).
- Conversion page: the Before → after verdict counts required OG1 variables as well as globals;
  the Reconciliation Meaning texts name sections instead of numbers (they pointed one section
  off after the reorder); the OG1-file caption names the Orig var / Orig dim columns.
- `inspect --conversion -o DIR/` creates the directory, and a write error exits 1 with a message
  instead of a traceback.
- The `init` template's `id` line no longer says `init --from` proposes an id (it never did);
  null means the derived `<serial>_<start>_<mode>`.
- `config/OG1_variable_attributes.yaml` no longer carries `platform_model_vocabulary` /
  `platform_maker_vocabulary` defaults (never written to files; the maker term named Teledyne Webb
  Research, the Slocum maker). Set both per glider in `mission.yaml`; the sg005 example now does.
- `start_date`, `TRAJECTORY` and `id` are seeded from the earliest measurement time, so they agree
  with `time_coverage_start` regardless of input order.
- A null or wholly-empty global is never written; `date_created` is always the conversion time.
- Scalar parameters no longer carry an empty `original_dimension`; the attribute is omitted when
  there is no source dimension.
- Whitespace stripped from vocabulary `long_name` strings written into output attributes.
- `writers.write` preserves `_FillValue`/`scale_factor`/`add_offset`, does not mutate the caller's
  dataset, and reuses one encoding on the retry path.
- Dtype optimisation runs once post-concat (QC flags stay `int8`); `set_best_dtype` visits
  coordinates and respects an existing `_FillValue`; `find_best_dtype` no longer truncates `*raw`
  floats; the writer and `encode_times_og1` share one canonical time-units constant.
