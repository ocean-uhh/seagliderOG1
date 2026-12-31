"""Convert Seaglider basestation files to OG1 format.

This module provides the core functionality for converting Seaglider basestation
NetCDF files into OG1 (Ocean Gliders 1) format. It handles data processing,
variable renaming, attribute assignments, and dataset standardization.
"""

import errno
import json
import logging
import os
import pathlib
import warnings
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Literal

import numpy as np
import pandas as pd
import xarray as xr
from tqdm import tqdm

from seagliderOG1 import (
    __version__,
    _pipeline,
    contributors,
    readers,
    tools,
    vocabularies,
    writers,
)
from seagliderOG1 import mission as _config
from seagliderOG1.exceptions import MetadataError, MissionError, UnitsError
from seagliderOG1.reports._vendored import units as _vendored_units

__all__ = [
    "convert",
    "drop_variables",
    "keep_variables",
    "name_mapping",
    "og1_file_variables",
    "process",
    "process_missions",
    "recorded_file",
]

_log = logging.getLogger(__name__)

# Units corrections are logged once per variable per session: the vocabulary is
# applied per dive (see apply_og1_vocabulary), so the same correction recurs.
_UNIT_CORRECTED: set[str] = set()
_UNIT_RANGE: set[str] = set()
_UNIT_CONVERTED: set[str] = set()
_UNIT_ADOPTED: set[str] = set()


def _warn_once(seen: set[str], key: str, message: str, *args: object) -> None:
    """Log a warning the first time ``key`` is seen, suppressing later repeats.

    Parameters
    ----------
    seen : set of str
        Keys already warned about this session; ``key`` is added when new.
    key : str
        The deduplication key (a variable name).
    message : str
        A ``logging``-style format string.
    *args : object
        Arguments interpolated into ``message``.

    """
    if key not in seen:
        seen.add(key)
        _log.warning(message, *args)


def _append_comment(existing: str | None, sentence: str) -> str:
    """Append ``sentence`` to an existing comment, else return it alone.

    Parameters
    ----------
    existing : str or None
        The comment already on the variable, if any.
    sentence : str
        The sentence to append.

    Returns
    -------
    str
        The combined comment.

    """
    existing = (existing or "").strip()
    return f"{existing} {sentence}".strip() if existing else sentence


def _variable_median(var: xr.DataArray) -> float | None:
    """Return the median of a variable's finite values, or None when there are none."""
    values = np.asarray(var.values, dtype="float64").ravel()
    finite = values[np.isfinite(values)]
    return float(np.median(finite)) if finite.size else None


def _warn_if_out_of_range(
    dsa: xr.Dataset, output_name: str, og1_attributes: dict
) -> None:
    """Warn once when a variable's median is outside its OG1 valid range (not a refusal)."""
    vmin, vmax = og1_attributes.get("valid_min"), og1_attributes.get("valid_max")
    if vmin is None or vmax is None:
        return
    med = _variable_median(dsa[output_name])
    if _holds_full_density(og1_attributes, med):
        return  # corrected next, by _sigma_from_full_density
    if med is not None and not vmin <= med <= vmax:
        _warn_once(
            _UNIT_RANGE,
            output_name,
            "%s median %.4g is outside the valid range [%s, %s]; left as-is",
            output_name,
            med,
            vmin,
            vmax,
        )


def _refuse_if_factor_off_range(
    output_name: str,
    dsa: xr.Dataset,
    og1_attributes: dict,
    source_units: str,
    target_unit: str,
    factor: float,
) -> None:
    """Refuse a conversion that moved the median out of range (undoing it lands back in).

    A value a unit conversion moved outside the OG1 ``valid_min``/``valid_max``, where dividing by
    the applied factor lands it back inside, means the source label is wrong -- raise ``UnitsError``
    rather than ship a file off by a unit factor. Out of range for any other reason only warns.
    """
    vmin, vmax = og1_attributes.get("valid_min"), og1_attributes.get("valid_max")
    if vmin is None or vmax is None:
        return
    med = _variable_median(dsa[output_name])
    if med is None or vmin <= med <= vmax:
        return
    if factor and vmin <= med / factor <= vmax:
        msg = (
            f"{output_name}: converting {source_units!r} to {target_unit!r} "
            f"(factor {factor:g}) gives a median {med:.4g} outside the valid range "
            f"[{vmin}, {vmax}]; the basestation units label is likely wrong. Correct it "
            "with unit_corrections: in the mission config, or add the spelling to "
            "vocabularies.UNITS."
        )
        raise UnitsError(msg)
    _warn_once(
        _UNIT_RANGE,
        output_name,
        "%s median %.4g is outside the valid range [%s, %s] after a units conversion; "
        "left as-is",
        output_name,
        med,
        vmin,
        vmax,
    )


def _canonical_passthrough_units(
    dsa: xr.Dataset, output_name: str, ledger: dict[str, list]
) -> None:
    """Write a passed-through variable's units in the canonical spelling, when it is known.

    A variable with no OG1 name keeps its basestation name, values and attributes, but its
    units are put in the same canonical spelling the mapped variables use, so downstream code
    reads one spelling per unit: a spelling :data:`seagliderOG1.vocabularies.UNITS` relates to a
    canonical one with factor 1 is relabelled (``g/kg`` -> ``g kg-1``); one with another
    factor is converted the way a mapped variable is (values multiplied, ``original_units``
    and a ``comment`` recorded, a ``conversion_units`` ledger entry). A per-dive scalar stored
    as a string of per-dive values is relabelled only; one that would need its values
    converted keeps its units as written. A spelling the table does not know, a variable
    without units, and time variables are left as written.

    Parameters
    ----------
    dsa : xarray.Dataset
        The output dataset; the variable's values and attributes are changed in place.
    output_name : str
        The variable's name (its basestation name).
    ledger : dict
        The ``conversion_units`` accumulator (see :func:`_to_canonical_units`).

    """
    variable = dsa[output_name]
    units = variable.attrs.get("units")
    numeric = variable.dtype.kind in "iuf"
    # A per-dive scalar of a multi-dive file is one string of per-dive values: its spelling
    # can be relabelled, its values cannot be converted.
    per_dive_string = variable.ndim == 0 and variable.dtype.kind in "USO"
    if not isinstance(units, str) or not units or not (numeric or per_dive_string):
        return
    try:
        canonical, factor = _vendored_units.resolve_units(
            units, tables=vocabularies.UNITS
        )
    except _vendored_units.UnitsError:
        return
    if (canonical == units and factor == 1) or (factor != 1 and not numeric):
        return
    attributes = dict(variable.attrs)
    attributes["units"] = canonical
    if factor != 1:
        dsa[output_name].data = variable.values * factor
        dsa[output_name].encoding = {}
        attributes.setdefault("original_units", units)
        attributes["comment"] = _append_comment(
            attributes.get("comment"), f"converted from {units} (x{factor:g})"
        )
        ledger[output_name] = [units, canonical, factor]
        _warn_once(
            _UNIT_CONVERTED,
            output_name,
            "%s: %s -> %s x%g",
            output_name,
            units,
            canonical,
            factor,
        )
    dsa[output_name].attrs = attributes


def _to_canonical_units(
    ds: xr.Dataset,
    original_name: str,
    output_name: str,
    dsa: xr.Dataset,
    attributes: dict,
    og1_attributes: dict,
    corrections: Mapping[str, Mapping[str, object]],
    ledger: dict,
) -> None:
    """Resolve a mapped variable's units to the OG1 canonical spelling, recording provenance.

    The order is: a label correction (``corrections``, keyed by basestation name to
    ``{from, to}``, guarded by the label as written; a ``from: null`` row applies to an
    unlabelled source), then resolution against :data:`seagliderOG1.vocabularies.UNITS` to the OG1
    target spelling. A factor of 1 relabels; a factor other than 1 multiplies the values and records
    ``original_units`` + a ``comment`` + a ``conversion_units`` ledger entry on the dataset. An
    unresolvable spelling raises :class:`~seagliderOG1.exceptions.UnitsError`. A source with no
    units adopts the OG1 label, either declared via a ``from: null`` correction (silent) or
    undeclared (adopted with a warning). A value outside the OG1 ``valid_min``/``valid_max`` is
    flagged on every path (adopt, relabel, convert), never silently changed. A genuinely unitless
    variable (no source and no OG1 units) is left untouched.

    Parameters
    ----------
    ds : xarray.Dataset
        The source dataset (read for the basestation units).
    original_name : str
        The basestation variable name.
    output_name : str
        The OG1 variable name.
    dsa : xarray.Dataset
        The output dataset (its variable's values are converted in place).
    attributes : dict
        The output variable's attributes being built (mutated).
    og1_attributes : dict
        The OG1 vocabulary attributes (``units``, ``standard_name``, ``valid_min``/``valid_max``).
    corrections : Mapping
        Effective label corrections (package overlaid by mission).
    ledger : dict
        Accumulator for the ``conversion_units`` record, mutated in place: a converted
        variable adds ``output_name -> [source_units, canonical, factor]``. The caller
        serialises it to ``dsa.attrs`` once after the variable loop.

    """
    raw_units = ds[original_name].attrs.get("units")
    target_unit = og1_attributes.get("units")
    standard_name = og1_attributes.get("standard_name")

    correction = corrections.get(original_name)
    source_units = raw_units
    if correction is not None:
        want = correction.get("from")
        if (want is None and raw_units in (None, "")) or (
            want is not None and raw_units == want
        ):
            source_units = correction["to"]
            attributes["original_units"] = "" if raw_units in (None, "") else raw_units
            note = (
                "units from the OG1 vocabulary; the basestation file carried none"
                if raw_units in (None, "")
                else f"units label {raw_units!r} in the basestation file corrected "
                f"to {correction['to']!r}"
            )
            attributes["comment"] = _append_comment(attributes.get("comment"), note)
            _warn_once(
                _UNIT_CORRECTED,
                output_name,
                "units on %r set to %r by a correction (label as written: %r)",
                output_name,
                correction["to"],
                raw_units,
            )

    if source_units in (None, ""):
        if target_unit is None:
            return
        attributes["original_units"] = ""
        attributes["comment"] = _append_comment(
            attributes.get("comment"),
            "units from the OG1 vocabulary; the basestation file carried none",
        )
        _warn_once(
            _UNIT_ADOPTED,
            output_name,
            "%s carried no units in the basestation file; adopted the OG1 label %r",
            output_name,
            target_unit,
        )
        _warn_if_out_of_range(dsa, output_name, og1_attributes)
        return

    if target_unit is None:
        attributes["units"] = source_units
        return

    try:
        canonical, factor = _vendored_units.resolve_units(
            source_units,
            standard_name,
            tables=vocabularies.UNITS,
            canonical=target_unit,
        )
    except _vendored_units.UnitsError as exc:
        msg = (
            f"{output_name}: units {source_units!r} is not a recognised spelling of "
            f"{target_unit!r}. Add the spelling to vocabularies.UNITS with its source, "
            "or correct the label with unit_corrections: in the mission config."
        )
        raise UnitsError(msg) from exc

    attributes["units"] = canonical
    if factor == 1:
        # A pure spelling rewrite leaves the values untouched, but a value outside the OG1
        # range is still flagged (consistent with the adopt and convert paths), never changed.
        _warn_if_out_of_range(dsa, output_name, og1_attributes)
        return
    dsa[output_name].data = dsa[output_name].values * factor
    dsa[output_name].encoding = {}
    attributes.setdefault("original_units", source_units)
    attributes["comment"] = _append_comment(
        attributes.get("comment"), f"converted from {source_units} (x{factor:g})"
    )
    ledger[output_name] = [source_units, canonical, factor]
    _warn_once(
        _UNIT_CONVERTED,
        output_name,
        "%s: %s -> %s x%g",
        output_name,
        source_units,
        canonical,
        factor,
    )
    _refuse_if_factor_off_range(
        output_name, dsa, og1_attributes, source_units, target_unit, factor
    )


def _mission_records(
    processed: Sequence[xr.Dataset], inputs: Sequence[xr.Dataset]
) -> dict:
    """Join the per-dive records that the concat would keep for the first dive only.

    Each converted dive carries its own ``conversion_units`` ledger and its own ``TIME``
    records of shifted and dropped timestamps; ``xarray.concat`` keeps the first dive's.
    This joins them over every dive.

    Parameters
    ----------
    processed : sequence of xarray.Dataset
        The converted dives, in the order of ``inputs``.
    inputs : sequence of xarray.Dataset
        The basestation dives they came from (for ``dive_number``).

    Returns
    -------
    dict
        ``conversion_units`` (the ledger over every dive; a variable converted in any dive
        is listed) and ``TIME`` (attributes for the joined ``TIME``:
        ``duplicate_timestamp_adjustments`` with one block per dive that had any, and
        ``exact_duplicate_records_dropped`` as JSON ``{dive: count}`` for dives with drops).

    """
    units: dict[str, list] = {}
    adjustments = []
    dropped = {}
    for ds, source in zip(processed, inputs, strict=True):
        dive = int(source.attrs["dive_number"])
        for name, entry in json.loads(ds.attrs.get("conversion_units", "{}")).items():
            units.setdefault(name, entry)
        time_attrs = ds["TIME"].attrs
        text = time_attrs.get("duplicate_timestamp_adjustments", "")
        if text and not text.startswith("No duplicate"):
            adjustments.append(f"Dive {dive}:\n{text}")
        count = int(time_attrs.get("exact_duplicate_records_dropped", 0))
        if count:
            dropped[str(dive)] = count
    return {
        "conversion_units": units,
        "TIME": {
            "duplicate_timestamp_adjustments": "\n\n".join(adjustments)
            if adjustments
            else "No duplicate time values were found.",
            "exact_duplicate_records_dropped": json.dumps(dropped),
        },
    }


#: Basestation variables dropped when they equal another in the same dive, and the one kept
#: (sg271 writes the Legato pressure twice; Eleanor, 2026-11-13: keep one, record it).
_IDENTICAL_COPIES = {"legato_pressure": "ctd_pressure"}


def _is_identical_copy(ds: xr.Dataset, copy: str, kept: str) -> bool:
    """Return True when ``copy`` and ``kept`` are both in ``ds`` and hold the same values.

    Parameters
    ----------
    ds : xarray.Dataset
        One basestation dive.
    copy : str
        The variable that would be dropped.
    kept : str
        The variable that is kept.

    Returns
    -------
    bool
        True when both exist with the same shape and equal values (NaN equal to NaN). The
        dimension names may differ (sg271: ``legato_data_point`` and ``ctd_data_point``).

    """
    if copy not in ds.variables or kept not in ds.variables:
        return False
    copy_values, kept_values = ds[copy], ds[kept]
    return copy_values.shape == kept_values.shape and bool(
        np.array_equal(
            copy_values.values,
            kept_values.values,
            equal_nan=copy_values.dtype.kind == "f",
        )
    )


def _apply_label_correction(
    attrs: dict, correction: Mapping[str, object], raw_units: object
) -> bool:
    """Apply one units label correction to ``attrs`` when the label is its ``from``.

    A correction with ``from: null`` applies to an unlabelled source and records an empty
    ``original_units``; any other applies only when the label is exactly ``from`` and
    records that label. The new label goes to ``units`` and the reason to ``comment``.

    Parameters
    ----------
    attrs : dict
        The output variable's attributes, changed in place.
    correction : Mapping
        One correction, ``{from, to}``.
    raw_units : object
        The units label in the basestation file (None or "" when there is none).

    Returns
    -------
    bool
        True when the correction was applied.

    """
    want = correction.get("from")
    unlabelled = raw_units in (None, "")
    if not ((want is None and unlabelled) or (want is not None and raw_units == want)):
        return False
    # Never write None as an attribute.
    if unlabelled:
        attrs["original_units"] = ""
        note = "units from the mission config; the basestation file carried none"
    else:
        attrs["original_units"] = raw_units
        note = f"units label {raw_units!r} in the basestation file corrected to {correction['to']!r}"
    attrs["units"] = correction["to"]
    attrs["comment"] = _append_comment(attrs.get("comment"), note)
    return True


def _correct_scalar_label(
    variable: xr.DataArray, corrections: Mapping[str, Mapping[str, object]]
) -> None:
    """Apply a units label correction to a scalar added after the concat.

    The per-dive step corrects the variables it reaches; the scalars (``sg_cal_*``,
    ``log_*``) are added after the concat, so their corrections are applied here by the
    same :func:`_apply_label_correction`. A variable already corrected (it carries
    ``original_units``) is left alone.

    Parameters
    ----------
    variable : xarray.DataArray
        A variable of the joined dataset; its attributes are changed in place.
    corrections : Mapping
        Effective label corrections, keyed by basestation name to ``{from, to}``.

    """
    attrs = variable.attrs
    correction = corrections.get(str(attrs.get("original_name", "")))
    if variable.ndim != 0 or correction is None or "original_units" in attrs:
        return
    _apply_label_correction(attrs, correction, attrs.get("units"))


#: QC variables that cover several variables, and the variables each covers.
_SHARED_QC = {
    "DAVG_CURR_QC": (
        "DAVG_CURR_EAST",
        "DAVG_CURR_NORTH",
        "EAST_DISPLACEMENT",
        "NORTH_DISPLACEMENT",
    ),
}

#: Median above which a sigma variable holds full density, not the anomaly (kg m-3).
SIGMA_FULL_DENSITY_MEDIAN_KG_M3 = 900.0


def _holds_full_density(og1_attributes: dict, median: float | None) -> bool:
    """Return True for a sigma variable whose median is that of full density.

    Parameters
    ----------
    og1_attributes : dict
        The OG1 vocabulary attributes; a sigma variable's ``standard_name`` starts
        ``sea_water_sigma``.
    median : float or None
        The variable's median, or None when it has no finite values.

    Returns
    -------
    bool
        True when the median is above :data:`SIGMA_FULL_DENSITY_MEDIAN_KG_M3`.

    """
    sigma = str(og1_attributes.get("standard_name", "")).startswith("sea_water_sigma")
    return sigma and median is not None and median > SIGMA_FULL_DENSITY_MEDIAN_KG_M3


def _sigma_from_full_density(
    dsa: xr.Dataset,
    output_name: str,
    attributes: dict,
    og1_attributes: dict,
    ledger: dict,
) -> None:
    """Subtract 1000 kg m-3 from a sigma variable that holds full density, and record it.

    Basestation 2.8 writes ``sigma_theta`` as full density (median about 1027) under the
    sigma-theta ``standard_name``. A sigma variable (OG1 ``standard_name`` starting
    ``sea_water_sigma``) whose median is above :data:`SIGMA_FULL_DENSITY_MEDIAN_KG_M3` has
    1000 kg m-3 subtracted; the variable's ``comment`` and the ``conversion_units`` entry
    ``[units, units, 1, -1000]`` say so.

    Parameters
    ----------
    dsa : xarray.Dataset
        The output dataset (its variable's values are changed in place).
    output_name : str
        The OG1 variable name.
    attributes : dict
        The output variable's attributes being built (mutated).
    og1_attributes : dict
        The OG1 vocabulary attributes (``standard_name``, ``units``).
    ledger : dict
        The ``conversion_units`` accumulator (see :func:`_to_canonical_units`).

    """
    median = _variable_median(dsa[output_name])
    if not _holds_full_density(og1_attributes, median):
        return
    dsa[output_name].data = dsa[output_name].values - 1000.0
    dsa[output_name].encoding = {}
    units = attributes.get("units", "kg m-3")
    attributes["comment"] = _append_comment(
        attributes.get("comment"),
        "the basestation file held full density; 1000 kg m-3 subtracted",
    )
    ledger[output_name] = [units, units, 1, -1000]
    _warn_once(
        _UNIT_CONVERTED,
        output_name,
        "%s held full density (median %.6g); 1000 kg m-3 subtracted",
        output_name,
        median,
    )


# Global attributes the converter derives from the data; the mission config may
# not set these through global_attributes (a collision is an error). ``id`` is not
# here: it is derived by default but may be overridden via the identity_and_discovery: section.
# Transient per-variable attribute a derived-variable creation site stamps with the JSON
# list of basestation variables its data came from; read and removed when the
# conversion_derived_variables map is built, so it never reaches the file. Defined in
# _pipeline (which also stamps the TIME axis) and aliased here for the local creation sites.
_DERIVED_SOURCES_ATTR = _pipeline.DERIVED_SOURCES_ATTR

# The globals the converter computes; the mission config may not set them. One list in
# vocabularies, read here and by validate.
_DERIVED_GLOBALS = vocabularies.DERIVED_GLOBALS

# String platform fields, resolved in order config -> file -> "UNK", derived from
# the one platform table in vocabularies (serial raises when absent, numeric fields
# are omitted; only the string ones take the "UNK" fallback).
_PLATFORM_STRING_FIELDS = tuple(
    field
    for field, spec in vocabularies.PLATFORM_FIELDS.items()
    if spec.kind == "string"
)

# Config-only platform variables written only when the user supplies them (null is
# omitted, never "UNK"). Each entry is (long_name, vocabulary-attribute-name or None,
# default vocabulary URL or None), transcribed from the OG1 manual's platform-variable
# table (OG1.0, v1.0.0). PLATFORM_MAKER's own vocabulary attribute is handled with
# platform_model_vocabulary, not here.
_VOCAB_BASE = (
    "https://github.com/OceanGlidersCommunity/OG-format-user-manual/blob/main/"
    "vocabularyCollection"
)
OPTIONAL_PLATFORM_VARS: dict[str, tuple[str, str | None, str | None]] = {
    "PLATFORM_NAME": ("Local or nickname of the glider", None, None),
    "TELECOM_TYPE": (
        "types of telecommunication systems used by the glider, multiple telecom "
        "type are separated by a comma",
        "telecom_type_vocabulary",
        f"{_VOCAB_BASE}/telecom_type.md",
    ),
    "TRACKING_SYSTEM": (
        "type of tracking systems used by the glider, multiple tracking system are "
        "separated by a comma",
        "tracking_system_vocabulary",
        f"{_VOCAB_BASE}/tracking_system.md",
    ),
    "BATTERY_TYPE": (
        "type of the battery",
        "battery_type_vocabulary",
        f"{_VOCAB_BASE}/battery_type.md",
    ),
    "BATTERY_PACK": ("battery packaging", None, None),
}


def _is_empty(value: object) -> bool:
    """Return True for a missing or placeholder value.

    Delegates to :func:`seagliderOG1.vocabularies.is_placeholder`, the one definition
    the converter and the validator share, so platform fields, deployment globals and
    the escape-hatch globals cannot leak a placeholder that another path would drop.

    Parameters
    ----------
    value : object
        The value to test.

    Returns
    -------
    bool
        True when the value counts as unset.

    """
    return vocabularies.is_placeholder(value)


def _resolve_platform(
    first_ds: xr.Dataset, platform: dict[str, object] | None
) -> dict[str, object]:
    """Resolve OG1 platform fields from the config and the first basestation file.

    Config values override file-derived ones. ``PLATFORM_SERIAL_NUMBER`` is the
    mission identity (it names the output file and OG1 id): if neither the config
    nor the file supplies it, raise. String fields fall back to ``"UNK"`` with a
    warning; the numeric ``PLATFORM_DEPTH_RATING`` is omitted when absent rather
    than written as a string.

    Parameters
    ----------
    first_ds : xarray.Dataset
        The first basestation dataset, read for ``platform_id`` and
        ``wmo_identifier``.
    platform : dict of str to object or None
        The mission config's ``platform`` block; values override the file.

    Returns
    -------
    dict of str to object
        Resolved platform fields to write. ``PLATFORM_DEPTH_RATING`` and
        ``platform_model_vocabulary`` are present only when supplied.

    Raises
    ------
    ValueError
        If ``PLATFORM_SERIAL_NUMBER`` cannot be determined.

    """
    platform = platform or {}
    file_values = vocabularies.platform_from_file(first_ds.attrs)

    def config_or(field: str) -> object | None:
        value = platform.get(field)
        if _is_empty(value):
            value = file_values.get(field)
        return None if _is_empty(value) else value

    serial = config_or("PLATFORM_SERIAL_NUMBER")
    if serial is None:
        msg = (
            "PLATFORM_SERIAL_NUMBER could not be determined: the basestation file "
            "has no platform_id and the mission config does not set "
            "platform.PLATFORM_SERIAL_NUMBER. It names the output file and OG1 id, "
            "so set it in the config (a serial number or a local nickname per OG1)."
        )
        raise ValueError(msg)

    resolved: dict[str, object] = {"PLATFORM_SERIAL_NUMBER": serial}

    for field in _PLATFORM_STRING_FIELDS:
        value = config_or(field)
        if value is None:
            from_file = vocabularies.PLATFORM_FIELDS[field].source is not None
            warnings.warn(
                f"{field} not set in the mission config (platform.{field})"
                + (" or the basestation file" if from_file else "")
                + "; writing 'UNK'.",
                stacklevel=3,
            )
            value = "UNK"
        resolved[field] = value

    depth = platform.get("PLATFORM_DEPTH_RATING")
    if not _is_empty(depth):
        resolved["PLATFORM_DEPTH_RATING"] = depth
    else:
        warnings.warn(
            "PLATFORM_DEPTH_RATING not set in the mission config "
            "(platform.PLATFORM_DEPTH_RATING); it is numeric, so the variable is "
            "omitted rather than written as 'UNK'.",
            stacklevel=3,
        )

    for field in ("platform_model_vocabulary", "platform_maker_vocabulary"):
        vocab = platform.get(field)
        if not _is_empty(vocab):
            resolved[field] = vocab

    # Optional platform variables: written only when the user supplies them.
    for field in OPTIONAL_PLATFORM_VARS:
        value = platform.get(field)
        if not _is_empty(value):
            resolved[field] = value

    return resolved


# OG1-mandatory variables that keep_variables must never drop (plus the PLATFORM_*,
# SENSOR_* and DEPLOYMENT_* families, matched by prefix below).
_MANDATORY_OG1_VARS = frozenset(
    {
        "TIME",
        "LATITUDE",
        "LONGITUDE",
        "DEPTH",
        "TRAJECTORY",
        "WMO_IDENTIFIER",
        "PROFILE_NUMBER",
        "PROFILE_DIRECTION",
        "SEGMENT_NUMBER",
        "PHASE",
        "PHASE_QC",
        "dive_number",
    }
)
_MANDATORY_OG1_PREFIXES = ("PLATFORM_", "SENSOR_", "DEPLOYMENT_")


def keep_variables(ds: xr.Dataset, names: list[str]) -> xr.Dataset:
    """Subset the dataset to a science-variable allow-list, keeping OG1 essentials.

    The requested ``names`` are retained, plus every OG1-mandatory variable
    and the ``_QC`` companion of every kept variable. Dropped science variables are
    warned. Coordinates are retained by xarray.

    Parameters
    ----------
    ds : xarray.Dataset
        The converted OG1 dataset.
    names : list of str
        Science variables the user asked to keep.

    Returns
    -------
    xarray.Dataset
        The subset dataset; every OG1-mandatory variable present in ``ds`` survives.

    """
    requested = set(names)
    kept = set()
    for name in ds.data_vars:
        mandatory = name in _MANDATORY_OG1_VARS or name.startswith(
            _MANDATORY_OG1_PREFIXES
        )
        qc_parent = name[:-3] if name.endswith("_QC") else None
        if (
            name in requested
            or mandatory
            or (qc_parent is not None and qc_parent in requested)
        ):
            kept.add(name)
    dropped = sorted(name for name in ds.data_vars if name not in kept)
    result = ds[sorted(kept)]
    if dropped:
        warnings.warn(
            f"keep_variables dropped science variables: {dropped}", stacklevel=2
        )
        # Record what went, so the file says what the warning said. A second call
        # adds to the list rather than replacing it.
        previous = json.loads(result.attrs.get("conversion_dropped_variables", "[]"))
        result.attrs["conversion_dropped_variables"] = json.dumps(
            sorted(set(previous) | set(dropped))
        )
        # Keep the source ledger complete: the dropped-variables global is one the
        # converter wrote, so categorise it as derived for a subset file too.
        writers.record_attribute_sources(
            result.attrs, ["conversion_dropped_variables"], "derived"
        )
    return result


def og1_file_variables(ds: xr.Dataset) -> list[str]:
    """List the variables of a converted dataset that the OG1 file holds.

    The rule and its two lists are in ``config/OG1_file_variables.yaml``: a variable
    with a vocabulary link that is not excluded, an included variable, an OG1-mandatory
    variable (``_MANDATORY_OG1_VARS`` and ``_MANDATORY_OG1_PREFIXES``), or the ``_QC``
    flag of any of those or a flag one names in ``ancillary_variables``. The full file
    holds every variable.

    Parameters
    ----------
    ds : xarray.Dataset
        The converted dataset, as :func:`convert` returns it.

    Returns
    -------
    list of str
        Names of the data variables for the OG1 file, sorted; coordinates are not
        listed (xarray keeps those the variables use).

    """
    exclude = set(vocabularies.OG1_FILE_VARIABLES["exclude"])
    include = set(vocabularies.OG1_FILE_VARIABLES["include"])
    kept = {
        name
        for name in ds.data_vars
        if (ds[name].attrs.get("vocabulary") and name not in exclude)
        or name in include
        or name in _MANDATORY_OG1_VARS
        or name.startswith(_MANDATORY_OG1_PREFIXES)
    }
    kept |= {
        name for name in ds.data_vars if name.endswith("_QC") and name[:-3] in kept
    }
    # A flag shared by several variables (DAVG_CURR_QC) is named by them, not by its stem.
    kept |= {
        flag
        for name in list(kept)
        for flag in str(ds[name].attrs.get("ancillary_variables", "")).split()
        if flag in ds.data_vars
    }
    return sorted(kept)


# process_mission takes a keep_variables= argument, which shadows the function inside it.
_keep_variables = keep_variables


def drop_variables(ds: xr.Dataset, names: list[str]) -> xr.Dataset:
    """Remove named variables from the converted dataset, keeping OG1 essentials.

    Each requested name is matched against a variable's OG1 name and its
    basestation name (``original_name``); the variable and its ``_QC`` companion
    are removed. An OG1-mandatory variable is never dropped (a request to drop one
    is warned and ignored). Dropped OG1 names are recorded in
    ``conversion_dropped_variables``; a second call adds to that list.

    Parameters
    ----------
    ds : xarray.Dataset
        The converted OG1 dataset.
    names : list of str
        Variables the user asked to drop, by OG1 or basestation name.

    Returns
    -------
    xarray.Dataset
        The dataset without the dropped variables.

    """
    requested = set(names)
    to_drop = set()
    protected = set()
    for name in ds.data_vars:
        original = str(ds[name].attrs.get("original_name", ""))
        if name not in requested and not (original and original in requested):
            continue
        if name in _MANDATORY_OG1_VARS or name.startswith(_MANDATORY_OG1_PREFIXES):
            protected.add(name)
        else:
            to_drop.add(name)
    # Drop the _QC companion of any dropped variable too.
    to_drop |= {
        name for name in ds.data_vars if name.endswith("_QC") and name[:-3] in to_drop
    }
    if protected:
        warnings.warn(
            f"drop_variables kept OG1-mandatory variables requested for drop: "
            f"{sorted(protected)}",
            stacklevel=2,
        )
    if not to_drop:
        return ds
    result = ds.drop_vars(sorted(to_drop))
    # Record what went, so the file says what was removed. A second call adds to
    # the list rather than replacing it.
    previous = json.loads(result.attrs.get("conversion_dropped_variables", "[]"))
    result.attrs["conversion_dropped_variables"] = json.dumps(
        sorted(set(previous) | to_drop)
    )
    writers.record_attribute_sources(
        result.attrs, ["conversion_dropped_variables"], "derived"
    )
    return result


# process_mission takes a drop_variables= argument, which shadows the function inside it.
_drop_variables = drop_variables


def _input_record(ds: xr.Dataset) -> dict[str, object]:
    """Return ``{"path", "bytes", "dive", "dimensions", "n_globals"}`` for one input dataset.

    The dimension lengths and global-attribute count let the conversion page show what each
    file held before conversion (the before → after table) and state each dimension's share of
    the shared axis; both are read from the already-open dataset, so no data is read.

    Parameters
    ----------
    ds : xarray.Dataset
        A basestation dataset as opened by :func:`seagliderOG1.readers.read_mission`.

    Returns
    -------
    dict of str to object
        The file name (not the machine path), its size in bytes (None when the dataset was
        not read from a local file), the dive number, the dimension lengths as a
        ``{name: length}`` map, and the number of global attributes.

    """
    source = ds.encoding.get("source")
    local = pathlib.Path(source) if source else None
    return {
        "path": local.name if local else None,
        "bytes": local.stat().st_size if local and local.is_file() else None,
        "dive": int(ds.attrs["dive_number"]),
        "dimensions": {str(name): int(length) for name, length in ds.sizes.items()},
        "n_globals": len(ds.attrs),
    }


def _dive_runs(flags: Sequence[bool], dives: Sequence[int]) -> list[list[int]]:
    """Return the runs of consecutive input files where ``flags`` is true, as dive ranges.

    Consecutive means adjacent in the input order, not adjacent dive numbers, so a gap in
    the dive numbering (a missing file) does not split a run.

    Parameters
    ----------
    flags : sequence of bool
        One flag per input file, in dive order.
    dives : sequence of int
        The dive number of each input file.

    Returns
    -------
    list of [int, int]
        ``[first_dive, last_dive]`` per run, in order; empty when no flag is true.

    """
    runs: list[list[int]] = []
    start = None
    for i, flag in enumerate(flags):
        if flag and start is None:
            start = i
        if not flag and start is not None:
            runs.append([dives[start], dives[i - 1]])
            start = None
    if start is not None:
        runs.append([dives[start], dives[len(flags) - 1]])
    return runs


def count_values(values: np.ndarray) -> int:
    """Return how many non-missing values an array holds: the one missing-value rule.

    Floating data counts its finite values (the reader has already turned fill values into
    NaN), times those that are not NaT, and text (fixed-width or variable-length) the
    strings that are not blank; variable-length object data counts every item that is not
    None and, if text, not blank. Other data counts every element. The conversion record's
    input counts and the Variables page's output counts both use this, so they compare.

    Parameters
    ----------
    values : numpy.ndarray
        The values of one variable.

    Returns
    -------
    int
        The number of non-missing values.

    """
    values = np.asarray(values)
    if values.size == 0:
        return 0
    kind = values.dtype.kind
    if kind == "f":
        return int(np.isfinite(values).sum())
    if kind in "mM":
        return int((~np.isnat(values)).sum())
    if kind in "SU":
        return int((np.char.str_len(np.char.strip(values)) > 0).sum())
    if kind == "O":
        # netCDF4 variable-length text decodes to an object array: ""/whitespace/None is
        # missing; genuinely non-text object data (rare) counts.
        count = 0
        for item in values.ravel().tolist():
            if item is None:
                continue
            if isinstance(item, bytes):
                item = item.decode("utf-8", "replace")
            count += not isinstance(item, str) or bool(item.strip())
        return count
    return int(values.size)


def _has_values(var: xr.Variable) -> bool:
    """Return True when a basestation variable holds at least one non-missing value.

    Parameters
    ----------
    var : xarray.Variable
        One variable of one basestation file.

    Returns
    -------
    bool
        Whether the variable has any value in this file (see :func:`count_values`).

    """
    return count_values(var.values) > 0


def _presence_by_dive(list_of_datasets: Sequence[xr.Dataset]) -> dict:
    """Return the dives each basestation variable is present in, and has values in.

    A sensor switched on part-way through a mission, or one that is present but off,
    makes the input files disagree; the converter works from the union of their
    variables, so this records which dives each one came from. Read from the inputs, not
    the output — the OG1 file cannot say which file carried what.

    Parameters
    ----------
    list_of_datasets : sequence of xarray.Dataset
        Basestation datasets, one per dive, each with a ``dive_number`` attribute.

    Returns
    -------
    dict
        ``dives`` (the input dive numbers, in order) and ``variables`` (basestation name
        to ``{"present": runs, "valid": runs}``, each run ``[first_dive, last_dive]``
        over consecutive input files; ``valid`` means present with at least one
        non-missing value).

    """
    ordered = sorted(list_of_datasets, key=lambda ds: int(ds.attrs["dive_number"]))
    dives = [int(ds.attrs["dive_number"]) for ds in ordered]
    names = sorted({str(name) for ds in ordered for name in ds.variables})
    variables = {}
    for name in names:
        present = [name in ds.variables for ds in ordered]
        valid = [
            is_present and _has_values(ds.variables[name])
            for is_present, ds in zip(present, ordered, strict=True)
        ]
        variables[name] = {
            "present": _dive_runs(present, dives),
            "valid": _dive_runs(valid, dives),
        }
    return {"dives": dives, "variables": variables}


def _input_variables(list_of_datasets: Sequence[xr.Dataset]) -> dict[str, dict]:
    """Return each basestation variable's form in the input files, for the variable index.

    The OG1 file holds a variable's output form only; what it was in the basestation files
    (its dimensions, units and storage type, and how many values it held) is read here, at
    conversion time, so the report can show input beside output without the input files.

    Parameters
    ----------
    list_of_datasets : sequence of xarray.Dataset
        The basestation datasets that reach the output, one per dive.

    Returns
    -------
    dict of str to dict
        Basestation name to ``{"dimensions", "units", "dtype", "values"}``: the dimension
        names, ``units`` and on-disk dtype from the first file that has the variable, and
        the number of non-missing values summed over every file (a scalar counts one per
        file that has a value).

    """
    found: dict[str, dict] = {}
    for ds in sorted(list_of_datasets, key=lambda d: int(d.attrs["dive_number"])):
        for name, var in ds.variables.items():
            entry = found.get(str(name))
            if entry is None:
                # Decoded times carry their units and on-disk dtype in the encoding.
                units = var.attrs.get("units", var.encoding.get("units", ""))
                entry = found[str(name)] = {
                    "dimensions": [str(d) for d in var.dims],
                    "units": str(units),
                    "dtype": str(var.encoding.get("dtype", var.dtype)),
                    "values": 0,
                }
            entry["values"] += count_values(var.values)
    return dict(sorted(found.items()))


def _institution_from_file(attrs: Mapping) -> dict | None:
    """Return a basestation file's ``institution`` global and its EDMO registry match.

    Parameters
    ----------
    attrs : collections.abc.Mapping
        The first basestation file's global attributes.

    Returns
    -------
    dict or None
        ``{"text", "name", "id"}``: the global as written, the registry
        ``standard_name`` and EDMO URL (both None without a match); None when the file
        has no ``institution`` global.

    """
    if "institution" not in attrs:
        return None
    text = str(attrs["institution"])
    # Silenced: an unmatched name is already warned by get_contributors when it is used.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        (resolved,) = contributors.enrich_institutions([{"name": text, "role": ""}])
    matched = bool(resolved["id"])
    return {
        "text": text,
        "name": resolved["name"] if matched else None,
        "id": resolved["id"] if matched else None,
    }


def _basestation_globals(list_of_datasets: Sequence[xr.Dataset]) -> dict:
    """Return each basestation global attribute's distinct values across the inputs.

    What the files say about themselves, before any OG1 enrichment — the draft page's
    global-attributes section reads it from the sidecar.

    Parameters
    ----------
    list_of_datasets : sequence of xarray.Dataset
        The basestation datasets that reached the output.

    Returns
    -------
    dict
        Attribute name to ``{"values": [distinct values as text, first-seen order],
        "n_files": files that carry it}``, names sorted.

    """
    found: dict[str, dict] = {}
    for ds in list_of_datasets:
        for name, value in ds.attrs.items():
            entry = found.setdefault(str(name), {"values": [], "n_files": 0})
            entry["n_files"] += 1
            text = str(value)
            if text not in entry["values"]:
                entry["values"].append(text)
    return {name: found[name] for name in sorted(found)}


def _apply_deployment(
    ds_og1: xr.Dataset,
    deployment: Mapping[str, object],
    sources: dict[str, str],
) -> None:
    """Write the deployment-identity globals, overriding a derived value with a warning.

    Mission config takes precedence over a converter-derived global, so a deployment
    value that differs from one already on the dataset (``id`` and ``comment`` are the
    two with a derived default) is applied, with a warning naming both values. Null
    and placeholder values are skipped. Called after the derived globals are set.

    Filling a global that is absent or empty is not an override (there is no derived
    value to replace), so it is applied silently; only replacing a present, differing
    value warns.

    Parameters
    ----------
    ds_og1 : xarray.Dataset
        The assembled OG1 dataset, modified in place.
    deployment : collections.abc.Mapping
        The mission config ``deployment`` block.
    sources : dict of str to str
        The conversion-ledger source map, updated in place: a key is ``overridden``
        when it replaced a value the conversion had already set, else ``mission``.

    """
    for key, value in deployment.items():
        if _is_empty(value):
            continue
        existing = ds_og1.attrs.get(key)
        replaced = existing is not None and str(existing) != str(value)
        if replaced:
            location = vocabularies.CONFIG_GLOBAL_HOME.get(key, "deployment")
            warnings.warn(
                f"{location}.{key} overrides the converter value {existing!r} with "
                f"{value!r}.",
                stacklevel=2,
            )
        ds_og1.attrs[key] = value
        sources[key] = "overridden" if replaced else "mission"


def _is_raw_count(name: str, attrs: Mapping[str, object]) -> bool:
    """Return True for a raw instrument count channel that carries no units.

    Parameters
    ----------
    name : str
        Basestation variable name.
    attrs : collections.abc.Mapping
        Its attributes.

    Returns
    -------
    bool
        Whether ``name`` ends in one of :data:`vocabularies.RAW_COUNT_SUFFIXES` and
        has no ``units`` attribute.

    """
    return "units" not in attrs and name.endswith(vocabularies.RAW_COUNT_SUFFIXES)


def _check_required_globals(attrs: Mapping[str, object]) -> None:
    """Fail loud on a missing mandatory global; log missing highly-desirable ones.

    Runs after the three metadata sources are merged. Every OG1-mandatory global is
    a package constant or derived from the data (none come from the user), so a gap
    is a converter regression, not a config omission, and raises ``MetadataError``.
    Highly-desirable globals the user did not supply are reported at INFO, not raised:
    seagliderOG1 lets a user specify OG1 metadata but does not enforce the format;
    the external ``cc-plugin-og`` checker is where completeness is judged.

    Parameters
    ----------
    attrs : collections.abc.Mapping
        The assembled global attributes of the converted dataset.

    Raises
    ------
    MetadataError
        If any mandatory global attribute is missing or a placeholder.

    """
    gaps = [
        name
        for name in vocabularies.REQUIRED_GLOBALS["mandatory"]
        if _is_empty(attrs.get(name))
    ]
    if gaps:
        msg = (
            f"OG1-mandatory global attributes missing after conversion: {gaps}. "
            "These are all package constants or derived from the data, so this is a "
            "converter problem rather than a mission-config omission."
        )
        raise MetadataError(msg)
    unset_desirable = [
        name
        for name in vocabularies.REQUIRED_GLOBALS["highly_desirable"]
        if _is_empty(attrs.get(name))
    ]
    if unset_desirable:
        _log.info(
            "OG1 highly-desirable global attributes are unset: %s. Set them in the "
            "mission config to improve discoverability.",
            unset_desirable,
        )


# Conversion-ledger categories, in report order. A written global belongs to exactly
# one; "mixed" holds the contributor/institution attributes, whose value blends the
# mission config and the files, so the ledger names them without guessing one source.
_LEDGER_CATEGORIES = (
    "basestation",
    "renamed",
    "derived",
    "package",
    "mission",
    "overridden",
    "mixed",
    "enriched",
)


def _attribute_source_ledger(
    attrs: Mapping[str, object], sources: Mapping[str, str]
) -> str:
    """Return the ``conversion_attribute_sources`` JSON global (names only).

    One category per written global, from the source map the conversion built: which
    globals the files supplied (``basestation``), which were renamed from a file
    attribute (``renamed``), computed by the converter (``derived``), package constants
    (``package``), from ``mission.yaml`` (``mission``), a mission value that replaced a
    converter one (``overridden``), or a blend of config and files (``mixed``). Values
    are not recorded — they are in the file already.

    Parameters
    ----------
    attrs : collections.abc.Mapping
        The final global attributes (every one is categorised).
    sources : collections.abc.Mapping
        Each attribute name mapped to its category.

    Returns
    -------
    str
        A JSON object of ``category -> sorted list of attribute names``, categories in
        report order, omitting any category with no members.

    """
    ledger: dict[str, list[str]] = {category: [] for category in _LEDGER_CATEGORIES}
    for name in attrs:
        if name == "conversion_attribute_sources":
            continue
        ledger[sources[name]].append(name)
    return json.dumps(
        {category: sorted(names) for category, names in ledger.items() if names}
    )


def _dimension_ledger(
    list_of_datasets: Sequence[xr.Dataset],
    ctd_dim: str,
    all_dims: Sequence[str],
    ds_og1: xr.Dataset,
) -> str:
    """Return the ``conversion_dimensions`` JSON global (fate and variables per dimension).

    One entry per basestation dimension, each with its fate and the basestation
    variable names that lived on it. The fate is read from the output, not from the
    pre-conversion merge plan: the CTD dimension that became ``N_MEASUREMENTS`` is
    ``backbone``; a dimension any of whose variables reaches the output (carrying
    ``original_dimension == dim``) is ``merged``; a dimension with no variable in the
    output is ``skipped`` and its names are recorded here because nothing else carries
    them. A variable defined on more than one dimension is listed under each of them,
    so the per-dimension counts are "variables on this dimension", not a partition.

    Parameters
    ----------
    list_of_datasets : collections.abc.Sequence of xarray.Dataset
        The raw basestation datasets, read for their per-dimension variable names.
    ctd_dim : str
        The CTD dimension that becomes ``N_MEASUREMENTS`` (fate ``backbone``).
    all_dims : collections.abc.Sequence of str
        Every dimension present across the inputs.
    ds_og1 : xarray.Dataset
        The assembled OG1 output, read for which dimensions survived (via each
        variable's ``original_dimension`` attribute).

    Returns
    -------
    str
        A JSON object of ``dimension -> {"fate", "variables"}``, keys sorted.

    """
    # ds.variables[name] is the bare Variable; ds[name] would build a DataArray with
    # all its coordinates for every variable of every dive.
    in_output = {
        str(var.attrs["original_dimension"])
        for var in ds_og1.variables.values()
        if "original_dimension" in var.attrs
    }
    ledger = {}
    for dim in all_dims:
        if dim == ctd_dim:
            fate = "backbone"
        elif dim in in_output:
            fate = "merged"
        else:
            fate = "skipped"
        names = sorted(
            {
                str(name)
                for ds in list_of_datasets
                for name, var in ds.variables.items()
                if dim in var.dims
            }
        )
        ledger[dim] = {"fate": fate, "variables": names}
    return json.dumps(ledger, sort_keys=True)


def convert(
    list_of_datasets: Sequence[xr.Dataset],
    mission: str | os.PathLike | Mapping[str, object] | None = None,
    *,
    contributors: Sequence[dict] | None = None,
    institutions: Sequence[dict] | None = None,
    platform: dict[str, object] | None = None,
    deployment: dict[str, object] | None = None,
    deployment_information: dict[str, object] | None = None,
    global_attributes: dict[str, object] | None = None,
    sensors: Mapping[str, Mapping[str, object]] | None = None,
    unit_corrections: Mapping[str, Mapping[str, object]] | None = None,
    mode: str | None = None,
    record: dict | None = None,
) -> xr.Dataset:
    """Convert Seaglider basestation datasets to OG1 format.

    Maps and standardises each dataset, concatenates them on a shared time axis,
    sorts by time, and applies platform, deployment and contributor attributes.

    Parameters
    ----------
    list_of_datasets : sequence of xarray.Dataset
        A list of xarray datasets in basestation format. The datasets are
        concatenated and sorted by time, so the input order does not matter:
        ``start_date``, ``TRAJECTORY`` and the output ``id`` are seeded from the
        earliest measurement time and so always agree with ``time_coverage_start``.
    mission : str or os.PathLike or collections.abc.Mapping, optional
        A ``mission.yaml`` path or an already-loaded mapping (from
        :func:`seagliderOG1.mission.load`). Its ``platform``, the three
        global-attribute sections (merged into ``deployment``), ``global_attributes``,
        ``sensors``, ``contributors``, ``institutions`` and ``mode`` are used; the
        ``raw_dir`` / ``output_dir`` / ``dives`` keys are ignored (``convert`` works on
        datasets already read). An explicit keyword below overrides the mission value —
        including an explicit empty mapping (``platform={}``), which overrides the
        mission's block with nothing rather than falling back to it. Default is None.
    contributors : sequence of dict, optional
        Contributor records (``name``, ``role`` and optional ``email``, ``orcid``)
        merged with those already on the files. When None, contributors come from
        the files' own attributes; no package default is applied. Default is None.
    institutions : sequence of dict, optional
        Institution records (``name``, ``role`` and optional ``id``) merged with
        those on the files and resolved against the EDMO registry. Default is None.
    platform : dict of str to object, optional
        Platform fields from the mission config (``PLATFORM_SERIAL_NUMBER``,
        ``PLATFORM_MODEL``, ``PLATFORM_MAKER``, ``PLATFORM_DEPTH_RATING``,
        ``GLIDER_FIRMWARE_VERSION``, ``LANDSTATION_VERSION``, ``WMO_IDENTIFIER``,
        ``platform_model_vocabulary``). Config values override file-derived ones.
        Default is None.
    deployment : dict of str to object, optional
        The deployment-identity globals from the mission config ``deployment`` block
        (``id``, ``program``, ``license``, ``doi``, ``site``, ...). Written as global
        attributes; a value for ``id`` (derived) or ``comment`` (kept from the
        basestation files when they carry one) overrides it with a warning. Nulls skipped. Default is None.
    deployment_information : dict of str to object, optional
        The cruise-level deployment position and time from the mission config
        ``deployment_information`` block (``DEPLOYMENT_TIME``, ``DEPLOYMENT_LATITUDE``,
        ``DEPLOYMENT_LONGITUDE``). When given they set the OG1 ``DEPLOYMENT_*`` variables;
        otherwise they are derived from the first in-water fix. ``DEPLOYMENT_TIME`` after
        the first data sample warns. Default is None.
    global_attributes : dict of str to object, optional
        Global attributes written verbatim into the output (nulls skipped). A key
        that collides with a converter-derived global, or with a key that has a
        structured home in ``deployment``, raises. Default is None.
    sensors : collections.abc.Mapping, optional
        Corrections to the basestation sensor records, from the mission config
        ``sensors:`` block: sensor key (a name in the ``instrument`` global) to
        ``{"serial_number": ..., "calibration_date": ...}``. A corrected serial names the
        ``SENSOR_*`` variable; the sensor's ``comment`` records the value it replaced.
        Default is None.
    unit_corrections : collections.abc.Mapping, optional
        Per-mission units-label corrections from the mission config ``unit_corrections:``
        block: basestation variable name to ``{"from": <label as written or null>, "to":
        <label to write>}``. Applied before unit conversion, in origin terms, and layered
        over the package corrections (:data:`vocabularies.basestation_unit_corrections`) so a
        mission entry wins on a shared key. Use it for a one-off mislabel on this mission; the
        package file carries the systematic, cross-mission defects. Default is None.
    mode : str or None, optional
        Data mode, ``"realtime"`` or ``"delayed"``. Sets the ``id`` suffix (``R`` or
        ``delayed``) and so the output filename, per the OG1 manual, which defines no
        separate data-mode attribute. Default is None: the mission's ``mode`` if it has
        one, else ``"realtime"``. An explicit value (including ``"realtime"``) always
        wins over the mission's.
    record : dict, optional
        When given, filled in place with what the output file cannot record about its own
        conversion: ``inputs`` (one ``{"path", "bytes", "dive"}`` per input file) and
        ``presence`` (which dives each variable is present and valid in). Pass it to
        ``writers.write(..., record=record)`` to write it beside the file. Default
        is None.

    Returns
    -------
    xarray.Dataset
        The concatenated and processed dataset in OG1 format.

    Raises
    ------
    MetadataError
        If an OG1-mandatory global attribute is absent after all metadata sources
        are merged (a converter problem: the mandatory set is derived or constant).
    ValueError
        If ``global_attributes`` sets a converter-derived or deployment-home key, if
        ``deployment`` has an unknown key, if no datasets are valid, or if ``mode`` is
        not ``"delayed"``/``"realtime"``.

    """
    if isinstance(list_of_datasets, xr.Dataset):
        msg = "convert takes a sequence of datasets; pass a sequence, e.g. [ds]."
        raise TypeError(msg)
    if isinstance(contributors, Mapping):
        msg = (
            "convert(contributors=...) is now a list of records "
            "[{'name': ..., 'role': ..., 'email': ..., 'orcid': ...}], not a dict "
            "of OG1 attributes. See CHANGELOG."
        )
        raise TypeError(msg)

    if mission is not None:
        config = (
            dict(mission) if isinstance(mission, Mapping) else _config.load(mission)
        )
        if contributors is None:
            contributors = config.get("contributors")
        if institutions is None:
            institutions = config.get("institutions")
        if platform is None:
            platform = config.get("platform")
        if deployment is None:
            deployment = _config._merge_sections(config)
        if deployment_information is None:
            deployment_information = config.get("deployment_information")
        if global_attributes is None:
            global_attributes = config.get("global_attributes")
        if sensors is None:
            sensors = config.get("sensors")
        if unit_corrections is None:
            unit_corrections = config.get("unit_corrections")
        if mode is None:
            mode = config.get("mode")
    # None means "not set": the mission's mode if it had one, else the realtime default.
    # A parameter's default is never the not-set sentinel, so an explicit mode (including
    # "realtime") always wins over the mission's.
    if mode is None:
        mode = "realtime"

    global_attributes = global_attributes or {}
    deployment = deployment or {}
    _config._check_global_keys(deployment, global_attributes)

    if mode not in vocabularies.MODE_SUFFIX:
        msg = f"mode must be one of {sorted(vocabularies.MODE_SUFFIX)}, not {mode!r}."
        raise ValueError(msg)

    _log.info(
        "Start converting %d raw datasets to OG1 format ...", len(list_of_datasets)
    )

    processed_datasets = []

    # This would be faster if we concatenated the basestation files first, and then processed them.
    # But we need to process them first to get the dive number, assign GPS (could be after), ?

    # Find dimensions to merge across all datasets
    ctd_dim, dims_to_merge, all_dims = _pipeline._get_merge_dimensions(list_of_datasets)

    # Create a mapping from original variable names to OG1 variable names for all variables across the datasets
    og1_mapping, time_variables = _pipeline.og1_name_mapping(list_of_datasets)
    # Build the original->OG1 name lookup once; it is loop-invariant across dives.
    name_lookup = og1_mapping.set_index("original_name")["OG1_name"]

    # Layer the mission corrections over the package defaults (a mission entry wins on a
    # shared key); loop-invariant, so build it once and pass it to every dive.
    corrections = {
        **vocabularies.basestation_unit_corrections,
        **(unit_corrections or {}),
    }

    used_inputs = []
    copies_differ: dict[str, list[int]] = {}
    identical_dropped: dict[str, list[int]] = {}
    for ds1_base in tqdm(list_of_datasets, desc="Processing datasets", unit="dataset"):
        if record is not None:
            # Presence reads every variable; loading the file once here lets both it
            # and the conversion work from memory instead of reading the file twice.
            ds1_base.load()
        ds_dive = ds1_base
        for copy, kept in _IDENTICAL_COPIES.items():
            if copy not in ds_dive.variables or kept not in ds_dive.variables:
                continue
            dive = int(ds1_base.attrs["dive_number"])
            if _is_identical_copy(ds_dive, copy, kept):
                ds_dive = ds_dive.drop_vars(copy)
                identical_dropped.setdefault(copy, []).append(dive)
            else:
                copies_differ.setdefault(copy, []).append(dive)
        ds_new, attr_warnings = process_dataset(
            ds_dive,
            og1_mapping,
            time_variables,
            name_lookup=name_lookup,
            unit_corrections=corrections,
        )
        if ds_new:
            processed_datasets.append(ds_new)
            used_inputs.append(ds1_base)
        else:
            _log.warning(
                f"Dataset for dive number {ds1_base.attrs['dive_number']} is empty or invalid."
            )

    if not processed_datasets:
        raise ValueError(
            "No valid datasets were processed. Check the input datasets "
            "and the warnings from coordinate validation."
        )
    # From here on, only the dives that reach the output: a rejected dive contributes no
    # scalars, sensors, globals or platform facts, and the file names it.
    rejected_dives = sorted(
        int(ds.attrs["dive_number"])
        for ds in list_of_datasets
        if not any(ds is used for used in used_inputs)
    )
    list_of_datasets = used_inputs

    if record is not None:
        # Only the dives that reach the output: a rejected dive contributed nothing.
        record["inputs"] = [_input_record(ds) for ds in used_inputs]
        record["presence"] = _presence_by_dive(used_inputs)
        record["input_variables"] = _input_variables(used_inputs)
        record["basestation_globals"] = _basestation_globals(used_inputs)
        # What init would propose for platform:, from the file the resolver reads.
        record["platform_from_file"] = vocabularies.platform_from_file(
            list_of_datasets[0].attrs
        )
        record["institution_from_file"] = _institution_from_file(
            list_of_datasets[0].attrs
        )

    mission_records = _mission_records(processed_datasets, used_inputs)
    ds_og1 = xr.concat(processed_datasets, dim="N_MEASUREMENTS")
    ds_og1 = ds_og1.sortby("TIME")
    ds_og1["TIME"].attrs.update(mission_records["TIME"])
    if mission_records["conversion_units"]:
        ds_og1.attrs["conversion_units"] = json.dumps(
            mission_records["conversion_units"]
        )
    if rejected_dives:
        ds_og1.attrs["conversion_rejected_dives"] = json.dumps(rejected_dives)
    if identical_dropped:
        og1_mapping = og1_mapping[~og1_mapping["original_name"].isin(identical_dropped)]
        ds_og1.attrs["conversion_identical_copies_dropped"] = json.dumps(
            {
                copy: {
                    "same_as": _IDENTICAL_COPIES[copy],
                    "dives": dives,
                    "differs_on": copies_differ.get(copy, []),
                }
                for copy, dives in sorted(identical_dropped.items())
            }
        )
    for copy, dives in sorted(copies_differ.items()):
        if copy in identical_dropped:
            _log.warning(
                "%s equals %s on some dives but not on dives %s; it is kept on those dives.",
                copy,
                _IDENTICAL_COPIES[copy],
                dives,
            )
    # Drop a GPS fix re-logged at a dive boundary (dive N's end fix == dive N+1's start fix):
    # the two copies only meet here, after the dives are joined. Before PHASE/profiles so they
    # see one data point per fix.
    ds_og1 = _dedup_boundary_gps(ds_og1)

    # TEOS-10 variables OG1 names that the basestation did not supply (POTDENS0, and PSAL
    # from conductivity when salinity is absent); one pass on the concatenated data.
    ds_og1 = _pipeline.add_teos10_variables(ds_og1)

    # Add sensor information to the dataset - can be done on the concatenated data
    # -----------------------------------------------------------------------------
    sensor_dict = _pipeline.gather_sensor_info(list_of_datasets, overrides=sensors)
    # delete old sensor attribute if it exists and add new one
    for var_name in ds_og1.data_vars:
        if "sensor" in ds_og1[var_name].attrs:
            del ds_og1[var_name].attrs["sensor"]
    ds_og1 = _pipeline.add_sensor_to_dataset(ds_og1, sensor_dict, og1_mapping)

    # Apply attributes
    ordered_attributes, attribute_sources = update_dataset_attributes(
        list_of_datasets[0], people=contributors, institutions=institutions
    )
    for key, value in ordered_attributes.items():
        # A null or wholly-empty attribute is never written (not as an empty string,
        # not as the word "null"): an absent global is absent. A multi-value string
        # with an empty slot (e.g. ", PI" for a role-less first contributor) is kept.
        # _check_required_globals reports any mandatory gap before the return.
        if not _is_empty(value):
            ds_og1.attrs[key] = value

    # start_date names TRAJECTORY and the output id, so it must be the deployment
    # time, not whichever dive happened to be first in the input sequence. ds_og1 is
    # already sorted by TIME, so TIME[0] is the earliest measurement; seeding
    # start_date from it keeps start_date, TRAJECTORY and id in agreement with
    # time_coverage_start no matter what order the datasets were passed in.
    ds_og1.attrs["start_date"] = _pipeline._clean_time_string(
        np.datetime_as_string(ds_og1["TIME"][0], unit="s")
    )

    ### Add information needed/used for hydrodynamic (flight) model (hdm)
    _log.info("Collecting scalar parameters to the dataset ...")
    extracted = _pipeline.extract_scalar_parameters(list_of_datasets)
    _log.info("Adding scalar parameters to the dataset ...")
    ds_og1, og1_mapping = _pipeline.add_scalar_parameters(
        ds_og1, extracted, og1_mapping
    )
    # PHASE again over the whole mission, now the piloting scalars are in (log_D_FLARE
    # sets the transition), so phase_calculation_method names every dive.
    ds_og1 = tools.add_phase(ds_og1)
    # PROFILE_NUMBER, PROFILE_DIRECTION and SEGMENT_NUMBER follow from PHASE (OG1).
    ds_og1 = tools.add_profiles(ds_og1)

    # Resolve platform fields from the config and the first file (no silent
    # fallbacks: missing serial raises, other strings warn + "UNK", the numeric
    # depth rating is omitted rather than written as a string).
    platform_fields = _resolve_platform(list_of_datasets[0], platform)
    platform_serial_number = platform_fields["PLATFORM_SERIAL_NUMBER"]

    # If the config renamed the serial (a local nickname replacing the basestation
    # platform_id), record the replaced value so it survives in the file, as a sensor
    # serial correction does in the sensor's comment.
    file_serial = vocabularies.platform_from_file(list_of_datasets[0].attrs).get(
        "PLATFORM_SERIAL_NUMBER"
    )
    serial_comment = (
        f"mission config PLATFORM_SERIAL_NUMBER; the basestation platform_id was "
        f"{file_serial!r}."
        if not _is_empty(file_serial)
        and str(file_serial).strip().lower()
        != str(platform_serial_number).strip().lower()
        else None
    )

    # Mandatory OG1 platform string variables and their long_names.
    platform_long_names = {
        "PLATFORM_SERIAL_NUMBER": "glider serial number",
        "PLATFORM_MODEL": "model of the glider",
        "PLATFORM_MAKER": "glider manufacturer",
        "GLIDER_FIRMWARE_VERSION": "glider firmware version",
        "LANDSTATION_VERSION": "version of the landstation",
        "WMO_IDENTIFIER": "wmo id",
    }
    for field, long_name in platform_long_names.items():
        ds_og1[field] = platform_fields[field]
        ds_og1[field].attrs["long_name"] = long_name
    if serial_comment is not None:
        ds_og1["PLATFORM_SERIAL_NUMBER"].attrs["comment"] = serial_comment

    if "platform_model_vocabulary" in platform_fields:
        ds_og1["PLATFORM_MODEL"].attrs["platform_model_vocabulary"] = platform_fields[
            "platform_model_vocabulary"
        ]
    if "platform_maker_vocabulary" in platform_fields:
        ds_og1["PLATFORM_MAKER"].attrs["platform_maker_vocabulary"] = platform_fields[
            "platform_maker_vocabulary"
        ]

    if "PLATFORM_DEPTH_RATING" in platform_fields:
        ds_og1["PLATFORM_DEPTH_RATING"] = platform_fields["PLATFORM_DEPTH_RATING"]
        ds_og1["PLATFORM_DEPTH_RATING"].attrs["long_name"] = "maximum rated depth"

    # Optional platform variables: written only when the config supplied a value,
    # each with its OG1 long_name and (where defined) its vocabulary attribute.
    for field, (long_name, vocab_attr, vocab_url) in OPTIONAL_PLATFORM_VARS.items():
        if field not in platform_fields:
            continue
        ds_og1[field] = platform_fields[field]
        ds_og1[field].attrs["long_name"] = long_name
        if vocab_attr is not None:
            ds_og1[field].attrs[vocab_attr] = vocab_url

    # Trajectory
    ds_og1["TRAJECTORY"] = (
        ds_og1["PLATFORM_SERIAL_NUMBER"] + "_" + ds_og1.attrs["start_date"]
    )
    ds_og1["TRAJECTORY"].attrs["long_name"] = "trajectory name"
    ds_og1["TRAJECTORY"].attrs["cf_role"] = "trajectory_id"

    # DEPLOYMENT_* are the cruise-level deployment position and time. OG1 wants the true
    # deployment, which precedes the first data; take them from the mission config's
    # deployment_information block when given, else fall back to the first in-water fix.
    # Each fallback (the first in-water fix) is computed only when the config omits that
    # field, so a block that supplies all three does not index an all-NaN array.
    info = deployment_information or {}
    dep_lat = (
        float(info["DEPLOYMENT_LATITUDE"])
        if info.get("DEPLOYMENT_LATITUDE") is not None
        else float(ds_og1.LATITUDE.values[~np.isnan(ds_og1.LATITUDE)][0])
    )
    dep_lon = (
        float(info["DEPLOYMENT_LONGITUDE"])
        if info.get("DEPLOYMENT_LONGITUDE") is not None
        else float(ds_og1.LONGITUDE.values[~np.isnan(ds_og1.LONGITUDE)][0])
    )
    if info.get("DEPLOYMENT_TIME") is not None:
        stamp = pd.Timestamp(info["DEPLOYMENT_TIME"])
        if stamp.tzinfo is None:
            # A naive time against the UTC data clock is a silent timezone substitution; refuse it.
            msg = (
                "deployment_information.DEPLOYMENT_TIME must carry a timezone (a trailing 'Z' "
                f"for UTC, or an explicit offset); got {info['DEPLOYMENT_TIME']!r}."
            )
            raise MetadataError(msg)
        dep_time = stamp.tz_convert("UTC").tz_localize(None).to_datetime64()
        valid_times = ds_og1.TIME.values[~np.isnan(ds_og1.TIME)]
        if len(valid_times) and dep_time > valid_times[0]:
            warnings.warn(
                "deployment_information.DEPLOYMENT_TIME "
                f"({np.datetime_as_string(dep_time, unit='s')}) is after the first data "
                f"sample ({np.datetime_as_string(valid_times[0], unit='s')}); the deployment "
                "should precede the data.",
                stacklevel=2,
            )
    else:
        dep_time = ds_og1.TIME.values[~np.isnan(ds_og1.TIME)][0]
    ds_og1["DEPLOYMENT_LATITUDE"] = xr.DataArray(
        dep_lat, attrs=dict(vocabularies.vocab_attrs["DEPLOYMENT_LATITUDE"])
    )
    ds_og1["DEPLOYMENT_LONGITUDE"] = xr.DataArray(
        dep_lon, attrs=dict(vocabularies.vocab_attrs["DEPLOYMENT_LONGITUDE"])
    )
    # units and calendar are set when the file is written, as for TIME.
    time_attrs = vocabularies.vocab_attrs["DEPLOYMENT_TIME"]
    ds_og1["DEPLOYMENT_TIME"] = xr.DataArray(
        dep_time,
        attrs={
            kk: vv for kk, vv in time_attrs.items() if kk not in ("units", "calendar")
        },
    )

    # ---- -------------------------------------------- ----

    # Update time_coverage attributes
    # EFW note: 2025-01-31
    # CHECK LOGIC HERE: Should we be using the first and last time from the first and last dive?
    # Or is time_coverage_start from the base station file a better time to use?
    # Or is there an earlier TIME_GPS timestamp?
    tstart_in_numpy_datetime64 = ds_og1["TIME"][0]
    tend_in_numpy_datetime64 = ds_og1["TIME"][-1]
    tstart_str = _pipeline._clean_time_string(
        np.datetime_as_string(tstart_in_numpy_datetime64, unit="s")
    )
    tend_str = _pipeline._clean_time_string(
        np.datetime_as_string(tend_in_numpy_datetime64, unit="s")
    )
    _log.info("Start of mission from TIME[0]: " + tstart_str)
    _log.info("End of mission from TIME[-1]: " + tend_str)
    ds_og1.attrs["time_coverage_start"] = (
        tstart_str  # ds_og1.TIME[0].values.strftime('%Y%m%dT%H%M%S')
    )
    ds_og1.attrs["time_coverage_end"] = (
        tend_str  # ds_og1.TIME[-1].values.strftime('%Y%m%dT%H%M%S')
    )

    # Update geospatial attributes
    lat_min = ds_og1.LATITUDE.min().values
    lat_max = ds_og1.LATITUDE.max().values
    lon_min = ds_og1.LONGITUDE.min().values
    lon_max = ds_og1.LONGITUDE.max().values
    ds_og1.attrs["geospatial_lat_min"] = lat_min
    ds_og1.attrs["geospatial_lat_max"] = lat_max
    ds_og1.attrs["geospatial_lon_min"] = lon_min
    ds_og1.attrs["geospatial_lon_max"] = lon_max
    depth_min = ds_og1.DEPTH.min().values
    depth_max = ds_og1.DEPTH.max().values
    ds_og1.attrs["geospatial_vertical_min"] = depth_min
    ds_og1.attrs["geospatial_vertical_max"] = depth_max

    # geospatial_bounds: the lat/lon bounding box as a WKT polygon, latitude first
    # (EPSG:4326 axis order), matching the OceanGliders format checker's reference.
    ds_og1.attrs["geospatial_bounds"] = (
        "POLYGON (("
        f"{lat_max:.6f} {lon_min:.6f}, "
        f"{lat_max:.6f} {lon_max:.6f}, "
        f"{lat_min:.6f} {lon_max:.6f}, "
        f"{lat_min:.6f} {lon_min:.6f}, "
        f"{lat_max:.6f} {lon_min:.6f}))"
    )
    # geospatial_vertical_positive: the direction of increasing DEPTH. DEPTH carries the
    # CF standard name "depth" (positive downward), so a positive mean confirms "down";
    # label by the data's sign, and warn rather than assert "down" over depths that do
    # not increase downward.
    depth = ds_og1.DEPTH.values
    if np.all(np.isnan(depth)):
        _log.warning("DEPTH is all-NaN; geospatial_vertical_positive not set.")
    else:
        depth_mean = np.nanmean(depth)
        if depth_mean >= 0:
            ds_og1.attrs["geospatial_vertical_positive"] = "down"
        else:
            _log.warning(
                f"Mean DEPTH is negative ({depth_mean:.3f}); "
                "geospatial_vertical_positive set to 'up', not 'down'."
            )
            ds_og1.attrs["geospatial_vertical_positive"] = "up"
    # time_coverage_duration: end minus start as an ISO 8601 duration.
    ds_og1.attrs["time_coverage_duration"] = pd.Timedelta(
        tend_in_numpy_datetime64.values - tstart_in_numpy_datetime64.values
    ).isoformat()

    # Construct the unique identifier attribute. The data-mode suffix (delayed/R)
    # is the only place OG1 records data mode; there is no data-mode attribute.
    id = (
        f"{platform_serial_number}_{ds_og1.start_date}_{vocabularies.MODE_SUFFIX[mode]}"
    )
    ds_og1.attrs["id"] = id

    # The globals the converter computed here (geospatial, time coverage, id, the
    # earliest-TIME start_date) are "derived" in the conversion ledger.
    for key in (*_DERIVED_GLOBALS, "id"):
        if key in ds_og1.attrs:
            attribute_sources[key] = "derived"

    # Mission config is the last word: the structured deployment block (which may
    # override the derived id or comment, with a warning) then the verbatim escape
    # hatch. Both skip null and placeholder values, and record their source.
    _apply_deployment(ds_og1, deployment, attribute_sources)
    for key, value in global_attributes.items():
        if not _is_empty(value):
            attribute_sources[key] = "overridden" if key in ds_og1.attrs else "mission"
            ds_og1.attrs[key] = value

    # Every metadata source is now merged: fail loud on a missing mandatory global.
    _check_required_globals(ds_og1.attrs)

    # history (ACDD): one provenance line for this conversion, appended to any history the
    # dataset already carries (never replacing it). The basestation history is a per-dive QC
    # log (which samples were flagged, dive-specific warnings), not a mission record, so it is
    # not carried here — carrying one dive's log would assert that dive's QC story for the file.
    conversion_line = (
        f"{datetime.now(UTC).isoformat(timespec='seconds')} "
        f"seagliderOG1 {__version__}: basestation to OG1 (convert)"
    )
    existing_history = str(ds_og1.attrs.get("history", "")).strip()
    ds_og1.attrs["history"] = (
        f"{existing_history}\n{conversion_line}"
        if existing_history
        else conversion_line
    )

    # Write down what happened to the dimensions (fate read from the output, and the
    # basestation variable names each dimension carried).
    ds_og1.attrs["conversion_dimensions"] = _dimension_ledger(
        list_of_datasets, ctd_dim, all_dims, ds_og1
    )
    # Warn from the ledger, so the warning names only dimensions whose variables are
    # really absent (the merge list alone misses those placed by the retention path).
    skipped_dims = [
        dim
        for dim, entry in json.loads(ds_og1.attrs["conversion_dimensions"]).items()
        if entry["fate"] == "skipped"
    ]
    if skipped_dims:
        _log.warning(
            "Dimensions not in the OG1 dataset: %s; their variables are not written "
            "(see conversion_dimensions).",
            skipped_dims,
        )

    # Variables the converter created rather than renamed or passed through carry no
    # original_name. Record them as a map ``{derived: [source basestation names]}`` so the
    # reconciliation can account for each basestation variable exactly once. The per-source
    # lists are stamped at each creation site; a variable built from nothing (or not yet
    # stamped) maps to ``[]``. Always written, so an absent attribute is never ambiguous.
    derived_map = {
        str(name): sorted(
            json.loads(ds_og1[name].attrs.pop(_DERIVED_SOURCES_ATTR, "[]"))
        )
        for name in ds_og1.variables
        if "original_name" not in ds_og1[name].attrs
    }
    ds_og1.attrs["conversion_derived_variables"] = json.dumps(
        {name: derived_map[name] for name in sorted(derived_map)}
    )

    # One basestation QC covers the depth-averaged currents and the displacements; each of
    # them points to it.
    for qc_name, parents in _SHARED_QC.items():
        if qc_name in ds_og1.variables:
            for parent in parents:
                if parent in ds_og1.variables:
                    existing = (
                        ds_og1[parent].attrs.get("ancillary_variables", "").split()
                    )
                    if qc_name not in existing:
                        ds_og1[parent].attrs["ancillary_variables"] = " ".join(
                            [*existing, qc_name]
                        )

    # Basestation variables the converter removed outright (the package drop list), distinct
    # from a user keep_variables drop; removed variables leave no trace in the output, so the
    # reconciliation can only see them if recorded here.
    removed = {
        str(vv)
        for ds in list_of_datasets
        for vv in ds.variables
        if str(vv) in vocabularies.VARIABLES_TO_DROP
    } | set(identical_dropped)
    ds_og1.attrs["conversion_removed_variables"] = json.dumps(sorted(removed))

    # Distinct basestation variable names across the input dives, so the page can check that
    # the per-fate counts sum to it.
    ds_og1.attrs["conversion_input_variable_count"] = len(
        {str(vv) for ds in list_of_datasets for vv in ds.variables}
    )

    # Canonical unit spellings on the variables the per-dive step does not reach: the scalars
    # added after the concat, a second sensor's suffixed copy (TEMP_2), and OG1-named
    # variables whose configuration gives no units (PITCH). Variables already in canonical
    # units are left alone.
    units_ledger = json.loads(ds_og1.attrs.get("conversion_units", "{}"))
    for name in list(ds_og1.variables):
        _correct_scalar_label(ds_og1[name], corrections)
        _canonical_passthrough_units(ds_og1, name, units_ledger)
    if units_ledger:
        ds_og1.attrs["conversion_units"] = json.dumps(units_ledger)

    # Write down which source each global came from (names only; values are in the
    # file). Every written global is categorised; a converter-set global not otherwise
    # attributed is "derived".
    for key in ds_og1.attrs:
        attribute_sources.setdefault(key, "derived")
    ds_og1.attrs["conversion_attribute_sources"] = _attribute_source_ledger(
        ds_og1.attrs, attribute_sources
    )

    # Re-fix QC flags the concat re-promoted to float, then optimise dtypes once on the
    # fully-assembled dataset (coordinates and post-concat variables included).
    for qc_name in [vv for vv in ds_og1.variables if vv[-2:].lower() == "qc"]:
        if qc_name[:-3] in ds_og1.variables or qc_name in _SHARED_QC:
            ds_og1 = tools.convert_qc_flags(ds_og1, qc_name)

    return _pipeline.set_best_dtype(ds_og1)


def _load_mission_config(
    mission: str | os.PathLike | Mapping[str, object],
    raw_dir: str | os.PathLike | None,
) -> dict:
    """Load and validate a mission config, applying a ``raw_dir`` override before validation.

    ``process --raw-dir`` overrides the config's ``raw_dir``; the library ``process`` /
    ``process_missions`` mirror it. The override is resolved relative to the config file
    (or the current directory for an already-loaded mapping) and injected, then the
    result is validated by :func:`seagliderOG1.mission.load` — so an override converts the
    directory the caller named even when the config's own ``raw_dir`` is stale.

    Parameters
    ----------
    mission : str or os.PathLike or collections.abc.Mapping
        A ``mission.yaml`` path or a loaded mapping.
    raw_dir : str or os.PathLike or None
        The override, or None to use the config's own ``raw_dir``.

    Returns
    -------
    dict
        The loaded, validated, path-resolved configuration.

    """
    if raw_dir is None:
        return _config.load(mission)
    if isinstance(mission, Mapping):
        base = pathlib.Path.cwd()
        cfg_in = dict(mission)
    else:
        base = pathlib.Path(mission).parent
        cfg_in = _config._load_raw(pathlib.Path(mission))
        # load() treats the resulting mapping as base-less, so resolve the file's other
        # paths to its parent before handing them over.
        for key in ("output_dir", "local_config"):
            value = cfg_in.get(key)
            if value not in (None, "") and not pathlib.Path(str(value)).is_absolute():
                cfg_in[key] = str((base / str(value)).resolve())
    cfg_in["raw_dir"] = str((base / str(raw_dir)).resolve())
    return _config.load(cfg_in)


def process(
    mission: str | os.PathLike | Mapping[str, object],
    *,
    raw_dir: str | os.PathLike | None = None,
    output_dir: str | os.PathLike | None = None,
    dives: tuple[int, int] | None = None,
    mode: str | None = None,
    repair: bool | None = None,
    report: bool = False,
    report_dir: str | os.PathLike | None = None,
    overwrite: bool = False,
    files: Literal["both", "og1", "full"] = "both",
) -> pathlib.Path:
    """Convert one mission from its configuration and write the OG1 file.

    Loads and validates ``mission`` (a ``mission.yaml`` path or a mapping from
    :func:`seagliderOG1.mission.load`), then reads, converts and writes it. The file is
    ``<output_dir>/<id>.nc`` with the conversion record ``<id>_conversion.json`` beside
    it. The keyword arguments override the configuration's ``output_dir``, ``dives``,
    ``mode`` and ``report``.

    Parameters
    ----------
    mission : str or os.PathLike or collections.abc.Mapping
        A ``mission.yaml`` path, or a loaded mapping. Its ``raw_dir`` must be a single
        mission directory; a root of ``SN/DATE`` missions raises (use
        :func:`process_missions`).
    raw_dir : str or os.PathLike, optional
        The directory of basestation files to convert; overrides the configuration's
        ``raw_dir`` (as ``process --raw-dir`` does). Default is None.
    output_dir : str or os.PathLike, optional
        Directory the OG1 file is written to; created if missing. Overrides the
        configuration's ``output_dir``. Default is None (use the configuration's).
    dives : tuple of (int, int), optional
        First and last dive to convert, inclusive. Overrides the configuration's
        ``dives``. Default is None (use the configuration's, else every dive).
    mode : str, optional
        Data mode, ``"realtime"`` or ``"delayed"``; overrides the configuration's.
        Default is None.
    repair : bool, optional
        Repair basestation time metadata before loading (rewrites the raw_dir tree);
        overrides the configuration's ``repair``. Default is None.
    report : bool, optional
        Also write the HTML conversion page beside the file. ORed with the
        configuration's ``report``. Default is False.
    report_dir : str or os.PathLike, optional
        With ``report``, write the page under ``<report_dir>/<id>/`` instead of beside
        the file. Default is None.
    overwrite : bool, optional
        Replace an existing output file (and, with ``report``, the page). Default is
        False.
    files : {"both", "og1", "full"}, optional
        Which files to write: the OG1 file ``<id>.nc`` and the full file
        ``<id>_full.nc`` (default), or one of them. Default is "both".

    Returns
    -------
    pathlib.Path
        The path of the written OG1 file (of the full file with ``files="full"``).

    Raises
    ------
    MissionError
        If the configuration is invalid, or its ``raw_dir`` is a root of ``SN/DATE``
        missions (use :func:`process_missions`).
    FileExistsError
        If the output file or page exists and ``overwrite`` is False.
    MetadataError
        As raised by :func:`convert`.

    """
    cfg = _load_mission_config(mission, raw_dir)
    source = cfg["raw_dir"]
    discovered = readers.discover_missions(str(source))
    if not discovered:
        msg = f"no basestation files (pSSSDDDD*.nc) found in {source}"
        raise MissionError(msg)
    if readers.is_root(discovered):
        msg = (
            f"{source} is a root of SN/DATE missions; process converts one mission. "
            "Use process_missions to convert a root."
        )
        raise MissionError(msg)
    if dives is None:
        cfg_dives = cfg.get("dives")
        dives = tuple(cfg_dives) if cfg_dives else None
    return _convert_mission(
        source,
        output_dir if output_dir is not None else (cfg.get("output_dir") or "."),
        dives=dives,
        contributors=cfg.get("contributors"),
        institutions=cfg.get("institutions"),
        platform=cfg.get("platform"),
        deployment=_config._merge_sections(cfg),
        deployment_information=cfg.get("deployment_information"),
        global_attributes=cfg.get("global_attributes"),
        sensors=cfg.get("sensors"),
        unit_corrections=cfg.get("unit_corrections"),
        mode=mode if mode is not None else (cfg.get("mode") or "realtime"),
        keep_variables=cfg.get("keep_variables"),
        drop_variables=cfg.get("drop_variables"),
        repair=repair if repair is not None else bool(cfg.get("repair", False)),
        overwrite=overwrite,
        report=report or bool(cfg.get("report", False)),
        report_dir=report_dir,
        files=files,
    )


def process_missions(
    mission: str | os.PathLike | Mapping[str, object],
    *,
    select: str | None = None,
    raw_dir: str | os.PathLike | None = None,
    output_dir: str | os.PathLike | None = None,
    mode: str | None = None,
    repair: bool | None = None,
    report: bool = False,
    report_dir: str | os.PathLike | None = None,
    overwrite: bool = False,
    files: Literal["both", "og1", "full"] = "both",
) -> list[pathlib.Path]:
    """Convert every selected mission under a root, from one configuration.

    For a ``mission.yaml`` whose ``raw_dir`` is a root of ``SN/DATE`` mission
    directories: the configuration's metadata applies to every mission selected. A
    single range of ``dives`` cannot span missions, so there is no ``dives`` argument.

    Parameters
    ----------
    mission : str or os.PathLike or collections.abc.Mapping
        A ``mission.yaml`` path, or a loaded mapping, whose ``raw_dir`` is a root of
        ``SN/DATE`` missions.
    select : str or None, optional
        A glob over each mission's ``SN/DATE`` path; ``"*/*"`` selects every mission.
        Required for a root. Default is None.
    raw_dir : str or os.PathLike, optional
        The root of ``SN/DATE`` missions; overrides the configuration's ``raw_dir``.
        Default is None.
    output_dir : str or os.PathLike, optional
        Directory the OG1 files are written to. Overrides the configuration's. Default
        is None.
    mode : str, optional
        Data mode; overrides the configuration's. Default is None.
    repair : bool, optional
        Repair basestation time metadata before loading; overrides the configuration's
        ``repair``. Default is None.
    report : bool, optional
        Also write each HTML conversion page. ORed with the configuration's ``report``.
        Default is False.
    report_dir : str or os.PathLike, optional
        With ``report``, write each page under ``<report_dir>/<id>/``. Default is None.
    overwrite : bool, optional
        Replace existing output files. Default is False.
    files : {"both", "og1", "full"}, optional
        Which files to write: the OG1 file ``<id>.nc`` and the full file
        ``<id>_full.nc`` (default), or one of them. Default is "both".

    Returns
    -------
    list of pathlib.Path
        One path per selected mission, in selection order.

    Raises
    ------
    MissionError
        If the configuration is invalid.
    ValueError
        If ``select`` matches no mission, or is omitted for a root.

    """
    cfg = _load_mission_config(mission, raw_dir)
    selected = _config.select_missions(cfg["raw_dir"], select)
    shared = {
        "contributors": cfg.get("contributors"),
        "institutions": cfg.get("institutions"),
        "platform": cfg.get("platform"),
        "deployment": _config._merge_sections(cfg),
        "deployment_information": cfg.get("deployment_information"),
        "global_attributes": cfg.get("global_attributes"),
        "sensors": cfg.get("sensors"),
        "unit_corrections": cfg.get("unit_corrections"),
        "mode": mode if mode is not None else (cfg.get("mode") or "realtime"),
        "keep_variables": cfg.get("keep_variables"),
        "drop_variables": cfg.get("drop_variables"),
        "repair": repair if repair is not None else bool(cfg.get("repair", False)),
        "overwrite": overwrite,
        "report": report or bool(cfg.get("report", False)),
        "report_dir": report_dir,
        "files": files,
    }
    out = output_dir if output_dir is not None else (cfg.get("output_dir") or ".")
    return [_convert_mission(m.path, out, **shared) for m in selected]


def recorded_file(written_path: pathlib.Path, files: str) -> pathlib.Path:
    """Return the file the conversion record and report pages belong to.

    That is the file holding every variable: the full file when both are written,
    else the one file written.

    Parameters
    ----------
    written_path : pathlib.Path
        The path :func:`process` returned: the OG1 file, or the full file when only
        that is written.
    files : {"both", "og1", "full"}
        Which files were written.

    Returns
    -------
    pathlib.Path
        The full file beside ``written_path`` when ``files`` is ``"both"``, else
        ``written_path``.

    """
    return writers.full_path(written_path) if files == "both" else written_path


def _convert_mission(
    raw_dir: str | os.PathLike,
    output_dir: str | os.PathLike,
    *,
    dives: tuple[int, int] | None = None,
    contributors: Sequence[dict] | None = None,
    institutions: Sequence[dict] | None = None,
    platform: dict[str, object] | None = None,
    deployment: dict[str, object] | None = None,
    deployment_information: dict[str, object] | None = None,
    global_attributes: dict[str, object] | None = None,
    sensors: Mapping[str, Mapping[str, object]] | None = None,
    unit_corrections: Mapping[str, Mapping[str, object]] | None = None,
    mode: str = "realtime",
    keep_variables: Sequence[str] | None = None,
    drop_variables: Sequence[str] | None = None,
    repair: bool = False,
    overwrite: bool = False,
    report: bool = False,
    report_dir: str | os.PathLike | None = None,
    draft: bool = False,
    files: Literal["both", "og1", "full"] = "both",
) -> pathlib.Path:
    """Convert one mission directory to an OG1 file and a full file: read, convert, write.

    The internal primitive behind :func:`process` and the CLI ``process`` loop, taking
    the metadata already merged (not a mission configuration). The OG1 file is written
    as ``<output_dir>/<id>.nc`` and holds the variables :func:`og1_file_variables`
    lists; the full file ``<id>_full.nc`` holds every variable, with the conversion
    record ``<id>_conversion.json`` beside it. ``id`` is the converter-derived (or
    ``deployment``-supplied) identifier. A draft is written as one file, ``<id>.nc``,
    with every variable and the record beside it.

    Parameters
    ----------
    raw_dir : str or os.PathLike
        One mission directory holding basestation files (``pSSSDDDD*.nc``). A root of
        ``SN/DATE`` missions is refused.
    output_dir : str or os.PathLike
        Directory the OG1 file is written to; created if missing.
    dives : tuple of (int, int), optional
        First and last dive to convert, inclusive. Default is None (every dive).
    contributors : sequence of dict, optional
        Contributor records, as for :func:`convert`. Default is None.
    institutions : sequence of dict, optional
        Institution records, as for :func:`convert`. Default is None.
    platform : dict of str to object, optional
        Platform fields, as for :func:`convert`. Default is None.
    deployment : dict of str to object, optional
        Deployment-identity globals, as for :func:`convert`. Default is None.
    deployment_information : dict of str to object, optional
        Deployment position/time (``DEPLOYMENT_TIME``/``LATITUDE``/``LONGITUDE``), as for
        :func:`convert`. Default is None.
    global_attributes : dict of str to object, optional
        Global attributes written verbatim, as for :func:`convert`. Default is None.
    sensors : collections.abc.Mapping, optional
        Sensor-record corrections, as for :func:`convert`. Default is None.
    unit_corrections : collections.abc.Mapping, optional
        Per-mission units-label corrections, as for :func:`convert`. Default is None.
    mode : str, optional
        Data mode, ``"realtime"`` (default) or ``"delayed"``; sets the ``id`` suffix
        and so the filename. Default is "realtime".
    keep_variables : sequence of str, optional
        Science variables to keep (see :func:`keep_variables`); OG1-mandatory
        variables always survive. Default is None (keep all).
    drop_variables : sequence of str, optional
        Variables to remove, by OG1 or basestation name (see
        :func:`drop_variables`); OG1-mandatory variables are never dropped.
        Default is None (drop none).
    repair : bool, optional
        Repair basestation time metadata before loading; this rewrites files in the
        source tree (see :func:`seagliderOG1.readers.read_mission`). Default is False.
    overwrite : bool, optional
        Replace an existing output file (and, with ``report``, the page). Default is
        False.
    report : bool, optional
        Also write the HTML conversion page beside the file as
        ``<output_dir>/<id>_conversion.html``. Default is False.
    report_dir : str or os.PathLike, optional
        With ``report``, write the page to ``<report_dir>/<id>/`` instead of beside
        the file. Default is None.
    draft : bool, optional
        Mark the output as a draft, not an OG1 file — for a conversion run with no
        mission config, to see what the basestation files hold. The ``id`` (and so
        every file name) ends ``_draft``, a ``draft`` global says why, and
        ``Conventions`` drops ``OG-1.0``. Default is False.
    files : {"both", "og1", "full"}, optional
        Which files to write: both (default), the OG1 file only, or the full file
        only. The conversion page reads the full file, so ``report`` needs it; with
        ``"og1"`` the record is written beside the OG1 file. Ignored for a draft.

    Returns
    -------
    pathlib.Path
        The path of the written OG1 file, or of the full file when only that is
        written (and of the one file of a draft).

    Raises
    ------
    ValueError
        If ``raw_dir`` is not a directory, holds no basestation files, or is a root of
        ``SN/DATE`` missions; if ``files`` is not one of the three values, or is
        ``"og1"`` with ``report``; or as raised by :func:`convert`.
    FileExistsError
        If an output file or (with ``report``) the page exists and ``overwrite`` is
        False.
    MetadataError
        As raised by :func:`convert`.

    """
    if files not in {"both", "og1", "full"}:
        msg = f"files must be 'both', 'og1' or 'full', not {files!r}"
        raise ValueError(msg)
    if files == "og1" and report and not draft:
        msg = "the conversion page reads the full file; pass files='both' with report"
        raise ValueError(msg)
    missions = readers.discover_missions(str(raw_dir))
    if not missions:
        msg = f"no basestation files (pSSSDDDD*.nc) found in {raw_dir}"
        raise ValueError(msg)
    if readers.is_root(missions):
        msg = (
            f"{raw_dir} is a root of SN/DATE missions; convert one mission. Select one "
            "with readers.discover_missions and pass its path, or use process_missions."
        )
        raise ValueError(msg)

    first, last = dives if dives is not None else (None, None)
    datasets = readers.read_mission(str(raw_dir), first, last, repair=repair)
    record: dict = {}
    ds = convert(
        datasets,
        contributors=contributors,
        institutions=institutions,
        platform=platform,
        deployment=deployment,
        deployment_information=deployment_information,
        global_attributes=global_attributes,
        sensors=sensors,
        unit_corrections=unit_corrections,
        mode=mode,
        record=record,
    )
    if not draft:
        # What this run was given, so the page can set it against what the files hold:
        # the output cannot say which platform values came from the config.
        record["config"] = {
            "dives": list(dives) if dives is not None else None,
            "platform": {
                field: value
                for field, value in (platform or {}).items()
                if not _is_empty(value)
            },
            "deployment_id": None
            if _is_empty((deployment or {}).get("id"))
            else (deployment or {})["id"],
            "institutions": [dict(record_i) for record_i in institutions or ()],
        }
    if keep_variables:
        ds = _keep_variables(ds, list(keep_variables))
    if drop_variables:
        ds = _drop_variables(ds, list(drop_variables))
    if draft:
        ds.attrs["id"] = f"{ds.attrs['id']}_draft"
        ds.attrs["draft"] = vocabularies.DRAFT_NOTE
        writers.record_attribute_sources(ds.attrs, ["draft"], "derived")
        conventions = [
            part.strip()
            for part in str(ds.attrs.get("Conventions", "")).split(",")
            if part.strip() and not part.strip().startswith("OG-")
        ]
        ds.attrs["Conventions"] = ", ".join(conventions)

    output_dir = pathlib.Path(output_dir)
    og1_path = output_dir / f"{ds.attrs['id']}.nc"
    full_file_path = writers.full_path(og1_path)
    if draft:
        outputs = {og1_path: ds}
    else:
        outputs = {}
        if files in {"both", "og1"}:
            outputs[og1_path] = ds[og1_file_variables(ds)]
        if files in {"both", "full"}:
            outputs[full_file_path] = ds
    record_path = recorded_file(
        og1_path if og1_path in outputs else full_file_path,
        "og1" if draft else files,
    )
    page = writers.conversion_path(record_path, ".html")
    if report_dir is not None:
        page = pathlib.Path(report_dir) / writers.report_stem(record_path) / page.name
    targets = [*outputs, page] if report else list(outputs)
    if draft:
        # A draft run writes four files; none is replaced without overwrite, the
        # proposal least of all (the user is told to edit it in place).
        targets += [
            writers.conversion_path(og1_path, ".json"),
            writers.proposal_path(og1_path),
        ]
    if not overwrite:
        # Otherwise the sidecar is not checked: it belongs to its .nc, and one left
        # beside a missing .nc is stale and is replaced with it.
        for target in targets:
            if target.exists():
                raise FileExistsError(
                    errno.EEXIST,
                    "output exists; pass overwrite=True to replace it",
                    str(target),
                )
    output_dir.mkdir(parents=True, exist_ok=True)
    for out_path, ds_out in outputs.items():
        writers.write(
            ds_out,
            out_path,
            overwrite=overwrite,
            record=record if out_path == record_path else None,
        )
        _log.info("wrote %s", out_path)
    if report:
        # Lazy: reports.conversion imports this module at load time.
        from seagliderOG1.reports.conversion import render_conversion

        page.parent.mkdir(parents=True, exist_ok=True)
        page.write_text(render_conversion(record_path), encoding="utf-8")
        _log.info("wrote %s", page)
        from seagliderOG1.reports._pages import write_linked_pages

        for linked in write_linked_pages(record_path, page):
            _log.info("wrote %s", linked)
    return og1_path if og1_path in outputs else full_file_path


def name_mapping(list_of_datasets: Sequence[xr.Dataset]) -> pd.DataFrame:
    """Return the basestation-to-OG1 variable-name mapping for the given datasets.

    The table ``convert`` builds internally: one row per unique input variable
    with its OG1 name (empty when unmapped), instrument, dimensions and whether
    OG1 vocabulary attributes were found. Shows which basestation variables carry
    through to OG1 and which are dropped, without running a conversion.

    Parameters
    ----------
    list_of_datasets : sequence of xarray.Dataset
        Basestation datasets, as passed to :func:`convert`.

    Returns
    -------
    pandas.DataFrame
        Columns ``original_name``, ``OG1_name``, ``instrument``,
        ``instrument_type``, ``original_dimension`` and ``has_og1_attributes``.

    """
    if isinstance(list_of_datasets, xr.Dataset):
        msg = "name_mapping takes a sequence of datasets; pass a sequence, e.g. [ds]."
        raise TypeError(msg)
    mapping, _ = _pipeline.og1_name_mapping(list(list_of_datasets))
    return mapping


def process_dataset(
    ds1_base: xr.Dataset,
    og1_mapping: pd.DataFrame,
    time_variables: dict[str, list[str]],
    name_lookup: pd.Series | None = None,
    unit_corrections: Mapping[str, Mapping[str, object]] | None = None,
) -> tuple[
    xr.Dataset,  # Processed dataset with renamed variables, assigned attributes, and additional information
    list[str],  # List of warnings related to attribute assignments
    pd.DataFrame,  # Dataset containing variables starting with 'sg_cal'
]:
    """Process a dataset by performing a series of transformations and extractions.

    Parameters
    ----------
    ds1_base : xarray.Dataset
        The input dataset from a basestation file, containing various attributes and variables.
    og1_mapping : pandas.DataFrame
        Mapping of original basestation variable names to OG1 variable names.
    time_variables : dict[str, list[str]]
        A dictionary mapping dimension names to lists of time variables.
    name_lookup : pandas.Series or None, optional
        Precomputed ``original_name`` -> ``OG1_name`` lookup. Built from
        ``og1_mapping`` when None; :func:`convert` passes it in so it is not
        rebuilt per dive. Default is None.
    unit_corrections : collections.abc.Mapping, optional
        Units-label corrections keyed by basestation variable name, already merged
        from the package defaults and the mission block by :func:`convert`. Passed to
        :func:`apply_og1_vocabulary`. When None, the package defaults are used. Default is None.

    Returns
    -------
    tuple
        A tuple containing:
        - ds_new (xarray.Dataset): The processed dataset with renamed variables, assigned attributes,
          converted units, and additional information such as GPS info and dive number.
        - attr_warnings (list[str]): A list of warnings related to attribute assignments.
        - og1_mapping (pd.DataFrame): A DataFrame containing the mapping of original variable names to OG1 variable names.

    Notes
    -----
    - The function performs the following steps:
        1. Handles and splits the inputs:
            - Extracts the dive number from the attributes.
            - Splits the dataset by unique dimensions.
            - Extracts the gps_info from the split dataset.
            - Extracts variables starting with 'sg_cal' (originally from sg_calib_constants.m).
        2. Renames the dataset dimensions, coordinates, and variables according to OG1:
            - Extracts and renames dimensions for 'sg_data_point' (N_MEASUREMENTS).
            - Renames variables according to the OG1 vocabulary.
            - Assigns variable attributes according to OG1 and logs warnings for conflicts.
            - Converts units in the dataset (e.g., cm/s to m/s) where possible.
            - Converts QC flags to int8.
        3. Adds new variables:
            - Adds GPS info as LATITUDE_GPS, LONGITUDE_GPS, and TIME_GPS onto each fix's existing data point (one data point per fix; no duplicate timestamps).
            - Adds the divenum as a variable of length N_MEASUREMENTS.
            - Adds the PROFILE_NUMBER (odd for dives, even for ascents).
            - Adds PHASE and PHASE_QC from the state table, G&C events, GPS fixes or pressure (see tools.add_phase).
            - Adds the DEPTH_Z with positive up.
        4. Returns the processed dataset, attribute warnings, and categorized datasets.

    - The function sorts the dataset by TIME and may exhibit undesired behavior if there are not two surface GPS fixes before a dive.

    """
    # Check if the dataset has 'LONGITUDE' as a coordinate
    ds1_base = _pipeline._validate_coords(ds1_base)
    if ds1_base is None or len(ds1_base.variables) == 0:
        return (
            xr.Dataset(),
            [],
        )
    ds1_base = _pipeline._absolute_state_times(ds1_base)
    # Split the dataset by unique dimensions
    split_ds = tools.split_by_unique_dims(ds1_base)

    # merge the split datasets along the time dimension using the OG1 mapping and specified dimensions to merge
    merged_ds = _pipeline.merge_datasets_along_time(split_ds, time_variables)
    # Rename variables and attributes to OG1 vocabulary
    # -------------------------------------------------------------------
    # Use variables with dimension 'sg_data_point'
    # Must be after split_ds
    # map the original variable names to the OG1 variable names, and get the instrument type for each variable

    ds_new = apply_og1_vocabulary(
        merged_ds,
        og1_mapping,
        name_lookup=name_lookup,
        unit_corrections=unit_corrections,
    )

    # Add new variables to the dataset (GPS, dive_number, PROFILE_NUMBER, PHASE)
    # -----------------------------------------------------------------------
    # Add the gps_info to the dataset
    # Must be after split_by_unique_dims and after rename_dimensions
    ds_gps = split_ds[("gps_info",)]
    ds_new = add_gps_info_to_dataset(ds_new, ds_gps)
    # dive_number per dive; PROFILE_NUMBER is set once, from PHASE, over the whole mission
    # (tools.add_profiles).
    ds_new = tools.add_dive_number(ds_new, ds1_base.attrs["dive_number"])
    # Assign DEPTH_Z to the dataset where positive is up.
    ds_new = tools.add_depth(ds_new)

    VARIABLES_TO_DROP = vocabularies.VARIABLES_TO_DROP
    vars_present_to_remove = [
        var for var in VARIABLES_TO_DROP if var in ds_new.variables
    ]

    # Drop them
    ds_new = ds_new.drop_vars(vars_present_to_remove)
    if vars_present_to_remove:
        _log.warning(f"Variables removed from dataset: {vars_present_to_remove}")
    else:
        _log.info("No variables needed to be removed from the dataset.")

    attr_warnings: list[str] = []
    return ds_new, attr_warnings


def apply_og1_vocabulary(
    ds: xr.Dataset,
    og1_mapping: pd.DataFrame,
    name_lookup: pd.Series | None = None,
    unit_corrections: Mapping[str, Mapping[str, object]] | None = None,
) -> xr.Dataset:
    """Standardize a dataset using OG1 names, attributes, and units.

    Retain all variables, including QC variables. Variables without an OG1
    name keep their original names. Preserve source attributes unless
    replaced by OG1 vocabulary attributes.

    Preserve variable dimensions, renaming ``sg_data_point`` to its OG1
    dimension name. Retain existing coordinates and mark available OG1
    longitude, latitude, depth, and time variables as coordinates.

    Convert units when source and target units are available, standardize
    renamed QC flags, and encode OG1 time.

    Parameters
    ----------
    ds : xarray.Dataset
        Input dataset.
    og1_mapping : pandas.DataFrame
        Mapping containing ``original_name`` and ``OG1_name``.
    name_lookup : pandas.Series or None, optional
        Precomputed ``original_name`` -> ``OG1_name`` lookup. Built from
        ``og1_mapping`` when None. Default is None.
    unit_corrections : collections.abc.Mapping, optional
        Units-label corrections keyed by basestation variable name, ``{"from", "to"}``
        each (already merged from the package defaults and the mission block by
        :func:`convert`). When None, :data:`vocabularies.basestation_unit_corrections` is
        used. Default is None.

    Returns
    -------
    xarray.Dataset
        Standardized dataset retaining variables without OG1 mappings.
    """
    dsa = ds.copy(deep=True)

    if name_lookup is None:
        name_lookup = og1_mapping.set_index("original_name")["OG1_name"]

    if unit_corrections is None:
        unit_corrections = vocabularies.basestation_unit_corrections

    unassigned_variables = []
    variables_without_og1_attributes = []
    output_names = {}
    mapped_variables = set()
    # Accumulate the conversion_units record across the variable loop and serialise once;
    # a per-variable json round-trip of the growing dict would be O(variables^2) per dive.
    conversion_ledger: dict[str, list] = {}

    # Determine output names for every variable, including QC variables.
    for original_name in ds.variables:
        og1_name = name_lookup.get(original_name)

        # Derive a QC name from a mapped parent when no explicit entry exists.
        if (og1_name is None or pd.isna(og1_name)) and original_name.lower().endswith(
            "_qc"
        ):
            parent_name = original_name[:-3]
            parent_og1_name = name_lookup.get(parent_name)

            if (
                parent_name in ds.variables
                and parent_og1_name is not None
                and pd.notna(parent_og1_name)
            ):
                og1_name = f"{parent_og1_name}_QC"

        if og1_name is None or pd.isna(og1_name):
            output_names[original_name] = original_name
            unassigned_variables.append(original_name)
        else:
            output_names[original_name] = str(og1_name)
            mapped_variables.add(original_name)

    # Prevent renaming from overwriting another retained variable.
    if len(set(output_names.values())) != len(output_names):
        raise ValueError("OG1 mappings create duplicate output variable names.")

    rename_map = {
        original_name: output_name
        for original_name, output_name in output_names.items()
        if original_name != output_name
    }

    if rename_map:
        dsa = dsa.rename_vars(rename_map)

    # Record each variable's basestation name, so an unmapped variable is visible in
    # the file (its original_name equals its own OG1 name) rather than inferred from
    # the absence of the attribute. Coordinates are included. original_dimension is
    # set only where the dimension changed (merged variables), in _pipeline.
    for original_name, output_name in output_names.items():
        dsa[output_name].attrs["original_name"] = original_name

    # Rename dimensions without changing the shapes of their variables.
    dimension_renames = {
        dimension: vocabularies.DIMENSION_RENAMES[dimension]
        for dimension in dsa.dims
        if dimension in vocabularies.DIMENSION_RENAMES
        and vocabularies.DIMENSION_RENAMES[dimension] != dimension
    }

    if dimension_renames:
        dsa = dsa.rename_dims(dimension_renames)

    for original_name in ds.variables:
        output_name = output_names[original_name]

        # Unmapped variables retain their values and attributes unchanged, except that
        # a raw instrument count with no units is labelled as counts, and a basestation
        # units mislabel is corrected on the passed-through variable too (same label fix
        # as a mapped variable; the value is not changed).
        if original_name not in mapped_variables:
            if _is_raw_count(original_name, ds[original_name].attrs):
                dsa[output_name].attrs["units"] = vocabularies.RAW_COUNT_UNITS
            correction = unit_corrections.get(original_name)
            raw_units = ds[original_name].attrs.get("units")
            if correction is not None and _apply_label_correction(
                dsa[output_name].attrs, correction, raw_units
            ):
                _warn_once(
                    _UNIT_CORRECTED,
                    output_name,
                    "units on %r set to %r by a correction (label as written: %r)",
                    output_name,
                    correction["to"],
                    raw_units,
                )
            _canonical_passthrough_units(dsa, output_name, conversion_ledger)
            continue

        og1_attributes = vocabularies.vocab_attrs.get(
            output_name,
            {},
        ).copy()

        if not og1_attributes:
            variables_without_og1_attributes.append(output_name)

        # Source attributes provide defaults; OG1 attributes take precedence.
        attributes = ds[original_name].attrs.copy()
        attributes.update(og1_attributes)
        name_note = next(
            (
                note
                for key, note in vocabularies.VARIABLE_NAME_NOTES.items()
                if original_name == key or original_name.endswith(f"_{key}")
            ),
            None,
        )
        if name_note:
            comment = attributes.get("comment")
            attributes["comment"] = f"{comment}; {name_note}" if comment else name_note
        if "units" not in attributes and _is_raw_count(
            original_name, ds[original_name].attrs
        ):
            attributes["units"] = vocabularies.RAW_COUNT_UNITS

        _to_canonical_units(
            ds,
            original_name,
            output_name,
            dsa,
            attributes,
            og1_attributes,
            unit_corrections,
            conversion_ledger,
        )
        _sigma_from_full_density(
            dsa, output_name, attributes, og1_attributes, conversion_ledger
        )

        dsa[output_name].attrs = attributes

        # Standardize mapped QC variables, including derived QC mappings.
        if original_name.lower().endswith("_qc") or output_name.upper().endswith("_QC"):
            dsa = tools.convert_qc_flags(dsa, output_name)

    # One serialisation of the accumulated conversion record, after the loop.
    if conversion_ledger:
        dsa.attrs["conversion_units"] = json.dumps(conversion_ledger)

    if unassigned_variables:
        _log.debug(
            "Variables retained with their original names: %s",
            sorted(set(unassigned_variables)),
        )
    else:
        _log.debug("All variables have an assigned OG1 name.")

    if variables_without_og1_attributes:
        _log.debug(
            "OG1 variables retained without vocabulary attributes: %s",
            sorted(set(variables_without_og1_attributes)),
        )

    coordinate_names = [
        name
        for name in ("LONGITUDE", "LATITUDE", "DEPTH", "TIME")
        if name in dsa.variables
    ]

    if coordinate_names:
        dsa = dsa.set_coords(coordinate_names)

    if "TIME" in dsa.variables:
        dsa = tools.encode_times_og1(dsa)

    # Optimize dtypes after concatenating datasets in convert.
    return dsa


def extract_variables(ds: xr.Dataset) -> tuple[xr.Dataset, xr.Dataset, xr.Dataset]:
    """Split variables from the basestation file that have no dimensions into categorized datasets.

    This function further processes the variables from the basestation file that had no dimensions.
    It categorizes them based on their prefixes or characteristics into three groups:
    variables from `sg_calib_constants`, log files, and other mission/dive-specific values.

    Parameters
    ----------
    ds : xarray.Dataset
        The input dataset. This function is designed to work on variables from the basestation
        file that had no dimensions, typically after being processed by `split_by_unique_dims`.

    Returns
    -------
    tuple of (xarray.Dataset, xarray.Dataset, xarray.Dataset)
        A tuple containing three xarray Datasets:
        - sg_cal : xarray.Dataset
            Dataset containing variables starting with 'sg_cal_' (originally from `sg_calib_constants.m`).
            The variables are renamed to remove the 'sg_cal_' prefix, so they can be accessed directly
            (e.g., `sg_cal.hd_a`).
        - dc_log : xarray.Dataset
            Dataset containing variables starting with 'log_'. These variables are typically from log files.
        - dc_other : xarray.Dataset
            Dataset containing other mission/dive-specific values. This includes depth-averaged currents
            and other variables like `magnetic_variation`.

    """
    sg_cal_vars = {var: ds[var] for var in ds.variables if var.startswith("sg_cal")}
    divecycle_other = {
        var: ds[var] for var in ds.variables if not var.startswith("sg_cal")
    }
    dc_log_vars = {var: ds[var] for var in divecycle_other if var.startswith("log_")}
    divecycle_other = {
        var: data for var, data in divecycle_other.items() if not var.startswith("log_")
    }

    # Create a new dataset with these variables, renaming to remove the leading 'sg_cal_'
    sg_cal = xr.Dataset(
        {var.replace("sg_cal_", ""): data for var, data in sg_cal_vars.items()}
    )
    dc_other = xr.Dataset(divecycle_other)
    dc_log = xr.Dataset(dc_log_vars)

    return sg_cal, dc_log, dc_other


def _missing_scalar(value: object) -> bool:
    """Return True when ``value`` is a NaN float or a NaT datetime (a missing cell)."""
    if isinstance(value, np.datetime64):
        return bool(np.isnat(value))
    if isinstance(value, float | np.floating):
        return bool(np.isnan(value))
    return False


def _carries_only(ds: xr.Dataset, later: int, kept: int) -> bool:
    """Return True when data point ``later`` carries nothing beyond data point ``kept``.

    Every variable on ``N_MEASUREMENTS`` is either missing at ``later`` or equal to ``kept``
    (``dive_number`` excepted, since the two copies belong to adjacent dives). Used to confirm
    a re-logged boundary GPS fix can be dropped without losing any other data.
    """
    for name, var in ds.variables.items():
        if var.dims != ("N_MEASUREMENTS",) or name == "dive_number":
            continue
        values = var.values
        vi, vj = values[later], values[kept]
        if _missing_scalar(vi) or vi == vj:
            continue
        return False
    return True


def _dedup_boundary_gps(ds: xr.Dataset) -> xr.Dataset:
    """Drop a GPS fix re-logged at a dive boundary (the same fix in two adjacent dive files).

    The end-of-dive-N surfacing fix is written again as dive N+1's start fix, so after the
    mission concat the two copies sit at the same ``TIME`` with the same position. The earlier
    copy (dive N's, which owns the surfacing) is kept and the later dropped. Only GPS-fix data
    points (finite ``TIME_GPS``) that tie on ``TIME`` with equal ``LATITUDE_GPS`` and
    ``LONGITUDE_GPS`` are removed; a fix sharing a time with a real sample, or distinct fixes,
    are left. Within-dive exact repeats are already dropped earlier, in the merge.

    Each dropped fix is recorded in the ``conversion_dropped_gps_fixes`` global (JSON list of
    ``{time, dive}``, ``dive`` being the later dive it was removed from), so the phase page can
    still draw that dive's leading surface fix even though its own data no longer carries it.

    Parameters
    ----------
    ds : xarray.Dataset
        The concatenated mission dataset, sorted by ``TIME``.

    Returns
    -------
    xarray.Dataset
        ``ds`` with a re-logged boundary fix removed, or unchanged when there is none.
    """
    if "TIME_GPS" not in ds.variables:
        return ds
    t = ds["TIME"].values.astype("datetime64[ns]").astype("int64")
    is_fix = ~np.isnat(ds["TIME_GPS"].values)
    lat = np.asarray(ds["LATITUDE_GPS"].values, dtype="float64")
    lon = np.asarray(ds["LONGITUDE_GPS"].values, dtype="float64")
    # A later GPS fix that ties on TIME with the previous one and repeats its position is a
    # boundary copy. Adjacent comparison is enough: the per-dive merge already puts everything
    # at one second onto one data point, so only the two cross-dive copies tie at a boundary.
    candidate = np.zeros(t.size, dtype=bool)
    candidate[1:] = (
        (t[1:] == t[:-1])
        & is_fix[1:]
        & is_fix[:-1]
        & (lat[1:] == lat[:-1])
        & (lon[1:] == lon[:-1])
    )
    if not candidate.any():
        return ds
    # Drop a candidate only when its data point carries nothing but the repeated fix, so the
    # drop loses nothing; otherwise keep both and warn (a duplicate timestamp then remains).
    times_ns = ds["TIME"].values.astype("datetime64[ns]")
    dive = ds["dive_number"].values if "dive_number" in ds.variables else None
    drop = np.zeros(t.size, dtype=bool)
    records = []
    for i in np.flatnonzero(candidate):
        if not _carries_only(ds, int(i), int(i) - 1):
            _log.warning(
                "GPS fix at %s is re-logged at a dive boundary but its data point carries "
                "more than the fix; keeping both (a duplicate timestamp remains).",
                np.datetime_as_string(times_ns[i], unit="s"),
            )
            continue
        drop[i] = True
        records.append(
            {
                "time": str(np.datetime_as_string(times_ns[i], unit="ns")),
                "dive": int(dive[i])
                if dive is not None and np.isfinite(dive[i])
                else None,
            }
        )
    if not drop.any():
        return ds
    _log.info("Dropped %d GPS fix(es) re-logged at a dive boundary.", int(drop.sum()))
    ds = ds.isel(N_MEASUREMENTS=~drop)
    ds.attrs["conversion_dropped_gps_fixes"] = json.dumps(records)
    return ds


def add_gps_info_to_dataset(ds: xr.Dataset, gps_ds: xr.Dataset) -> xr.Dataset:
    """Attach each GPS fix's position and time to its existing data point.

    The ``gps_info`` records are already on the shared ``TIME`` axis: the merge folds each
    fix onto ``N_MEASUREMENTS`` (``gps_info`` maps to ``log_gps_time`` in the time-variable
    map), carrying the raw ``log_gps_*`` fields. This writes the OG1 ``LATITUDE_GPS``,
    ``LONGITUDE_GPS`` and ``TIME_GPS`` onto that same data point, and fills the fix's
    ``LATITUDE``/``LONGITUDE`` where they are NaN. ``DEPTH`` stays missing: no pressure was
    measured at the fix. It does not append a second data point per fix.

    Appending a copy per fix duplicated the fix ``TIME`` -- one gps_info data point carrying
    ``log_gps_*`` and one appended copy carrying ``*_GPS`` at the same instant -- which left
    ``TIME`` non-strictly-increasing and broke time-indexed reads (``sel(TIME=)``,
    ``swap_dims``, resampling) on the non-unique index. One data point per fix removes the
    duplicate while keeping every field: the engineering ``log_gps_*`` stay, and the OG1
    ``*_GPS`` and the surface position now sit on the same data point.

    ``TIME_GPS`` is taken from the raw ``log_gps_time`` in ``gps_ds``, not from the merged
    ``TIME``: :func:`merge_datasets_along_time` shifts a repeated timestamp by +0.5 s, so the
    merged ``TIME`` of a shifted fix is a time the GPS never recorded. Taking the raw value
    keeps ``TIME_GPS`` equal to its declared source; a shifted fix then reads 0.5 s before its
    ``TIME``, which is the clock the GPS actually recorded.

    Parameters
    ----------
    ds : xarray.Dataset
        The merged dataset on ``N_MEASUREMENTS`` after dimension/variable renaming. Holds the
        folded ``log_gps_lat``/``log_gps_lon`` and the ``LATITUDE``, ``LONGITUDE``, ``DEPTH``
        and ``TIME`` coordinates.
    gps_ds : xarray.Dataset
        The ``gps_info`` split. Supplies the raw ``log_gps_time`` for ``TIME_GPS`` (the merged
        axis has consumed and possibly shifted it) and is the call-site guard that the file
        has GPS (``split_by_unique_dims`` raises earlier when it does not).

    Returns
    -------
    xarray.Dataset
        ``ds`` with ``LATITUDE_GPS``, ``LONGITUDE_GPS`` and ``TIME_GPS`` added and each fix's
        ``LATITUDE``/``LONGITUDE`` filled where it was NaN (``DEPTH`` stays missing). No data points are
        appended, so ``TIME`` keeps the merge's order and gains no duplicate timestamps at the
        fixes.

    Raises
    ------
    ValueError
        If ``log_gps_lat``/``log_gps_lon`` are absent from ``ds``, or are present but no fix
        has both finite: the ``gps_info`` records did not fold onto ``TIME`` as expected, so
        there is no data point to attach a fix to. Raised rather than falling back to
        appending, which would silently reinstate the duplicate timestamps.

    """
    if "log_gps_lat" not in ds.variables or "log_gps_lon" not in ds.variables:
        msg = (
            "add_gps_info_to_dataset: 'log_gps_lat'/'log_gps_lon' are not on the merged "
            "dataset, so the gps_info records did not fold onto the TIME axis; cannot place "
            "GPS fixes."
        )
        raise ValueError(msg)

    n = ds.sizes["N_MEASUREMENTS"]
    lat = np.asarray(ds["log_gps_lat"].values, dtype="float64")
    lon = np.asarray(ds["log_gps_lon"].values, dtype="float64")
    # A fix data point has a finite latitude AND longitude; a partial fix (one missing) is not
    # placed. Exact selection (LATITUDE_GPS is log_gps_lat), so no time-matching is needed.
    mask = np.isfinite(lat) & np.isfinite(lon)
    if not mask.any():
        msg = (
            "add_gps_info_to_dataset: log_gps_lat/log_gps_lon are on the dataset but no fix "
            "has both finite; the gps_info merge produced no GPS data point to attach to."
        )
        raise ValueError(msg)

    # The merge drops exact-duplicate records (a fix logged twice at one second); drop them from
    # the raw gps_info records the same way, so the raw fix times line up one-to-one with the
    # merged fix points. Without this the counts differ and TIME_GPS falls back to the merged
    # (possibly shifted) time -- the provenance problem again.
    (gps_dim,) = gps_ds["log_gps_lat"].dims
    raw_exact = _pipeline._exact_duplicate_rows(gps_ds, gps_dim)
    if raw_exact.any():
        gps_ds = gps_ds.isel({gps_dim: ~raw_exact})

    # TIME_GPS is the raw recorded fix clock, from the gps_info split, so the variable matches
    # its declared source (log_gps_time). It is NOT the merged TIME: merge_datasets_along_time
    # shifts a repeated timestamp by +0.5 s (_pipeline), so a shifted fix's merged TIME is a
    # time the GPS never recorded. GPS fixes are seconds apart, so the shift never reorders
    # them -- the fixes in TIME order on the axis line up with the raw fix times sorted
    # ascending.
    raw_lat = np.asarray(gps_ds["log_gps_lat"].values, dtype="float64")
    raw_lon = np.asarray(gps_ds["log_gps_lon"].values, dtype="float64")
    raw_keep = np.isfinite(raw_lat) & np.isfinite(raw_lon)
    raw_times = np.sort(
        np.asarray(gps_ds["log_gps_time"].values, dtype="datetime64[ns]")[raw_keep]
    )
    fix_positions = np.flatnonzero(mask)
    time_gps = np.full(n, np.datetime64("NaT", "ns"))
    if fix_positions.size == raw_times.size:
        time_gps[fix_positions] = raw_times
    else:
        # The merge did not fold the fixes one-to-one. Fall back to the merged TIME so TIME_GPS
        # is still populated, and warn loudly: a count mismatch is a merge defect.
        _log.warning(
            "GPS fixes on the time axis (%d) differ from gps_info records (%d); TIME_GPS "
            "falls back to the merged time axis (which the duplicate-timestamp shift may have "
            "moved). The merge dropped or duplicated GPS records.",
            fix_positions.size,
            int(raw_times.size),
        )
        time_gps[mask] = np.asarray(ds["TIME"].values, dtype="datetime64[ns]")[mask]

    # Fill the fix's position onto its gps_info data point, but only where the merged value is
    # NaN: a fix sharing a timestamp with a real sample must not have that sample's
    # LATITUDE/LONGITUDE overwritten. DEPTH is not filled: no pressure was measured at the fix,
    # so its depth is unknown, not 0.
    def _fill_nan(name: str, source: np.ndarray) -> xr.DataArray:
        arr = np.array(ds[name].values, copy=True)
        here = mask & np.isnan(arr)
        arr[here] = source[here].astype(arr.dtype)
        return ds[name].copy(data=arr)

    ds = ds.assign_coords(
        LATITUDE=_fill_nan("LATITUDE", lat),
        LONGITUDE=_fill_nan("LONGITUDE", lon),
    )

    # The OG1 GPS variables, finite only on the fix data points.
    lat_gps = np.where(mask, lat, np.nan)
    lon_gps = np.where(mask, lon, np.nan)

    # dict(...) so setting the ledger attr below does not mutate the shared vocab table.
    ds["LATITUDE_GPS"] = (
        ["N_MEASUREMENTS"],
        lat_gps,
        dict(vocabularies.vocab_attrs["LATITUDE_GPS"]),
        {"dtype": ds["LATITUDE"].dtype},
    )
    ds["LONGITUDE_GPS"] = (
        ["N_MEASUREMENTS"],
        lon_gps,
        dict(vocabularies.vocab_attrs["LONGITUDE_GPS"]),
        {"dtype": ds["LONGITUDE"].dtype},
    )
    ds["TIME_GPS"] = (
        ["N_MEASUREMENTS"],
        time_gps,
        dict(vocabularies.vocab_attrs["TIME_GPS"]),
        {"dtype": ds["TIME"].dtype},
    )
    # Record each GPS variable's basestation source for the conversion ledger; the
    # transient attr is consumed into conversion_derived_variables before the file is
    # written (see convert) and never reaches the output.
    ds["LATITUDE_GPS"].attrs[_DERIVED_SOURCES_ATTR] = json.dumps(["log_gps_lat"])
    ds["LONGITUDE_GPS"].attrs[_DERIVED_SOURCES_ATTR] = json.dumps(["log_gps_lon"])
    ds["TIME_GPS"].attrs[_DERIVED_SOURCES_ATTR] = json.dumps(["log_gps_time"])
    # Their source dimension, as every merged variable carries, so they group with
    # gps_info. No original_name: a derived variable names its sources in the ledger.
    for name in ("LATITUDE_GPS", "LONGITUDE_GPS", "TIME_GPS"):
        ds[name].attrs["original_dimension"] = "gps_info"
    return ds


##-----------------------------------------------------------------------------------------
## Editing attributes
##-----------------------------------------------------------------------------------------
def update_dataset_attributes(
    ds: xr.Dataset,
    people: Sequence[dict] | None = None,
    institutions: Sequence[dict] | None = None,
) -> tuple[dict[str, object], dict[str, str]]:
    """Update the attributes of the dataset based on the provided attribute input.

    Processes contributor information, time attributes, and applies OG1
    global attribute vocabulary in the correct order.

    Parameters
    ----------
    ds : xarray.Dataset
        The input dataset whose attributes need to be updated.
    people : sequence of dict, optional
        Config contributor records to merge with the dataset's own. Default is None.
    institutions : sequence of dict, optional
        Config institution records to merge with the dataset's own. Default is None.

    Returns
    -------
    ordered_attributes : dict
        The ordered attributes with updated values.
    sources : dict of str to str
        Each attribute name mapped to its source for the conversion ledger
        (``package``, ``mixed``, ``derived``, ``renamed`` or ``basestation``).

    """
    attr_as_is = vocabularies.global_attrs["attr_as_is"]
    attr_to_add = vocabularies.global_attrs["attr_to_add"]
    attr_to_rename = vocabularies.global_attrs["attr_to_rename"]
    ATTRIBUTE_ORDER = vocabularies.ATTRIBUTE_ORDER

    # Extract creators and contributors and institution, then reformulate strings
    contrib_attrs = get_contributors(ds, people=people, institutions=institutions)

    # Extract time attributes and reformat basic time strings
    time_attrs = get_time_attributes(ds)

    # Rename some
    renamed_attrs = extract_attr_to_rename(ds, attr_to_rename)

    # Attributes to keep
    keep_attrs = extract_attr_to_keep(ds, attr_as_is)

    # Combine all attributes (last-writer-wins). attr_to_add is applied first and
    # last, so a package constant wins over a file/contributor value of the same name.
    new_attributes = {
        **attr_to_add,
        **contrib_attrs,
        **time_attrs,
        **renamed_attrs,
        **keep_attrs,
        **attr_to_add,
    }

    # Record each attribute's source for the conversion ledger, in the same
    # last-writer-wins order. Contributor/institution attributes are a blend of the
    # mission config and the files, so they are "mixed", never guessed at one source.
    sources: dict[str, str] = {}
    for group, label in (
        (attr_to_add, "package"),
        (contrib_attrs, "mixed"),
        (time_attrs, "derived"),
        (renamed_attrs, "renamed"),
        (keep_attrs, "basestation"),
        (attr_to_add, "package"),
    ):
        for key in group:
            sources[key] = label

    # Reorder attributes according to vocabularies.ATTRIBUTE_ORDER
    ordered_attributes = {
        attr: new_attributes[attr] for attr in ATTRIBUTE_ORDER if attr in new_attributes
    }

    # Add any remaining attributes that were not in the ATTRIBUTE_ORDER list
    for attr in new_attributes:
        if attr not in ordered_attributes:
            ordered_attributes[attr] = new_attributes[attr]

    return ordered_attributes, sources


def get_contributors(
    ds: xr.Dataset,
    people: Sequence[dict] | None = None,
    institutions: Sequence[dict] | None = None,
) -> dict[str, str]:
    """Build OG1 contributor and institution attributes.

    Contributors and institutions already on the dataset (``creator_*``,
    ``contributor_*`` and the basestation ``institution`` string, the last only when
    the config gives no ``institutions``) are parsed into records, the mission
    config's ``people`` and ``institutions`` are appended,
    duplicates are consolidated on (name, role) with empty-role fill-in,
    institutions are resolved against the EDMO registry, and everything is
    formatted once into aligned comma-separated lists. No role or EDMO id is ever
    invented; gaps are warned.

    Parameters
    ----------
    ds : xarray.Dataset
        Dataset carrying the source contributor/institution attributes.
    people : sequence of dict, optional
        Config contributor records (``name``, ``role`` and optional ``email``,
        ``orcid``). Default is None.
    institutions : sequence of dict, optional
        Config institution records (``name``, ``role`` and optional ``id``).
        Default is None.

    Returns
    -------
    dict of str to str
        The ``contributor_*`` and ``contributing_institutions*`` attributes.

    """
    config_people = [
        {
            "name": person.get("name", ""),
            "email": person.get("email", "") or "",
            "id": contributors.canonical_orcid(person.get("orcid")),
            "role": person.get("role", "") or "",
        }
        for person in (people or [])
    ]
    merged_people = contributors.consolidate(
        contributors.parse_contributors(ds.attrs) + config_people
    )
    for person in merged_people:
        if not (person.get("role") or ""):
            warnings.warn(
                f"no role for contributor {person.get('name')!r}; set one in the "
                "mission config (contributors: - name: ... role: ...).",
                stacklevel=2,
            )
    if not any(
        contributors.canonical_role(person.get("role")) == "PI"
        for person in merged_people
    ):
        warnings.warn(
            "no contributor has the role PI; OG1 requires a principal investigator.",
            stacklevel=2,
        )

    file_institutions = contributors.parse_institutions(ds.attrs)
    # The basestation institution global is free text (a postal address on sg005) with no
    # role. With config institutions it is dropped: kept, it is a role-less second record
    # unless both names resolve to the same registry entry. The conversion page suggests
    # its registry match for the config instead (institution_from_file).
    if "institution" in ds.attrs and not institutions:
        file_institutions = [
            {"name": ds.attrs["institution"], "role": "", "id": ""},
            *file_institutions,
        ]
    config_institutions = [
        {
            "name": institution.get("name", ""),
            "role": institution.get("role", "") or "",
            "id": institution.get("id"),
        }
        for institution in (institutions or [])
    ]
    merged_institutions = contributors.consolidate(
        contributors.enrich_institutions(file_institutions + config_institutions)
    )
    if not any(
        contributors.canonical_role(institution.get("role")) == "Operator"
        for institution in merged_institutions
    ):
        warnings.warn(
            "no institution has the role Operator; OG1 requires an operating "
            "institution.",
            stacklevel=2,
        )

    attributes_dict: dict[str, str] = {}
    attributes_dict.update(contributors.format_contributors(merged_people))
    attributes_dict.update(contributors.format_institutions(merged_institutions))
    return attributes_dict


def get_time_attributes(ds: xr.Dataset) -> dict[str, str]:
    """Extract and clean time-related attributes from the dataset.

    Converts various time formats to OG1-standard YYYYMMDDTHHMMSS format
    and adds date_modified timestamp.

    Parameters
    ----------
    ds : xarray.Dataset
        The input dataset containing various attributes.

    Returns
    -------
    dict
        A dictionary containing cleaned time-related attributes.

    """
    time_attrs = {}
    # time_coverage_start/end are recomputed authoritatively in convert from the
    # concatenated TIME. time_coverage_start also seeds the start_date fallback
    # below, so it is needed here; the per-dive time_coverage_end is overwritten
    # there and otherwise unused.
    time_attr_list = [
        "time_coverage_start",
        "time_coverage_end",
        "start_time",
    ]
    for attr in time_attr_list:
        if attr in ds.attrs:
            val1 = ds.attrs[attr]
            if isinstance(val1, (int, float)):
                val1 = datetime.fromtimestamp(val1, tz=UTC).strftime("%Y%m%dT%H%M%S")
            if isinstance(val1, str) and ("-" in val1 or ":" in val1):
                val1 = _pipeline._clean_time_string(val1)
            time_attrs[attr] = val1
    # UTC, as every other time the package writes (enrich, history lines).
    time_attrs["date_modified"] = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")

    # Handle start_date attribute
    if "start_time" in time_attrs:
        time_attrs["start_date"] = time_attrs.pop("start_time")
    if "start_date" not in time_attrs:
        time_attrs["start_date"] = time_attrs["time_coverage_start"]

    # date_created (ACDD) is the creation date of *this* OG1 file, so it is the
    # conversion time, not whatever the basestation file recorded. It must not be in
    # attr_as_is (OG1_global_attributes.yaml): kept attributes are merged after these
    # and would put the basestation's date back.
    time_attrs["date_created"] = time_attrs["date_modified"]

    return time_attrs


def extract_attr_to_keep(
    ds1: xr.Dataset, attr_as_is: list[str] = vocabularies.global_attrs["attr_as_is"]
) -> dict[str, str]:
    """Extract attributes to retain unchanged.

    Parameters
    ----------
    ds1 : xarray.Dataset
        Source dataset.
    attr_as_is : list
        Attribute names to retain without modification.

    Returns
    -------
    dict
        Retained attributes.

    """
    retained_attrs = {}

    # Retain attributes based on attr_as_is
    for attr in attr_as_is:
        if attr in ds1.attrs:
            retained_attrs[attr] = ds1.attrs[attr]

    return retained_attrs


def extract_attr_to_rename(
    ds1: xr.Dataset,
    attr_to_rename: dict[str, str] = vocabularies.global_attrs["attr_to_rename"],
) -> dict[str, str]:
    """Extract and rename attributes according to OG1 vocabulary.

    Parameters
    ----------
    ds1 : xarray.Dataset
        Source dataset.
    attr_to_rename : dict
        Mapping of new_name: old_name for attribute renaming.

    Returns
    -------
    dict
        Renamed attributes.

    """
    renamed_attrs = {}
    # Rename attributes based on values_to_rename
    for new_attr, old_attr in attr_to_rename.items():
        if old_attr in ds1.attrs:
            renamed_attrs[new_attr] = ds1.attrs[old_attr]

    return renamed_attrs
