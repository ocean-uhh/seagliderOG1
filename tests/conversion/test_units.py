"""Units of the OG1 variables: the units view, label corrections, conversions, and the
refusal of units that cannot be resolved.

Data: the sg271 sample and the sg005 demo.
"""

import json
import logging
import pathlib
import warnings

import numpy as np
import pytest
import xarray as xr

from seagliderOG1 import UnitsError, _convert, readers, vocabularies

script_dir = pathlib.Path(__file__).parent.parent.absolute()
parent_dir = script_dir.parents[0]
SG005 = str(parent_dir / "data" / "demo_sg005")
# Every (source spelling, OG1 target units) the bundled samples carry, pinned to the exact
# (canonical, factor) the units view must resolve it to. The conversion path (vocabularies.UNITS)
# resolves through the vendored family tables (reports/_vendored/units_tables.py); pinning the
# factors here means a re-vendor that shifts a base factor fails this test loudly, rather than
# silently moving a converted output value. A new sample spelling not listed fails until its
# expected (canonical, factor) is added with a verified factor.
EXPECTED_SAMPLE_UNITS = {
    ("1e-3", "1e-3"): ("1e-3", 1.0),
    ("Hz", "Hz"): ("Hz", 1.0),
    ("S/m", "mS cm-1"): ("mS cm-1", 10.0),
    ("cm/s", "m s-1"): ("m s-1", 0.01),
    ("dbar", "dbar"): ("dbar", 1.0),
    ("degrees_Celsius", "degree_Celsius"): ("degree_Celsius", 1.0),
    ("g", "g"): ("g", 1.0),
    ("g/kg", "g kg-1"): ("g kg-1", 1.0),
    ("m/s", "m s-1"): ("m s-1", 1.0),
    ("meters", "m"): ("m", 1.0),
    ("meter^-1 steradian^-1", "m-1 sr-1"): ("m-1 sr-1", 1.0),
    ("micrograms/liter", "mg m-3"): ("mg m-3", 1.0),
    ("micromoles/L", "mmol m-3"): ("mmol m-3", 1.0),
    ("s", "seconds"): ("seconds", 1.0),
}


def _convert_dive1(mission_dir: str):
    """Read dive 1 of a mission and convert it to OG1, suppressing warnings."""
    dsets = readers.read_mission(mission_dir, 1, 1)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return _convert.convert(dsets)


@pytest.fixture(scope="module")
def sg271():
    """The sg271 (basestation 3.0.6) sample, dive 1, converted to OG1."""
    return _convert_dive1(str(readers.SAMPLE_DIR))


@pytest.fixture(scope="module")
def sg005():
    """The sg005 (basestation 2.8) sample, dive 1, converted to OG1."""
    return _convert_dive1(SG005)


def _median(ds, name):
    """Return the median of a variable's finite values."""
    values = np.asarray(ds[name].values, dtype="float64").ravel()
    finite = values[np.isfinite(values)]
    return float(np.median(finite))


def _source_target_pairs():
    """Every (source units, OG1 target units, standard_name) a mapped variable carries.

    Read from both bundled samples, so a new basestation spelling that reaches an OG1
    variable fails the test until an alias row with its source is added to vocabularies.UNITS.
    The density mislabel (g/m^3) is excluded: it is the OG1_unit_corrections.yaml label
    correction, applied before resolution, not an alias.
    """
    import warnings

    corrections = set(vocabularies.basestation_unit_corrections)
    pairs = set()
    for mission_dir in (str(readers.SAMPLE_DIR), SG005):
        dsets = readers.read_mission(mission_dir, 1, 1)
        raw = dsets[0]
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            og1 = _convert.convert(dsets)
        for name in og1.data_vars:
            origin = str(og1[name].attrs.get("original_name", ""))
            target = vocabularies.vocab_attrs.get(name, {})
            if origin in ("", name) or "units" not in target:
                continue
            if origin not in raw.variables or origin in corrections:
                continue
            source = raw[origin].attrs.get("units")
            if source:
                pairs.add(
                    (str(source), target["units"], target.get("standard_name") or "")
                )
    return sorted(pairs)


# --- The units view -----------------------------------------------------------------------


def test_units_view_resolves_every_sample_spelling_to_the_pinned_factor():
    """vocabularies.UNITS resolves every sample spelling to the exact pinned (canonical, factor)."""
    from seagliderOG1.reports._vendored import units

    resolved = {}
    for source, target, standard_name in _source_target_pairs():
        resolved[(source, target)] = units.resolve_units(
            source, standard_name, tables=vocabularies.UNITS, canonical=target
        )
    unexpected = sorted(set(resolved) - set(EXPECTED_SAMPLE_UNITS))
    assert unexpected == [], (
        f"sample spellings not pinned in EXPECTED_SAMPLE_UNITS: {unexpected}; "
        "add each with its verified (canonical, factor)."
    )
    for key, got in resolved.items():
        assert got == EXPECTED_SAMPLE_UNITS[key], (
            f"{key} resolved to {got}, expected {EXPECTED_SAMPLE_UNITS[key]} "
            "(a re-vendor may have shifted a family factor)."
        )


# --- Label corrections on real files ------------------------------------------------------


def test_sg271_density_relabelled_to_kg_m3(sg271):
    """sg271 DENSITY and SIGMA_T are kg m-3-magnitude, not 1000x too small."""
    assert 1020 <= _median(sg271, "DENSITY") <= 1035
    assert 20 <= _median(sg271, "SIGMA_T") <= 35
    for name in ("DENSITY", "SIGMA_T"):
        assert sg271[name].attrs["units"] == "kg m-3"
        assert sg271[name].attrs["original_units"] == "g/m^3"
        assert "corrected to 'kg m-3'" in sg271[name].attrs["comment"]


def test_sg271_sigtheta_already_correct_left_unchanged(sg271):
    """sg271 labels SIGTHETA kg/m^3 already; it keeps its anomaly value, no mark."""
    assert 20 <= _median(sg271, "SIGTHETA") <= 35
    assert "original_units" not in sg271["SIGTHETA"].attrs


def test_sg271_gsw_sigma0_not_mapped_to_potdens0(sg271):
    """gsw_sigma0 is the anomaly and passes through; POTDENS0 is the basestation's `density`."""
    assert sg271["POTDENS0"].attrs["original_name"] == "density"
    assert 1020 <= float(np.nanmedian(sg271["POTDENS0"].values)) <= 1030
    assert "gsw_sigma0" in sg271
    assert 20 <= _median(sg271, "gsw_sigma0") <= 35


def test_sg005_sigma_t_relabelled(sg005):
    """sg005 (basestation 2.8) SIGMA_T is corrected from g/m^3 to the anomaly."""
    assert 20 <= _median(sg005, "SIGMA_T") <= 35
    assert sg005["SIGMA_T"].attrs["units"] == "kg m-3"
    assert sg005["SIGMA_T"].attrs["original_units"] == "g/m^3"


def test_sg005_sigma_theta_full_density_offset(sg005):
    """sg005 stores sigma_theta as full density (~1027): 1000 kg m-3 is subtracted, and the
    comment and the conversion_units entry say so."""
    assert 20 <= _median(sg005, "SIGTHETA") <= 35
    attrs = sg005["SIGTHETA"].attrs
    assert attrs["units"] == "kg m-3"
    assert attrs["original_units"] == "g/m^3"
    assert "1000 kg m-3 subtracted" in attrs["comment"]
    ledger = json.loads(sg005.attrs["conversion_units"])
    assert ledger["SIGTHETA"] == ["kg m-3", "kg m-3", 1, -1000]


def test_sg271_sigma_theta_not_offset(sg271):
    """sg271 sigma_theta is already the anomaly: nothing is subtracted."""
    ledger = json.loads(sg271.attrs.get("conversion_units", "{}"))
    assert "SIGTHETA" not in ledger


def test_basestation_density_relabelled(sg271):
    """`density`, written as POTDENS0, gets the same label fix; its value is unchanged."""
    assert sg271["POTDENS0"].attrs["units"] == "kg m-3"
    assert sg271["POTDENS0"].attrs["original_units"] == "g/m^3"
    assert 1020 <= _median(sg271, "POTDENS0") <= 1035


def test_no_density_family_left_mislabelled(sg271, sg005):
    """No variable ships labelled g/m^3 after conversion, mapped or passed through."""
    for ds in (sg271, sg005):
        mislabelled = [
            name
            for name in ds.data_vars
            if str(ds[name].attrs.get("units", "")).replace(" ", "")
            in ("g/m^3", "gm-3")
        ]
        assert mislabelled == []


def test_delta_time_s_keeps_seconds(sg271):
    """DELTA_TIME_S is a numeric duration; it keeps `seconds`, not stripped as a time coord.

    Its name contains "time", but it is float64, not a CF datetime variable, so
    encode_times_og1 must not drop its unit attribute.
    """
    assert sg271["DELTA_TIME_S"].attrs.get("units") == "seconds"
    assert np.issubdtype(sg271["DELTA_TIME_S"].dtype, np.floating)
    assert sg271["TIME"].attrs["units"] == "seconds since 1970-01-01T00:00:00Z"
    assert "units" not in sg271["TIME_GPS"].attrs


# --- Mission unit corrections -------------------------------------------------------------


def test_mission_unit_correction_applies(sg271):
    """A mission `unit_corrections:` entry reaches the resolver and relabels a mapped variable.

    sg271 labels `temperature` `degrees_Celsius`; the converter relabels it to the OG1
    `degree_Celsius` as a factor-1 rewrite that records no `original_units`. A mission
    correction naming the same label records `original_units` and a correction comment, so
    its presence shows the mission block was consulted. The default conversion does not.
    """
    assert "original_units" not in sg271["TEMP"].attrs
    dsets = readers.read_mission(str(readers.SAMPLE_DIR), 1, 1)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        over = _convert.convert(
            dsets,
            unit_corrections={
                "temperature": {"from": "degrees_Celsius", "to": "degree_Celsius"}
            },
        )
    assert over["TEMP"].attrs["units"] == "degree_Celsius"
    assert over["TEMP"].attrs["original_units"] == "degrees_Celsius"
    assert "corrected to 'degree_Celsius'" in over["TEMP"].attrs["comment"]


def test_mission_from_null_on_passthrough_variable_adopts_label(sg271):
    """A `from: null` correction on an unmapped, unlabelled variable adopts the label, not None.

    The pass-through branch must set `original_units` to an empty string (never Python None,
    which is not a valid netCDF attribute and would fail the writer), matching the mapped path.
    """
    dsets = readers.read_mission(str(readers.SAMPLE_DIR), 1, 1)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        over = _convert.convert(
            dsets, unit_corrections={"eng_rec": {"from": None, "to": "count"}}
        )
    assert over["eng_rec"].attrs["units"] == "count"
    assert over["eng_rec"].attrs["original_units"] == ""
    assert over["eng_rec"].attrs["original_units"] is not None


# --- Refusals and warnings ----------------------------------------------------------------


def test_uncorrected_mislabel_is_refused(monkeypatch):
    """A g/m^3 density var absent from the corrections table is refused, not shipped a factor off."""
    monkeypatch.setattr(vocabularies, "basestation_unit_corrections", {})
    dsets = readers.read_mission(str(readers.SAMPLE_DIR), 1, 1)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with pytest.raises(UnitsError) as excinfo:
            _convert.convert(dsets)
    message = str(excinfo.value)
    assert "g/m^3" in message
    assert "not a recognised spelling" in message


def test_correction_is_logged_once(monkeypatch, caplog):
    """The label correction is logged, so it is never silent."""
    # The dedup set is session-wide; reset it so this conversion logs afresh.
    monkeypatch.setattr(_convert, "_UNIT_CORRECTED", set())
    with caplog.at_level(logging.WARNING, logger="seagliderOG1._convert"):
        _convert_dive1(str(readers.SAMPLE_DIR))
    messages = [record.getMessage() for record in caplog.records]
    assert any("set to 'kg m-3' by a correction" in message for message in messages)


def test_scalar_label_correction_skips_a_different_label():
    """A scalar whose label is not the correction's ``from`` keeps its units."""
    variable = xr.DataArray(
        1.0, attrs={"original_name": "sg_cal_volmax", "units": "cm3"}
    )
    _convert._correct_scalar_label(
        variable, {"sg_cal_volmax": {"from": "m^3", "to": "cm3"}}
    )
    assert variable.attrs["units"] == "cm3"
    assert "original_units" not in variable.attrs


def test_scalar_label_correction_labels_an_unlabelled_scalar():
    """A ``from: null`` correction labels a scalar that has no units, as on a dive variable."""
    variable = xr.DataArray(1.0, attrs={"original_name": "sg_cal_example"})
    _convert._correct_scalar_label(
        variable, {"sg_cal_example": {"from": None, "to": "cm3"}}
    )
    assert variable.attrs["units"] == "cm3"
    assert variable.attrs["original_units"] == ""
