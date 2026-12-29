"""The two output files: the OG1 file ``<id>.nc`` and the full file ``<id>_full.nc``.

Which variables the OG1 file holds (``config/OG1_file_variables.yaml``), that it agrees
with the full file, where the conversion record goes, and the ``files`` choice in the
library and the CLI.

Data: the sg005 demo, dive 1.
"""

import pathlib

import netCDF4
import numpy as np
import pytest
import xarray as xr
import yaml

from seagliderOG1 import _convert, cli, vocabularies, writers

ROOT = pathlib.Path(__file__).parent.resolve().parents[1]
SG005 = ROOT / "data" / "demo_sg005"


@pytest.fixture(scope="module")
def both(tmp_path_factory: pytest.TempPathFactory) -> tuple[pathlib.Path, pathlib.Path]:
    """Convert sg005 dive 1 to both files; return (OG1 file, full file). Do not edit."""
    path = _convert._convert_mission(
        SG005, tmp_path_factory.mktemp("sg005_both"), dives=(1, 1)
    )
    return path, writers.full_path(path)


def test_both_files_are_written_with_the_record_beside_the_full_file(both):
    """The default writes ``<id>.nc`` and ``<id>_full.nc``; the record belongs to the full."""
    og1, full = both
    assert og1.exists() and full.exists()
    assert full.name == f"{og1.stem}_full.nc"
    assert writers.conversion_path(full, ".json").exists()
    assert not writers.conversion_path(og1, ".json").exists()


def test_og1_file_holds_the_listed_variables_with_the_full_files_values(both):
    """The OG1 file is a subset of the full file: the listed variables, same values."""
    og1, full = both
    with (
        xr.open_dataset(og1, engine="netcdf4") as ds_og1,
        xr.open_dataset(full, engine="netcdf4") as ds_full,
    ):
        assert sorted(ds_og1.data_vars) == _convert.og1_file_variables(ds_full)
        assert len(ds_og1.data_vars) < len(ds_full.data_vars)
        for name in ds_og1.variables:
            np.testing.assert_array_equal(
                ds_og1[name].values, ds_full[name].values, err_msg=name
            )
        assert ds_og1.attrs["id"] == ds_full.attrs["id"]


def test_og1_file_rule(both):
    """Linked variables go in unless excluded, listed ones go in, a flag follows its
    variable, and an unlinked basestation variable stays in the full file only."""
    og1, full = both
    with netCDF4.Dataset(og1) as nc_og1, netCDF4.Dataset(full) as nc_full:
        in_og1 = set(nc_og1.variables)
        in_full = set(nc_full.variables)
    excluded = set(vocabularies.OG1_FILE_VARIABLES["exclude"]) & in_full
    assert excluded, "sg005 has none of the excluded variables"
    assert not excluded & in_og1
    for name in ("TEMP", "PSAL", "PRES", "TEMP_QC", "POTDENS0", "TIME_GPS", "VBD_CC"):
        assert name in in_og1, name
    for name in ("PHASE", "PROFILE_NUMBER", "TRAJECTORY"):
        assert name in in_og1, name
    passed_through = sorted(n for n in in_full if n.startswith("log_"))
    assert passed_through
    assert not set(passed_through) & in_og1


@pytest.mark.parametrize(("files", "written"), [("og1", "og1"), ("full", "full")])
def test_one_file(tmp_path: pathlib.Path, files: str, written: str):
    """``files="og1"`` or ``"full"`` writes that file alone, with the record beside it."""
    path = _convert._convert_mission(SG005, tmp_path, dives=(1, 1), files=files)
    assert sorted(p.name for p in tmp_path.glob("*.nc")) == [path.name]
    assert path.name.endswith("_full.nc") == (written == "full")
    assert writers.conversion_path(path, ".json").exists()


def test_files_value_and_report_are_checked(tmp_path: pathlib.Path):
    """An unknown ``files`` value is refused, and so is a report without the full file."""
    with pytest.raises(ValueError, match="files must be"):
        _convert._convert_mission(SG005, tmp_path, dives=(1, 1), files="both_files")
    with pytest.raises(ValueError, match="reads the full file"):
        _convert._convert_mission(
            SG005, tmp_path, dives=(1, 1), files="og1", report=True
        )
    assert not list(tmp_path.iterdir())


def test_cli_files_flag(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]):
    """``process --files og1`` writes the OG1 file only, and refuses ``--report``."""
    config = tmp_path / "mission.yaml"
    config.write_text(
        yaml.safe_dump(
            {
                "config_version": 3,
                "raw_dir": str(SG005),
                "output_dir": "./",
                "dives": [1, 1],
                "contributors": [{"name": "Jane Doe", "role": "PI"}],
                "institutions": [{"name": "Your Institution", "role": "Operator"}],
            }
        )
    )
    out = tmp_path / "out"
    assert cli.main(["process", str(config), "-o", str(out), "--files", "og1"]) == 0
    assert [p.name.endswith("_full.nc") for p in out.glob("*.nc")] == [False]
    refused = ["process", str(config), "-o", str(out), "--files", "og1", "--report"]
    assert cli.main(refused) == 1
    assert "read the full file" in capsys.readouterr().err


def test_shared_flag_follows_the_variables_that_name_it():
    """A flag named in ``ancillary_variables`` goes in with its variable, whatever its stem."""
    ds = xr.Dataset(
        {
            "DAVG_CURR_EAST": (
                "N",
                [0.1],
                {"vocabulary": "x", "ancillary_variables": "DAVG_CURR_QC"},
            ),
            "DAVG_CURR_QC": ("N", [1]),
            "gc_secs": ("N", [3.0]),
        }
    )
    assert _convert.og1_file_variables(ds) == ["DAVG_CURR_EAST", "DAVG_CURR_QC"]


def test_record_follows_the_files_written(both):
    """The record belongs to the full file when both are written, else to the one file."""
    og1, full = both
    assert _convert.recorded_file(og1, "both") == full
    assert _convert.recorded_file(og1, "og1") == og1
    assert _convert.recorded_file(full, "full") == full


def test_og1_page_from_a_full_file_lists_only_the_og1_variables(tmp_path: pathlib.Path):
    """With only the full file written, the OG1 format page still describes the OG1 file."""
    path = _convert._convert_mission(
        SG005, tmp_path, dives=(1, 1), files="full", report=True
    )
    page = writers.page_path(path, "og1").read_text(encoding="utf-8")
    assert "<code>log_" not in page
    assert "<code>SIGTHETA</code>" not in page
