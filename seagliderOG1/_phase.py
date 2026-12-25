"""Assign the OG1 ``PHASE`` from what the Seaglider recorded it did.

Three signals, in order of precedence, per dive:

1. the glider's state table (``gc_state_state``, basestation 2.10 and later): each state
   sets the phase from its time to the next state's;
2. the guidance-and-control (G&C) events (``gc_st_secs``, ``gc_end_secs``, ``gc_vbd_ctl``),
   for files without a state table: the apogee is the G&C event that moves the VBD to
   zero, descent before it, ascent after;
3. pressure, for files with neither: descent up to the pressure maximum, ascent after.

GPS fixes are surfacing (3) in every case. Each transition the OG1 phase translation table's
Seaglider column names sets its phase from its begin state until the next named transition;
pairs the table does not list are ignored. The state names and codes are the
basestation's. No
transition (7) is assigned. Commands (``log_D_*``, ``log_LOITER_*``) are not used. No
quality control is applied: ``PHASE_QC`` is 0 throughout, and ``PHASE``'s
``phase_calculation_method`` says which signal assigned which dives.

OG1 phase translation table:
https://github.com/OceanGlidersCommunity/OG-format-user-manual/blob/main/vocabularyCollection/phase_translation_tables.md
"""

from __future__ import annotations

import logging

import numpy as np
import xarray as xr

_log = logging.getLogger(__name__)

#: OG1 phase vocabulary ids used here.
UNKNOWN, ASCENT, DESCENT, SURFACING, PARKING, INFLECTION = 0, 1, 2, 3, 4, 5
TRANSITION = 7

#: Seaglider state code -> name, as the basestation numbers the log file's $STATE strings
#: (basestation3 ``LogFile.map_state_code``).
GC_STATE_NAMES: dict[int, str] = {
    0: "begin dive",
    1: "end dive",
    2: "begin climb",
    3: "end climb",
    4: "begin apogee",
    5: "end apogee",
    6: "begin loiter",
    7: "end loiter",
    8: "begin surface coast",
    9: "end surface coast",
    10: "begin subsurface finish",
    11: "end subsurface finish",
    12: "begin recovery",
    13: "end recovery",
    14: "begin surface",
    15: "end surface",
}

#: (begin state, end state) -> OG1 PHASE, from the Seaglider column of the OG1 phase
#: translation table. The phase starts at the begin state and holds until the next named
#: transition begins. The surface coast (8 -> 9) and recovery (12 -> 13) are not in that
#: table, so they are ignored: the phase before them holds (Eleanor, 2026-11-03).
GC_TRANSITIONS: dict[tuple[int, int], int] = {
    (0, 1): DESCENT,
    (2, 3): ASCENT,
    (4, 5): INFLECTION,
    (6, 7): PARKING,
    # (8, 9): SURFACING,
    (10, 11): INFLECTION,
    # (12, 13): SURFACING,
    (14, 15): SURFACING,
}

#: End-of-phase codes (``gc_state_eop_code``) by number, as the basestation numbers them
#: (basestation3 ``LogFile.map_eop_code``, copied from the glider's constant.h). -1: none.
EOP_CODES: tuple[str, ...] = (
    "CONTROL_FINISHED_OK",
    "TARGET_DEPTH_EXCEEDED",
    "SURFACE_DEPTH_REACHED",
    "FINISH_DEPTH_REACHED",
    "ABORT_DEPTH_EXCEEDED",
    "FLARE_DEPTH_REACHED",
    "NO_VERTICAL_VELOCITY",
    "HALF_MISSION_TIME_EXCEEDED",
    "UNCOMMANDED_BLEED_DETECTED",
    "MOTOR_MAX_ERRORS_EXCEEDED",
    "CF8_MAX_ERRORS_EXCEEDED",
    "BOTTOM_OBSTACLE_DETECTED",
    "SURFACE_OBSTACLE_DETECTED",
    "ABORT_TIME_EXCEEDED",
    "LOITER_COMPLETE",
    "POWER_ERROR_DETECTED",
    "SENSOR_ERROR_DETECTED",
    "LOGGER_MESSAGE_DELIMITER",
    "LOGGER_WANTS_CLIMB",
    "LOGGER_WANTS_RECOVERY",
    "LOGGER_WANTS_SURFACE",
    "LOGGER_WANTS_LOITER",
    "LOGGER_WANTS_FINISH",
)

#: OG1 phase vocabulary: id -> name, in id order (``flag_values``/``flag_meanings`` on PHASE).
PHASE_NAMES: dict[int, str] = {
    0: "unknown",
    1: "ascent",
    2: "descent",
    3: "surfacing",
    4: "parking",
    5: "inflection",
    6: "propelled",
    7: "transition",
}

#: |gc_vbd_ctl| (cm3) below which the VBD counts as moved to zero (the apogee event).
_VBD_ZERO = 1.0

#: Method key -> the words ``phase_calculation_method`` uses for it.
METHOD_TEXT: dict[str, str] = {
    "states": "the glider's state table (gc_state_state)",
    "events": (
        "the guidance-and-control events (gc_vbd_ctl, gc_end_secs; VBD at zero means "
        f"|gc_vbd_ctl| <= {_VBD_ZERO:g} cm3)"
    ),
    "pressure": "pressure alone (descent to the pressure maximum, ascent after)",
}

#: PHASE_QC attributes, as the OG1 format lists them. No QC is applied: every value is 0.
PHASE_QC_ATTRS = {
    "long_name": "quality flag",
    "standard_name": "status_flag",
    "valid_range": np.array([0, 4], "int8"),
    "flag_values": np.array([0, 1, 2, 3, 4], "int8"),
    "flag_meanings": (
        "no_qc_performed good_data probably_good_data probably_bad_data bad_data"
    ),
}


def method_text(methods: dict[str, list[int]]) -> str:
    """Return ``phase_calculation_method``: which signal assigned which dives.

    Parameters
    ----------
    methods : dict of str to list of int
        Dive numbers by method, as :func:`assign` returns them.

    Returns
    -------
    str
        One clause per method used, then the rules every method shares.
    """
    parts = [
        f"{METHOD_TEXT[key]} on {_dives(methods[key])}"
        for key in ("states", "events", "pressure")
        if methods.get(key)
    ]
    used = "; ".join(parts) if parts else "no dives"
    flare = (
        f" Descent before the last sample above $D_FLARE (log_D_FLARE) is transition "
        f"({_dives(methods['flare'])})."
        if methods.get("flare")
        else ""
    )
    bottom = (
        " Ascent from the end of the apogee to the deepest sample is transition "
        f"({_dives(methods['bottom'])})."
        if methods.get("bottom")
        else ""
    )
    return (
        f"From {used}.{flare}{bottom} Data points at GPS fix times are surfacing; no command "
        "(log_D_FLARE, log_D_TGT, log_D_SURF, log_LOITER_*) is used."
    )


def _dives(numbers: list[int]) -> str:
    """Return ``"dive 4"`` or ``"dives 1-3, 5"``."""
    return ("dive " if len(set(numbers)) == 1 else "dives ") + _ranges(numbers)


def _ranges(numbers: list[int]) -> str:
    """Return ``"1-3, 5"`` for ``[1, 2, 3, 5]``."""
    numbers = sorted(set(numbers))
    runs: list[list[int]] = []
    for number in numbers:
        if runs and number == runs[-1][-1] + 1:
            runs[-1].append(number)
        else:
            runs.append([number])
    return ", ".join(
        str(run[0]) if len(run) == 1 else f"{run[0]}-{run[-1]}" for run in runs
    )


#: Dive-number variable names, in the order they are looked for.
_DIVE_NAMES = (
    "dive_number",
    "divenum",
    "dive_num",
    "DIVE_NUMBER",
)  # last: before 0.3.0

#: Unix seconds for 1990-01-01: an earlier state time is elapsed seconds, not a time.
_ELAPSED_SECONDS_LIMIT = 631152000.0

#: Metres past $D_FLARE after which a shallower sample no longer counts as the flare.
_FLARE_MARGIN_M = 10.0


def dive_variable(ds: xr.Dataset) -> str:
    """Return the name of the dive-number variable in ``ds``.

    Parameters
    ----------
    ds : xarray.Dataset
        A dataset on ``N_MEASUREMENTS``.

    Returns
    -------
    str
        The first of ``dive_number``, ``divenum``, ``dive_num``, ``DIVE_NUMBER`` present.

    Raises
    ------
    ValueError
        If none is present.
    """
    for name in _DIVE_NAMES:
        if name in ds.variables:
            return name
    raise ValueError("No valid dive number variable found in the dataset.")


def _seconds(values: np.ndarray) -> np.ndarray:
    """Return ``values`` (datetime64 or unix seconds) as float unix seconds, NaN for NaT."""
    values = np.asarray(values)
    if np.issubdtype(values.dtype, np.datetime64):
        out = values.astype("datetime64[ns]").astype("int64") / 1e9
        out[np.isnat(values)] = np.nan
        return out
    return values.astype(float)


def _states(
    ds: xr.Dataset, rows: np.ndarray, time: np.ndarray
) -> list[tuple[float, int]]:
    """Return the dive's state table as (time, code) pairs in time order."""
    if "gc_state_state" not in ds.variables:
        return []
    code = ds["gc_state_state"].values[rows]
    # A state time before 1990 is seconds from the dive start that could not be anchored
    # (a basestation 2.10 file with no start_time): unusable, so the dive falls back to
    # its G&C events.
    keep = np.isfinite(code) & (time >= _ELAPSED_SECONDS_LIMIT)
    t, c = time[keep], code[keep].astype(int)
    # Pairs of states share a second (end dive / begin apogee, …): a stable sort on time
    # keeps them in the order the file wrote them.
    order = np.argsort(t, kind="stable")
    return [(float(t[i]), int(c[i])) for i in order]


def _events(
    ds: xr.Dataset, rows: np.ndarray, time: np.ndarray
) -> list[tuple[float, float, float]]:
    """Return the dive's G&C events as (start, end, vbd_ctl) in time order."""
    if "gc_vbd_ctl" not in ds.variables or "gc_end_secs" not in ds.variables:
        return []
    vbd = ds["gc_vbd_ctl"].values[rows].astype(float)
    end = _seconds(ds["gc_end_secs"].values[rows])
    keep = np.isfinite(vbd) & np.isfinite(end)
    return sorted(zip(time[keep], end[keep], vbd[keep], strict=True))


def _apogee_window(
    events: list[tuple[float, float, float]], deepest: float | None = None
) -> tuple[float, float] | None:
    """Return (start, end) of the apogee G&C event, or None.

    A candidate is an event that moves the VBD to zero after an event with the VBD negative
    (bled). The apogee is the candidate whose start is nearest the deepest sample (a glider
    can trim to near zero mid-descent and bleed again); without pressure, the first. Where
    a file has a state table too, "begin apogee" and "end apogee" fall at this event's
    start and end (sg271, sg033, dg042).
    """
    candidates = []
    bled = False
    for start, end, vbd in events:
        if vbd < -_VBD_ZERO:
            bled = True
        elif bled and abs(vbd) <= _VBD_ZERO:
            candidates.append((start, end))
            bled = False
    if not candidates:
        return None
    if deepest is None or len(candidates) == 1:
        return candidates[0]
    return min(candidates, key=lambda c: abs(c[0] - deepest))


def _mark_flare(
    t: np.ndarray, depth: np.ndarray, phase: np.ndarray, d_flare: float | None
) -> bool:
    """Mark descent up to the last time the glider was above ``$D_FLARE`` as transition.

    Before the flare the glider is bleeding at the surface with its nose full down; at
    ``$D_FLARE`` it pitches up to the dive angle. The *last* sample shallower than
    ``$D_FLARE`` before the apogee is used, not the first deeper one: a glider can sink
    past ``$D_FLARE`` and come back above it before the dive proper starts (sg537 dive 1).
    Returns True when any sample was marked.
    """
    if d_flare is None or not np.isfinite(d_flare):
        return False
    descent = phase == DESCENT
    if not descent.any():
        return False
    # Only the descent before the first inflection or ascent sample.
    later = np.flatnonzero(np.isin(phase, (INFLECTION, ASCENT)))
    end = t[later].min() if later.size else np.inf
    # Only before the glider is first well past $D_FLARE, so one bad shallow sample deeper
    # in the dive cannot stretch the transition down the whole descent.
    deep = descent & np.isfinite(depth) & (depth > d_flare + _FLARE_MARGIN_M)
    if deep.any():
        end = min(end, t[deep].min())
    above = descent & (t < end) & np.isfinite(depth) & (depth < d_flare)
    if not above.any():
        return False
    last = t[above].max()
    phase[descent & (t <= last)] = TRANSITION
    return True


def _mark_bottom_transition(t: np.ndarray, pres: np.ndarray, phase: np.ndarray) -> bool:
    """Mark ascent before the pressure maximum as transition.

    After the apogee ends the glider pumps oil and pitches up, but it often keeps sinking
    for a while: its deepest sample falls after "end apogee". Ascent rows up to and
    including the deepest sample are transition. Returns True when any row was marked.
    """
    inflection = phase == INFLECTION
    ok = np.isfinite(pres)
    if not inflection.any() or not ok.any():
        return False
    deepest = t[ok][np.argmax(pres[ok])]
    sel = (phase == ASCENT) & (t > t[inflection].max()) & (t <= deepest)
    if not sel.any():
        return False
    phase[sel] = TRANSITION
    return True


def _deepest_time(t: np.ndarray, pres: np.ndarray) -> float | None:
    """Return the time of the last sample at the dive's pressure maximum, or None."""
    ok = np.isfinite(pres)
    if not ok.any():
        return None
    at_max = np.flatnonzero(ok & (pres == np.nanmax(pres)))
    return float(t[at_max[-1]])


def _hold_previous(phase: np.ndarray) -> np.ndarray:
    """Return ``phase`` with each 0 after a non-zero row set to the phase before it."""
    held = phase.copy()
    for i in range(1, held.size):
        if held[i] == UNKNOWN:
            held[i] = held[i - 1]
    return held


def _assign_from_states(
    t: np.ndarray, states: list[tuple[float, int]], phase: np.ndarray
) -> set[int]:
    """Set phase from the state table's named transitions; return codes with no name.

    Each begin state of a transition the OG1 table lists (:data:`GC_TRANSITIONS`) sets that
    transition's PHASE from its time until the next such begin state, so a state the table
    does not list (the surface coast 8 -> 9, recovery 12 -> 13) and each end state leave the
    phase as it was. The last named transition runs to the end of the dive file. Rows before
    the first named begin state take the phase of the transition whose end state comes first
    (a dive file opens with "end surface", the end of the surface the previous file began).
    """
    unknown = {code for _, code in states if code not in GC_STATE_NAMES}
    begins = {begin: value for (begin, _), value in GC_TRANSITIONS.items()}
    ends = {end: value for (_, end), value in GC_TRANSITIONS.items()}
    named = [(time, code) for time, code in states if code in begins]
    for k, (start, code) in enumerate(named):
        stop = named[k + 1][0] if k + 1 < len(named) else np.inf
        phase[(t >= start) & (t < stop)] = begins[code]
    first_begin = named[0][0] if named else np.inf
    for time, code in states:
        if time >= first_begin:
            break
        if code in ends:
            phase[t < first_begin] = ends[code]
            break
    return unknown


def _assign_from_events(
    t: np.ndarray, window: tuple[float, float], phase: np.ndarray
) -> None:
    """Set descent before the apogee window, inflection in it, ascent after."""
    start, stop = window
    phase[t < start] = DESCENT
    phase[(t >= start) & (t <= stop)] = INFLECTION
    phase[t > stop] = ASCENT


def _assign_from_pressure(pres: np.ndarray, phase: np.ndarray) -> None:
    """Set descent up to and including the pressure maximum, ascent after."""
    if not np.isfinite(pres).any():
        return
    # The last sample at the maximum: a plateau at the bottom is still descent.
    imax = int(np.flatnonzero(np.isfinite(pres) & (pres == np.nanmax(pres)))[-1])
    phase[: imax + 1] = DESCENT
    phase[imax + 1 :] = ASCENT


def assign(ds: xr.Dataset) -> tuple[np.ndarray, dict[str, list[int]]]:
    """Return PHASE for every sample of ``ds``, and which method each dive used.

    Parameters
    ----------
    ds : xarray.Dataset
        A dataset on ``N_MEASUREMENTS`` with ``TIME``, ``PRES``, a dive-number variable and,
        when the file has them, ``TIME_GPS``, ``gc_state_state``, ``gc_vbd_ctl`` and
        ``gc_end_secs`` merged onto ``TIME``.

    Returns
    -------
    phase : numpy.ndarray of int8
        The OG1 phase id per sample (0 where no signal claims it).
    methods : dict of str to list of int
        Dive numbers by the method that assigned them: ``"states"``, ``"events"``,
        ``"pressure"``; under ``"flare"`` the dives with a transition before
        ``$D_FLARE``, and under ``"bottom"`` those with a transition between the end of the
        apogee and the pressure maximum.
    """
    n = ds.sizes["N_MEASUREMENTS"]
    phase = np.zeros(n, dtype="int8")
    methods: dict[str, list[int]] = {
        "states": [],
        "events": [],
        "pressure": [],
        "flare": [],
        "bottom": [],
    }
    dive = np.asarray(ds[dive_variable(ds)].values, dtype=float)
    time = _seconds(ds["TIME"].values)
    pres = (
        ds["PRES"].values.astype(float)
        if "PRES" in ds.variables
        else np.full(n, np.nan)
    )
    # depth_all = (  # for the transition rules below, off
    #     np.asarray(ds["DEPTH"].values, dtype=float)
    #     if "DEPTH" in ds.variables
    #     else np.full(n, np.nan)
    # )
    # Every GPS fix data point is surfacing. After the merge and the GPS collapse each fix is
    # one data point carrying TIME_GPS, so a finite TIME_GPS marks it directly -- and a fix and
    # a science sample at the same second are already one data point, so nothing is missed.
    # (Matching the data point's TIME against TIME_GPS would miss a fix the merge shifted, whose
    # TIME_GPS is the raw recorded time, 0.5 s off its TIME.)
    gps = (
        ~np.isnat(ds["TIME_GPS"].values)
        if "TIME_GPS" in ds.variables
        else np.zeros(n, dtype=bool)
    )
    unknown_codes: dict[int, list[int]] = {}
    for number in np.unique(dive[np.isfinite(dive)]):
        rows = np.where(dive == number)[0]
        t = time[rows]
        p_phase = np.zeros(rows.size, dtype="int8")
        states = _states(ds, rows, t)
        sample = ~gps[rows]
        if states:
            for code in _assign_from_states(t, states, p_phase):
                unknown_codes.setdefault(code, []).append(int(number))
            methods["states"].append(int(number))
        elif (
            window := _apogee_window(_events(ds, rows, t), _deepest_time(t, pres[rows]))
        ) is not None:
            sub = p_phase[sample]
            _assign_from_events(t[sample], window, sub)
            p_phase[sample] = sub
            methods["events"].append(int(number))
        else:
            sub = p_phase[sample]
            _assign_from_pressure(pres[rows][sample], sub)
            p_phase[sample] = sub
            methods["pressure"].append(int(number))
        # Transition (7) is not assigned: the OG1 phase vocabulary gives Seaglider no
        # transition. The two rules below (Eleanor, 2026-11-03: off, kept for discussion)
        # marked the descent before the last sample above $D_FLARE, and the ascent from the
        # end of the apogee to the deepest sample, as transition.
        # if _mark_bottom_transition(t, pres[rows], p_phase):
        #     methods["bottom"].append(int(number))
        # d_flare = command(ds, "log_D_FLARE", int(number), rows)  # reports.phase
        # depth = depth_all[rows] if np.isfinite(depth_all[rows]).any() else pres[rows]
        # if _mark_flare(t, depth, p_phase, d_flare):
        #     methods["flare"].append(int(number))
        p_phase[gps[rows]] = SURFACING
        if states:
            # A pair the OG1 table does not list is ignored: rows left at 0 take
            # the phase of the row before them (a basestation 2.10 file opens with "end
            # surface coast" after its GPS fixes, not "end surface").
            p_phase = _hold_previous(p_phase)
        phase[rows] = p_phase
    if unknown_codes:
        unknown_rows = int((phase == UNKNOWN).sum())
        _log.warning(
            "gc_state_state codes with no known meaning: %s; %d data points are PHASE 0.",
            "; ".join(
                f"{code} (dives {_ranges(dives)})"
                for code, dives in sorted(unknown_codes.items())
            ),
            unknown_rows,
        )
    return phase, methods


#: OG1 attributes of the variables derived from PHASE (OG1 format, "Phase" section).
PROFILE_NUMBER_ATTRS = {
    "long_name": "Identifier of numbered profile within the dataset",
    "units": "1",
    "profile_number_calculation_method": (
        "PROFILE_NUMBER increments by one each time the glider starts an ascending or "
        "descending profile. PROFILE_NUMBER is one at the start of the first ascending or "
        "descending profile in the datasets. When the glider is not in one of these "
        "states, PROFILE_NUMBER is NaN"
    ),
}
PROFILE_DIRECTION_ATTRS = {
    "long_name": "Vertical direction of profile",
    "units": "1",
    "profile_direction_calculation_method": (
        "PROFILE_DIRECTION is 1 when a glider is descending and -1 when the glider is "
        "ascending. Otherwise it is 0"
    ),
}
SEGMENT_NUMBER_ATTRS = {
    "long_name": "Identifier of numbered segment within the dataset",
    "units": "1",
    "segment_number_calculation_method": (
        "SEGMENT_NUMBER is 1 at the start of a deployment. SEGMENT_NUMBER increments by 1 "
        "each time the glider enters the surface phase (PHASE=3)"
    ),
}
#: _FillValue of PROFILE_NUMBER and SEGMENT_NUMBER (OG1).
NUMBER_FILL = -9999
#: _FillValue of PROFILE_DIRECTION: outside -1/0/1, since 0 (neither descending nor ascending)
#: is a value.
DIRECTION_FILL = -127


def profiles(phase: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Return PROFILE_NUMBER, PROFILE_DIRECTION and SEGMENT_NUMBER from PHASE, as OG1 defines them.

    Parameters
    ----------
    phase : numpy.ndarray
        PHASE for every row, in time order.

    Returns
    -------
    profile_number : numpy.ndarray of int32
        1 for the first run of descent (2) or ascent (1) rows, incremented at the start of
        each later run; :data:`NUMBER_FILL` on every other row.
    profile_direction : numpy.ndarray of int8
        1 on descent rows, -1 on ascent rows, 0 elsewhere.
    segment_number : numpy.ndarray of int32
        1 from the first row, incremented each time PHASE becomes 3 (surfacing) after a
        row that was not; a dataset that starts at the surface does not count that start.
    """
    phase = np.asarray(phase)
    n = phase.size
    in_profile = np.isin(phase, (ASCENT, DESCENT))
    previous = np.r_[UNKNOWN - 1, phase[:-1]] if n else phase
    starts = in_profile & (phase != previous)
    profile_number = np.where(in_profile, np.cumsum(starts), NUMBER_FILL).astype(
        "int32"
    )
    profile_direction = np.zeros(n, dtype="int8")
    profile_direction[phase == DESCENT] = 1
    profile_direction[phase == ASCENT] = -1
    enters_surface = (phase == SURFACING) & (previous != SURFACING)
    if n:
        enters_surface[0] = False
    segment_number = (1 + np.cumsum(enters_surface)).astype("int32")
    return profile_number, profile_direction, segment_number
