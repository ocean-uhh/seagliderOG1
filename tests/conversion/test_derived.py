"""Variables the converter computes: TEOS-10 salinity and density, and depth from pressure.

Data: the sg271 sample (against the basestation's own sigma0) and the sg005 demo.
"""

import json
import pathlib

import gsw
import numpy as np
import pytest
import xarray as xr

from seagliderOG1 import _convert, _pipeline, tools

SG271 = (
    pathlib.Path(__file__).parent.resolve().parent.parent
    / "seagliderOG1"
    / "data"
    / "sg271"
)


@pytest.fixture(scope="module")
def sg271_og1(tmp_path_factory: pytest.TempPathFactory) -> pathlib.Path:
    """Return an OG1 file converted from sg271 dives 1-3 (basestation 3.0.6)."""
    return _convert._convert_mission(
        SG271, tmp_path_factory.mktemp("sg271_og1"), files="full"
    )


# --- TEOS-10 ------------------------------------------------------------------------------


def test_potdens0_is_the_basestation_density(sg271_og1):
    """sg271 writes `density` (potential density, 0 dbar): it becomes POTDENS0 as the
    basestation computed it, not a TEOS-10 recomputation (Eleanor, 2026-11-13). Against the
    basestation's own gsw_sigma0 it differs by less than 0.2 kg m-3 (median +0.063)."""
    with xr.open_dataset(sg271_og1, engine="netcdf4") as ds:
        assert "density" not in ds.variables
        assert ds["POTDENS0"].attrs["original_name"] == "density"
        assert "as computed by the basestation" in ds["POTDENS0"].attrs["comment"]
        assert ds["POTDENS0"].attrs["units"] == "kg m-3"
        potdens0 = ds["POTDENS0"].values.astype(float)
        sigma0 = ds["gsw_sigma0"].values.astype(float)
        mask = np.isfinite(potdens0) & np.isfinite(sigma0)
        assert mask.sum() > 1000
        difference = potdens0[mask] - 1000 - sigma0[mask]
        assert np.abs(difference).max() < 0.2
        assert np.abs(difference).max() > 1e-3  # not the TEOS-10 value
        # The basestation's own SA and CT pass through under their names, not as SA/CT.
        assert not {"SA", "CT"} & set(ds.variables)
        assert ds["absolute_salinity"].attrs["original_name"] == "absolute_salinity"
        assert "conservative_temperature" in ds.variables


def test_potdens0_from_teos10_when_the_basestation_has_none(sg005_og1):
    """Without a basestation `density`, POTDENS0 is computed with TEOS-10: in range, NaN where
    PSAL is NaN, its inputs in the ledger; the SA and CT computed on the way are not written."""
    with xr.open_dataset(sg005_og1, engine="netcdf4") as ds:
        ds = ds.load()
    ds = _pipeline.add_teos10_variables(ds.drop_vars("POTDENS0"))
    assert not {"SA", "CT"} & set(ds.variables)
    assert "original_name" not in ds["POTDENS0"].attrs
    assert "gsw" in ds["POTDENS0"].attrs["comment"]
    assert "neither written to the file" in ds["POTDENS0"].attrs["comment"]
    assert ds["POTDENS0"].attrs["sources"] == "PSAL TEMP PRES LONGITUDE LATITUDE"
    potdens0 = ds["POTDENS0"].values
    assert np.nanmin(potdens0) > 1020 and np.nanmax(potdens0) < 1030
    assert (np.isnan(potdens0) == np.isnan(ds["PSAL"].values)).all()
    assert json.loads(ds["POTDENS0"].attrs[_pipeline.DERIVED_SOURCES_ATTR]) == [
        "latitude",
        "longitude",
        "pressure",
        "salinity",
        "temperature",
    ]


def test_psal_from_conductivity_only_when_absent(sg005_og1):
    """With PSAL removed, it is recomputed from CNDC and says so; POTDENS0 follows from it."""
    with xr.open_dataset(sg005_og1, engine="netcdf4") as ds:
        ds = ds.load()
    original = ds["PSAL"].values.astype(float)
    ds = ds.drop_vars(["PSAL", "POTDENS0"])
    ds = _pipeline.add_teos10_variables(ds)
    assert "SP_from_C" in ds["PSAL"].attrs["comment"]
    assert "no thermal-inertia correction" in ds["PSAL"].attrs["comment"]
    assert "POTDENS0" in ds.variables
    assert not {"SA", "CT"} & set(ds.variables)
    import gsw

    expected = gsw.SP_from_C(
        *(ds[v].values.astype(float) for v in ("CNDC", "TEMP", "PRES"))
    )
    np.testing.assert_allclose(ds["PSAL"].values, expected, rtol=0, atol=1e-6)
    # Against the basestation's corrected salinity, within the thermal-inertia correction.
    mask = np.isfinite(original) & np.isfinite(ds["PSAL"].values)
    assert np.abs(ds["PSAL"].values[mask] - original[mask]).max() < 0.05


def test_missing_input_skips_with_info(sg005_og1, caplog):
    """Without LATITUDE no POTDENS0, and an INFO line says why."""
    with xr.open_dataset(sg005_og1, engine="netcdf4") as ds:
        ds = ds.load()
    ds = ds.drop_vars(["POTDENS0", "LATITUDE"])
    with caplog.at_level("INFO", logger="seagliderOG1._pipeline"):
        ds = _pipeline.add_teos10_variables(ds)
    assert "POTDENS0" not in ds.variables
    assert any(
        "POTDENS0 not derived: LATITUDE missing" in r.message for r in caplog.records
    )


def test_unexpected_units_are_refused(sg005_og1, caplog):
    """CNDC in S m-1 (not mS cm-1) is not fed to gsw; a WARNING names it."""
    with xr.open_dataset(sg005_og1, engine="netcdf4") as ds:
        ds = ds.load()
    ds = ds.drop_vars(["PSAL", "POTDENS0"])
    ds["CNDC"].attrs["units"] = "S m-1"
    with caplog.at_level("WARNING", logger="seagliderOG1._pipeline"):
        ds = _pipeline.add_teos10_variables(ds)
    assert "PSAL" not in ds.variables
    assert any(
        "CNDC ('S m-1', expected 'mS cm-1')" in r.message for r in caplog.records
    )


@pytest.mark.parametrize(("name", "units"), [("TEMP", "K"), ("PRES", "Pa")])
def test_inputs_in_other_units_are_refused(sg271_og1, caplog, name, units):
    """sg271's TEMP or PRES relabelled to other units: no POTDENS0, a WARNING names it."""
    with xr.open_dataset(sg271_og1, engine="netcdf4") as ds:
        ds = ds.load()
    ds = ds.drop_vars("POTDENS0")
    ds[name].attrs["units"] = units
    with caplog.at_level("WARNING", logger="seagliderOG1._pipeline"):
        ds = _pipeline.add_teos10_variables(ds)
    assert "POTDENS0" not in ds.variables
    assert any(f"{name} ('{units}'" in r.message for r in caplog.records)


# --- Depth --------------------------------------------------------------------------------


def test_calc_z():
    pressure_values = np.arange(10, 10000, 10)
    # Create a dummy xarray dataset with correct coordinates
    dataset = xr.Dataset(
        {
            "PRES": ("N_MEASUREMENTS", pressure_values),
        },
        coords={
            "LATITUDE": ("N_MEASUREMENTS", 30 + 0 * pressure_values),
        },
    )
    depth = gsw.z_from_p(dataset["PRES"], dataset["LATITUDE"]).values
    depth_z = tools.add_depth(dataset)["DEPTH_Z"].values

    assert np.array_equal(depth, depth_z)
