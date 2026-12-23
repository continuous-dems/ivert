"""Tests for recording and checking which ATL24 granule a tile's seafloor came from."""

import logging
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
import xarray

from ivert import icesat2_database_v2 as is2db

KEY = "20230101000001_00010101"
ATL03 = f"ATL03_{KEY}_007_01_subsetted.h5"
ATL24_V2 = f"ATL24_{KEY}_006_02_002_01.h5"
ATL24_V3 = f"ATL24_{KEY}_007_01_003_01.h5"
BOX = (-105.0, -104.0, 39.0, 40.0, 20230101, 20230131)


@pytest.fixture
def db(tmp_path):
    """An empty IS2Database in tmp_path."""
    return is2db.IS2Database(
        ivert_config=SimpleNamespace(
            ivert_database_directory=str(tmp_path / "db"),
            ivert_landmask_directory=str(tmp_path / "landmasks"),
            icesat2_download_directory=str(tmp_path / "cache"),
        ),
    )


def _write_tile(db, *atl24_names: str, class_code=40):
    """Write one tile, with the named ATL24 files beside its ATL03 file.

    Returns the tile's index record.
    """
    folder = db.icesat2_download_dir / "icesat2"
    folder.mkdir(parents=True, exist_ok=True)
    for name in atl24_names:
        (folder / name).touch()
    photons = pd.DataFrame(
        {
            "x": [-104.6, -104.5],
            "y": [39.5, 39.5],
            "z": [-3.0, -3.1],
            "class_code": [class_code] * 2,
            "bathy_confidence": [0.95] * 2,
            "delta_time": [is2db._yyyymmdd_to_delta_time(20230102) + i for i in (1, 2)],
            "confidence": [4] * 2,
        },
    )
    nc_fn = db.granules_dir / db._nc_filename(ATL03, BOX)
    return db._write_nc(photons, str(folder / ATL03), str(nc_fn), BOX, "EPSG:4979")


@pytest.mark.parametrize(
    ("on_disk", "recorded"),
    [
        ((ATL24_V2, ATL24_V3), ATL24_V3),
        ((ATL24_V2,), ATL24_V2),
        ((), ""),
    ],
)
def test_a_tile_records_the_atl24_granule_it_was_classified_with(db, on_disk, recorded):
    """The one of the tile's own ATL03 release, as globato picks it, else another."""
    record = _write_tile(db, *on_disk)

    assert record["atl24_granule"] == recorded
    db.create_new_database(populate=True, overwrite=True)
    assert list(db.read_index_file(db.db_fname)["atl24_granule"]) == [recorded]


def test_the_matching_release_wins_over_a_newer_one(tmp_path):
    """An ATL24 built from ATL03 008 is not what an ATL03 007 file was read with."""
    newer = f"ATL24_{KEY}_008_01_004_01.h5"
    for name in (ATL24_V3, newer):
        (tmp_path / name).touch()

    assert is2db._atl24_granule_on_disk(tmp_path / ATL03, tmp_path) == ATL24_V3


def test_a_tile_without_seafloor_photons_records_no_atl24(db):
    """An ATL24 file on disk supplied nothing to a tile with no class-40 photons."""
    assert _write_tile(db, ATL24_V3, class_code=1)["atl24_granule"] == ""


def test_a_clipped_tile_keeps_its_atl24_granule(db, tmp_path):
    """Cutting a tile up, as 'ivert database dump' does, keeps the record."""
    record = _write_tile(db, ATL24_V3)

    pieces = db.clip_granule_file(db.granules_dir / record["filename"], [BOX], tmp_path)

    assert [p["atl24_granule"] for p in pieces] == [ATL24_V3]


def test_an_index_from_before_the_column_still_reads(db):
    """Indexes written by IVERT 0.7.1 and earlier have no atl24_granule column."""
    _write_tile(db, ATL24_V3)
    db.create_new_database(populate=True, overwrite=True)
    with xarray.open_dataset(db.db_fname) as ds:
        old = ds.load().drop_vars("atl24_granule")
    old_fname = Path(db.db_fname).with_name("old_index.nc")
    old.to_netcdf(old_fname)

    assert list(db.read_index_file(old_fname)["atl24_granule"]) == [""]


@pytest.mark.parametrize(
    ("on_disk", "class_code", "photon_classes", "warns"),
    [
        ((ATL24_V3,), 40, (1, 40), False),
        ((ATL24_V2,), 40, (1, 40), True),
        ((), 40, (1, 40), True),
        ((), 1, (1, 40), False),
        ((ATL24_V2,), 40, (1,), False),
    ],
    ids=["matching", "older", "unrecorded", "no-seafloor", "seafloor-not-asked-for"],
)
def test_a_query_warns_once_of_a_mismatched_atl24(
    db,
    caplog,
    *,
    on_disk,
    class_code,
    photon_classes,
    warns,
):
    """Only tiles whose seafloor photons are both present and wanted matter."""
    _write_tile(db, *on_disk, class_code=class_code)
    db.create_new_database(populate=True, overwrite=True)

    with caplog.at_level(logging.WARNING):
        for _ in range(2):
            db.query_photons(BOX, photon_classes=photon_classes)

    messages = [r for r in caplog.records if "ATL24 release" in r.getMessage()]
    assert len(messages) == int(warns)
    assert np.all(["1 of the 1 photon tiles" in r.getMessage() for r in messages])
