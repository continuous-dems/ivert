"""Read ICESat-2 photon data and save it in a tiled database."""

# Import netCDF4 first to force C-library symbol resolution before h5py/xarray loads.
# Bypasses HDF5 dimscale corruption in pip/venv environments.
# This library isn't used directly in this file, but we need to import it
# in order for xarray to initialize correctly.
import netCDF4  # noqa: F401

# isort: split

import contextlib
import datetime
import functools
import itertools
import logging
import multiprocessing
import os
import queue
import re
import sys
from collections.abc import Callable, Container, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, NamedTuple, overload

import fetchez
import fetchez.core
import fetchez.spatial
import globato
import h5py
import numpy as np
import pandas as pd
import psutil
import shapely
import shapely.prepared
import tqdm
import tqdm.contrib.logging
import xarray
from fetchez.modules.earthdata import IceSat2 as _FetchezIceSat2
from shapely.geometry.base import BaseGeometry

import ivert.landmask
import ivert.utils.configfile
import ivert.utils.cuboid_funcs
from ivert.icesat2_requests import ICESat2RequestsCSV, normalize_atl_version
from ivert.photon_classes import (
    BUILDINGS,
    CANOPY,
    GROUND,
    INLAND_WATER_SURFACE,
    LAND_ICE,
    NEARSHORE_WATER_SURFACE,
    NOISE,
    SEAFLOOR,
    TOP_CANOPY,
    UNCLASSIFIED,
)
from ivert.utils.bbox import BBox, BBoxWithDates, with_int_dates
from ivert.utils.cuboid_funcs import BBOX_LEN, BBOX_WITH_DATES_LEN
from ivert.utils.globato_reader import icesat2 as globato_icesat2
from ivert.utils.paths import absolute_path

if TYPE_CHECKING:
    from multiprocessing.process import BaseProcess
    from multiprocessing.queues import Queue

logger = logging.getLogger(__name__)

if hasattr(globato_icesat2, "AuxiliaryDataError"):
    AuxiliaryDataError = globato_icesat2.AuxiliaryDataError
else:  # globato before #273, which never raises it

    class AuxiliaryDataError(Exception):  # type: ignore[no-redef]
        """Stands in for globato's, which older releases don't have."""


# ICESat-2 epoch: all delta_time values are seconds since 2018-01-01T00:00:00Z
_ICESAT2_EPOCH = datetime.datetime(2018, 1, 1, 0, 0, 0, tzinfo=datetime.UTC)


class DownloadSummary(NamedTuple):
    """The outcome of a call to :meth:`IS2Database.download_new_granules`.

    A download is split into one sub-region ("part") per tile, and each part is
    counted in exactly one of the first three fields. ``parts_failed`` counts
    only real errors -- a Harmony request that came back with nothing, or
    granules none of which could be downloaded or classified -- while
    ``parts_empty`` counts the parts Harmony served correctly that added no new
    granules, either because the region holds no ICESat-2 data or because every
    granule over it is already in the database. Only ``parts_failed`` means
    something went wrong. Callers use this to decide an exit status; nothing
    here reflects how *much* of the region was covered.
    """

    parts_downloaded: int = 0
    parts_empty: int = 0
    parts_failed: int = 0
    granules_added: int = 0

    @property
    def parts_attempted(self) -> int:
        """The number of sub-regions the download tried to fetch."""
        return self.parts_downloaded + self.parts_empty + self.parts_failed


# A download part's outcome, for adding into a DownloadSummary.
_PART_FAILED = DownloadSummary(parts_failed=1)
_PART_EMPTY = DownloadSummary(parts_empty=1)

# Harmony job states that mean a cached job can't be reused.
_HARMONY_ERROR_STATES = frozenset({"complete_with_errors", "failed", "canceled"})


def _first_set_value(values: pd.Series) -> str | None:
    """Return the first value that is neither missing nor blank, as a str."""
    values = values.dropna()
    values = values[values != ""]
    return str(values.iloc[0]) if len(values) > 0 else None


def _downloaded_h5_files(results: Sequence[tuple]) -> tuple[list[str], int]:
    """Return the files fetchez downloaded, sorted, and the number that failed.

    The files are absolute paths as strings, for globato's reader.
    """
    h5_files = sorted(
        str(absolute_path(entry["dst_fn"]))
        for _, entry in results
        if entry.get("status") == 0
        and entry.get("dst_fn")
        and Path(entry["dst_fn"]).exists()
    )
    n_failed = sum(1 for _, entry in results if entry.get("status") != 0)
    return h5_files, n_failed


def _of_release(h5_files: list[str], atl_version: str) -> list[str]:
    """Return the granule files of the ATL03 release asked for, logging any others.

    fetchez only uses the version to look up a Harmony collection it already knows
    about, and falls back to whatever Harmony serves for "ATL03" otherwise, so check
    what actually came back.
    """
    wrong_release = [
        fn for fn in h5_files if _atl_release_from_filename(fn) != atl_version
    ]
    if not wrong_release:
        return h5_files
    logger.error(
        "Ignoring %d granule(s) that are not ATL03 v%s "
        "(nsidc_atl_version), e.g. %s. The installed fetchez may not "
        "support that version yet.",
        len(wrong_release),
        atl_version,
        Path(wrong_release[0]).name,
    )
    return [fn for fn in h5_files if fn not in wrong_release]


def _yyyymmdd_to_delta_time(yyyymmdd: int | str) -> float:
    """Convert a YYYYMMDD integer to ICESat-2 delta_time (seconds since 2018-01-01)."""
    return (
        datetime.datetime.strptime(str(int(yyyymmdd)), "%Y%m%d").replace(
            tzinfo=datetime.UTC,
        )
        - _ICESAT2_EPOCH
    ).total_seconds()


# The photons of an empty-tile marker: none, in the columns every granule file has.
_NO_PHOTONS = pd.DataFrame(
    {
        "x": np.array([], dtype=np.float64),
        "y": np.array([], dtype=np.float64),
        "z": np.array([], dtype=np.float32),
        "class_code": np.array([], dtype=np.int8),
    },
)

# Granule files read at once by query_photons(). Each is opened and decoded on its
# own, so a handful of processes reads many granules several times faster.
_READ_MAX_WORKERS = 8
# Fewer granules than this are read in this process: starting workers costs more.
_READ_MIN_GRANULES_FOR_POOL = 4
# A pool of fewer workers than this is only slower than reading in this process.
_READ_MIN_WORKERS_FOR_POOL = 2
# The position of the release field in an ATL granule filename's "_"-separated parts.
_ATL_RELEASE_FIELD = 3


def _read_granules(
    paths: Sequence[Path],
    subset_bbox: BBoxWithDates | None = None,
    photon_classes: Sequence[int] | None = None,
) -> list[pd.DataFrame]:
    """Return IS2Database.read_granule() for each path, in the order given.

    Many files are read by a pool of forked worker processes. Pool.map keeps the
    order, so the photons come back exactly as a one-at-a-time read gives them.
    """
    read = functools.partial(
        IS2Database.read_granule,
        subset_bbox=subset_bbox,
        photon_classes=photon_classes,
    )
    workers = min(len(paths), _READ_MAX_WORKERS, os.cpu_count() or 1)
    if len(paths) < _READ_MIN_GRANULES_FOR_POOL or workers < _READ_MIN_WORKERS_FOR_POOL:
        return [read(path) for path in paths]
    with multiprocessing.get_context("fork").Pool(workers) as pool:
        return pool.map(read, paths)


def _atl_release_from_filename(filename: str) -> str | None:
    """Return the release field of an ATL granule filename, or None if it has none.

    "ATL03_20241107234251_08052501_007_01_subsetted.h5" -> "007".
    """
    parts = Path(filename).name.split("_")
    return parts[_ATL_RELEASE_FIELD] if len(parts) > _ATL_RELEASE_FIELD else None


def _atl24_granule_on_disk(h5_fn: str | Path, cache_dir: str | Path) -> str:
    """Return the name of the ATL24 granule on disk for an ATL03 file, or "".

    globato leaves the ATL24 granule it classified the file with beside it or in the
    cache. Where several releases are there, this picks the one globato does: built
    from the file's own ATL03 release if there is one, and otherwise the newest.
    """
    fields = Path(h5_fn).name.split("_")
    if len(fields) <= _ATL_RELEASE_FIELD:
        return ""
    names = {
        path.name
        for folder in (Path(h5_fn).parent, Path(cache_dir))
        for path in folder.glob(f"ATL24_{fields[1]}_{fields[2]}_*.h5")
    }
    release = fields[_ATL_RELEASE_FIELD]
    return max(
        names,
        key=lambda name: (_atl_release_from_filename(name) == release, name),
        default="",
    )


def _delta_time_to_yyyymmdd(delta_time: float) -> int:
    """Convert ICESat-2 delta_time (seconds since 2018-01-01) to a YYYYMMDD integer."""
    return int(
        (_ICESAT2_EPOCH + datetime.timedelta(seconds=float(delta_time))).strftime(
            "%Y%m%d",
        ),
    )


def _drop_low_confidence_bathy(
    photons_df: pd.DataFrame,
    min_bathy_confidence: float,
) -> pd.DataFrame:
    """Drop the bathy-floor photons whose ATL24 confidence is below the threshold.

    Photons of every other class are kept whatever their ``bathy_confidence``. A
    threshold of 0 or less, or photons with no ``bathy_confidence`` column (no ATL24
    data), are left as they are.
    """
    if min_bathy_confidence <= 0.0 or "bathy_confidence" not in photons_df.columns:
        return photons_df
    return photons_df[
        (photons_df["class_code"] != SEAFLOOR)
        | (photons_df["bathy_confidence"] >= min_bathy_confidence)
    ]


def _drop_low_signal_confidence(
    photons_df: pd.DataFrame,
    min_confidence_level: int,
) -> pd.DataFrame:
    """Drop the photons whose ATL03 signal confidence is below the minimum level.

    Bathy-floor photons are kept whatever theirs is. The level stored is ATL03's
    confidence for land, which is often low over water, and ATL24 gives those photons
    a confidence of its own (see _drop_low_confidence_bathy).
    """
    if min_confidence_level <= 1 or "confidence" not in photons_df.columns:
        return photons_df
    return photons_df[
        (photons_df["class_code"] == SEAFLOOR)
        | (photons_df["confidence"] >= min_confidence_level)
    ]


# --- Sizing the classification worker pool ----------------------------------
# A subset is classified in memory: its photons expand into ~16 float64 columns
# plus the classifiers' temporaries. Measured on the largest subset of a Southern
# California run (a 448 MiB file), the process grew by 1.7 GB, about 4x the file;
# 6x leaves headroom for denser granules.
_CLASSIFY_BYTES_PER_H5_BYTE = 6
_CLASSIFY_MIN_WORKER_BYTES = 1 << 30
# Beyond this many workers the NSIDC downloads and the disk become the limit.
_CLASSIFY_MAX_WORKERS = 8
# The share of the memory available right now that the pool may plan on using.
_CLASSIFY_MEMORY_SHARE = 0.6
# Workers run at this niceness so an interactive machine stays responsive.
_CLASSIFY_NICE = 5


def classify_worker_count(
    setting: int | str | None,
    h5_files: Sequence[str | Path],
    *,
    cpu_count: int | None = None,
    available_bytes: int | None = None,
    fork_available: bool | None = None,
) -> tuple[int, str]:
    """Decide how many processes should classify a request's granules, and why.

    ``setting`` is the ``icesat2_classify_workers`` option. An integer forces that
    many (1 is the serial path). "auto" sizes the pool from the machine so that a
    laptop is not overloaded: one fewer than its cores, no more than the memory
    available now allows at an estimated `_CLASSIFY_BYTES_PER_H5_BYTE` times the
    largest file per process, and at most `_CLASSIFY_MAX_WORKERS`. Workers are
    forked so that mask trees already built in the parent are shared rather than
    rebuilt; where fork is unavailable the answer is 1.

    Args:
        setting: The configured value, an integer or "auto".
        h5_files: The subset files to be classified; the largest sets the memory
            estimate.
        cpu_count: Stands in for ``os.cpu_count()`` (tests).
        available_bytes: Stands in for ``psutil.virtual_memory().available`` (tests).
        fork_available: Stands in for the platform check (tests).

    Returns:
        ``(count, reason)``, the reason being a short phrase for the log.
    """
    if setting is not None and str(setting).strip().lower() != "auto":
        try:
            forced = int(setting)
        except (TypeError, ValueError):
            logger.warning(
                "icesat2_classify_workers=%r is neither an integer nor 'auto'; "
                "sizing the pool automatically.",
                setting,
            )
        else:
            return max(1, forced), f"icesat2_classify_workers = {forced}"

    if fork_available is None:
        fork_available = (
            sys.platform.startswith("linux")
            and "fork" in multiprocessing.get_all_start_methods()
        )
    if not fork_available:
        return 1, "this platform cannot fork worker processes"

    if cpu_count is None:
        cpu_count = os.cpu_count() or 1
    if available_bytes is None:
        available_bytes = psutil.virtual_memory().available
    largest = max((Path(f).stat().st_size for f in h5_files), default=0)
    per_worker = max(_CLASSIFY_MIN_WORKER_BYTES, _CLASSIFY_BYTES_PER_H5_BYTE * largest)

    by_cpu = max(1, cpu_count - 1)
    by_memory = max(1, int(_CLASSIFY_MEMORY_SHARE * available_bytes // per_worker))
    count = min(by_cpu, by_memory, _CLASSIFY_MAX_WORKERS)
    reason = (
        f"{cpu_count} cores, {available_bytes / 2**30:.1f} GB available, "
        f"~{per_worker / 2**30:.1f} GB per worker for the largest file"
    )
    return count, reason


# --- Fetching ATL08/ATL24 ahead of classification ------------------------------
# globato fetches a granule's ATL08 and ATL24 when it classifies it, one granule
# at a time, and the two together are often a couple of hundred megabytes: with
# the classification itself down to seconds, waiting for them is most of a
# granule's time. They are fetched ahead instead, this many at once.
_AUX_PREFETCH_THREADS = 6
_AUX_PRODUCTS = ("ATL08", "ATL24")
# How long the parent waits for the prefetch child's next report before
# checking that the child is still alive.
_READY_POLL_SECONDS = 5.0

# Granule files are written with zlib at this level, plus the shuffle filter.
# Level 1 gets nearly all of the size savings of higher levels (about a quarter of
# the uncompressed size, with class_code as int8 and no index coordinate) and
# decodes fastest. Older, uncompressed granules are still read as-is.
_GRANULE_COMPLEVEL = 1


def _prefetch_aux_granules(
    h5_files: list[str],
    cache_dir: str,
    threads: int,
    ready: "Queue[str | None]",
) -> None:
    """Fetch the ATL08 and ATL24 granules for each subset, several at a time.

    Runs in a process of its own (see :meth:`IS2Database._start_aux_prefetch`),
    through globato's own lookup, so the files land exactly where its reader
    later looks for them. A file already in the cache costs a directory glob.
    Each subset's path is put on ``ready`` once its files have been looked for,
    whether or not any were found, and ``None`` once all have.
    """

    def fetch(h5_fn: str) -> list[str | None]:
        # Looked up when called, not imported by name, so tests can replace it.
        reader = globato_icesat2.ATL03Reader(
            h5_fn,
            cache_dir=cache_dir,
            classes="1",
        )
        return [reader.fetch_atlxx(h5_fn, name) for name in _AUX_PRODUCTS]

    counts = [0] * len(_AUX_PRODUCTS)
    try:
        with ThreadPoolExecutor(max_workers=threads) as pool:
            futures = {pool.submit(fetch, h5_fn): h5_fn for h5_fn in h5_files}
            for future in as_completed(futures):
                try:
                    found = future.result()
                except Exception:
                    logger.warning(
                        "Fetching aux granules for %s failed; its classification "
                        "will fetch them itself.",
                        Path(futures[future]).name,
                        exc_info=True,
                    )
                else:
                    for i, path in enumerate(found):
                        counts[i] += path is not None
                ready.put(futures[future])
    finally:
        ready.put(None)
    logger.info(
        "Aux granules ready for %d subsets: %s.",
        len(h5_files),
        ", ".join(f"{n} {name}" for name, n in zip(_AUX_PRODUCTS, counts, strict=True)),
    )


# The database object a forked classification worker works through.
_WORKER_DB = None


def _start_classify_worker(config: ivert.utils.configfile.Config, nice: int) -> None:
    """Set up a forked classification worker: one database object, lower priority."""
    global _WORKER_DB  # noqa: PLW0603  (a Pool initializer can only hand state to its tasks through a global)
    with contextlib.suppress(AttributeError, OSError):
        os.nice(nice)
    _WORKER_DB = IS2Database(ivert_config=config)


def _classify_granule(
    db: "IS2Database",
    kwargs: dict,
) -> tuple[list | None, str | None]:
    """Classify one subset, as (its tile records, None).

    If globato could not fetch or apply the subset's ATL08 or ATL24 granule, it is
    (None, the reason) instead, so the rest of the request goes on without it.
    """
    try:
        return db._process_h5_to_nc_tiles(**kwargs), None  # noqa: SLF001
    except AuxiliaryDataError as e:
        return None, str(e)


def _classify_in_worker(job: tuple) -> tuple:
    """Classify one subset in a worker; ``job`` is (granule index, kwargs)."""
    index, kwargs = job
    if _WORKER_DB is None:
        msg = "The classification worker was not set up (_start_classify_worker)."
        raise RuntimeError(msg)
    return index, kwargs["h5_fn"], *_classify_granule(_WORKER_DB, kwargs)


class DatabaseNotFoundError(Exception):
    """No IVERT photon database exists where the configuration points.

    Raised by IS2Database.ensure_index_exists() when neither an index file nor
    any granules are found, i.e. when there is nothing to query and nothing to
    rebuild an index from.
    """


class IS2Database:
    """A tiled database of classified ICESat-2 photons, and the index locating them."""

    # The index file's name, in the database directory (ivert_database_directory).
    INDEX_FILENAME = "_ivert_database_index.nc"

    # Column groups describing how the index is serialized to the NetCDF file.
    # Every column becomes a plain 1-D numeric or string variable over the
    # "record" dimension, so the index reads back as an ordinary DataFrame with
    # no shapely geometry to reconstruct. The bounding boxes are stored exploded
    # into scalar columns (query_bbox_xmin, ..._tmax, data_bbox_xmin, ...) so
    # spatial lookups are vectorized numpy comparisons rather than per-row
    # shapely/geometry work. The polygon footprint is not stored: it is always
    # box(data_bbox), trivially rebuilt from the data_bbox_* columns if needed.
    _INDEX_STR_COLS = (
        "granule_id",
        "filename",
        "source_granule",
        "atl24_granule",
        "laser_name",
        "horizontal_datum",
        "vertical_datum",
    )
    _INDEX_INT_COLS = (
        "numphotons",
        "numphotons_unclassified",
        "numphotons_noise",
        "numphotons_ground",
        "numphotons_canopy",
        "numphotons_canopy_top",
        "numphotons_ice_surface",
        "numphotons_bathy_floor",
        "numphotons_bathy_surface",
        "numphotons_buildings",
        "numphotons_inland_water_surface",
        "downloaded_on_utc",
    )
    # Index columns renamed since earlier versions, mapped new name -> old name.
    # Index files and granule .nc attrs written before a rename still carry the old
    # name, so both read paths fall back to it rather than erroring (index) or
    # silently defaulting to 0 (granule attrs). Note that pre-rename
    # "downloaded_on" values are machine-local dates, not UTC ones.
    _INDEX_LEGACY_COL_NAMES: ClassVar[dict[str, str]] = {
        "downloaded_on_utc": "downloaded_on",
    }
    # Bounding-box bases and per-axis suffixes. xmin/xmax/ymin/ymax are floats;
    # tmin/tmax are YYYYMMDD ints (the box's date range).
    _BBOX_BASES = ("query_bbox", "data_bbox")
    _INDEX_BBOX_FLOAT_COLS = (
        "query_bbox_xmin",
        "query_bbox_xmax",
        "query_bbox_ymin",
        "query_bbox_ymax",
        "data_bbox_xmin",
        "data_bbox_xmax",
        "data_bbox_ymin",
        "data_bbox_ymax",
    )
    _INDEX_BBOX_INT_COLS = (
        "query_bbox_tmin",
        "query_bbox_tmax",
        "data_bbox_tmin",
        "data_bbox_tmax",
    )
    _INDEX_ZBOUNDS_COLS = ("zbounds_zmin", "zbounds_zmax")

    @classmethod
    def _stored_col_name(cls, col: str, source: Container[object]) -> str:
        """Return the name `col` is actually stored under in `source`.

        `source` is anything supporting `in` over its field names (an xarray
        Dataset read from an index file, or a granule's global-attrs dict). Falls
        back to the pre-rename name when only that one is present, so files
        written by older versions still read correctly. Returns `col` unchanged
        when neither is present, leaving the caller's own missing-field handling
        (a KeyError, or a .get() default) to apply.
        """
        if col in source:
            return col
        legacy = cls._INDEX_LEGACY_COL_NAMES.get(col)
        if legacy is not None and legacy in source:
            return legacy
        return col

    @staticmethod
    def bbox_cols(base: str) -> tuple[str, ...]:
        """Return the six scalar column names for a bbox base, in canonical order."""
        return (
            f"{base}_xmin",
            f"{base}_xmax",
            f"{base}_ymin",
            f"{base}_ymax",
            f"{base}_tmin",
            f"{base}_tmax",
        )

    @classmethod
    def _bbox_to_cols(cls, base: str, bbox: Sequence[float] | np.ndarray) -> dict:
        """Explode a 6-element [xmin, xmax, ymin, ymax, tmin, tmax] bbox to scalars."""
        c = cls.bbox_cols(base)
        return {
            c[0]: float(bbox[0]),
            c[1]: float(bbox[1]),
            c[2]: float(bbox[2]),
            c[3]: float(bbox[3]),
            c[4]: int(bbox[4]),
            c[5]: int(bbox[5]),
        }

    def __init__(
        self,
        ivert_config: ivert.utils.configfile.Config | None = None,
    ) -> None:
        """Open the photon database that the configuration points to.

        Args:
            ivert_config: The IVERT configuration. If None, read the default one.
        """
        # Define the structure of the object.
        if ivert_config is None:
            self.config = ivert.utils.configfile.Config()
        else:
            self.config = ivert_config

        # The index, once read.
        self.gdf: pd.DataFrame | None = None
        self.last_gdf_bbox: tuple | None = None
        self.last_gdf_date_range: tuple[int, int] | None = None
        self.last_gdf_result = None
        self._warned_of_atl24 = False

        # For now, we only build this database in WGS84 / EGM2008 coordinates.
        # Can experiment with other coordinate systems later.
        self.crs = "EPSG:4326+3855"

        self.granules_dir = Path(self.config.ivert_database_directory)
        # The index always sits with the granules it lists, so the two can't part.
        self.db_fname = self.granules_dir / self.INDEX_FILENAME
        self.icesat2_download_dir = Path(self.config.icesat2_download_directory)
        self.landmask_dir = Path(self.config.ivert_landmask_directory)

    def create_new_database(
        self,
        *,
        populate: bool = True,
        overwrite: bool = False,
    ) -> pd.DataFrame:
        """Create a new database from scratch.

        Args:
            populate: Whether to populate the database with the data from the tiles.
            overwrite: Whether to overwrite the database if it already exists.

        Raises:
            OSError if database file cannot be created or already exists and overwrite
            is False.

        Returns:
            pandas.DataFrame containing the granule records from the database.

        """
        index_file = self.db_fname
        if overwrite:
            if index_file.exists():
                logger.info("Removing old %s", index_file.name)
                index_file.unlink()

        elif index_file.exists():
            msg = "Database file already exists. Use overwrite=True to overwrite it."
            raise OSError(msg)

        if populate:
            nc_files = self.granule_files()

            records = []
            # 'disable=None' tells tqdm to draw the bar only when attached to a
            # terminal, and stay silent when output is redirected to a file or a
            # pipe. Log records are routed through tqdm.write() meanwhile, so a
            # warning about an unreadable file doesn't break the bar.
            with tqdm.contrib.logging.logging_redirect_tqdm():
                for nc_fn in tqdm.tqdm(
                    nc_files,
                    disable=None if logger.isEnabledFor(logging.INFO) else True,
                    unit="file",
                    desc="Reading granules",
                ):
                    meta = self._read_nc_metadata(nc_fn)
                    if meta is not None:
                        records.append(meta)

            if records:
                gdf = pd.DataFrame(records)[list(self._empty_db_dict().keys())]
            else:
                gdf = pd.DataFrame(self._empty_db_dict()).drop(
                    labels=0,
                    axis="index",
                )

        else:
            gdf = pd.DataFrame(self._empty_db_dict()).drop(labels=0, axis="index")

        self._write_index(gdf)
        if index_file.exists():
            logger.debug(
                "Created %s with %d records.",
                index_file.name,
                len(gdf),
            )
        else:
            msg = "Failed to create"
            raise OSError(msg, index_file.name)

        # This becomes the new database for this object.
        self.gdf = gdf

        return gdf

    def granule_files(self) -> list[Path]:
        """Return the paths of the .nc granule files in the granules directory, sorted.

        The index file lives in that same directory and also ends in .nc, so it
        is explicitly skipped. Returns an empty list if the directory does not
        exist.
        """
        granules_dir = self.granules_dir
        if not granules_dir.is_dir():
            return []

        index_fn = self.db_fname.name
        return sorted(
            path
            for path in granules_dir.iterdir()
            if path.suffix.lower() == ".nc" and path.name != index_fn
        )

    def ensure_index_exists(self) -> None:
        """Check that this database's index file is in place before it is queried.

        A query only ever touches the index, so an index that has been deleted
        or was never built makes an otherwise-complete database look empty and
        fails deep inside the query with an unhelpful traceback. Check it up
        front instead:

          * index present                       -> nothing to do.
          * index missing, but granules on disk -> warn and rebuild it in place.
          * neither one                         -> DatabaseNotFoundError.

        Raises:
            DatabaseNotFoundError if no index file exists and there are no granules
            to rebuild it from.

        """
        if self.db_fname.exists():
            return

        granule_fnames = self.granule_files()

        if not granule_fnames:
            msg = (
                "No IVERT ICESat-2 photon database exists where IVERT is looking for "
                "it. Neither the index file nor any .nc granule files were found.\n"
                f"  index file:         {self.db_fname}\n"
                f"  granules directory: {self.granules_dir}\n"
                "Run 'ivert database download <bbox or DEM>' to begin creating an "
                "IVERT database, or point IVERT at an existing one with 'ivert "
                "options ivert_database_directory=<path>'."
            )
            raise DatabaseNotFoundError(msg)

        logger.warning(
            "The database index '%s' is missing, but %d granule file(s) are present "
            "in %s. Rebuilding the index in place; this may take a few moments.",
            self.db_fname.name,
            len(granule_fnames),
            self.granules_dir,
        )
        self.create_new_database(populate=True, overwrite=True)

    @classmethod
    def _empty_db_dict(cls) -> dict:
        """Return a one-row dict defining the index schema and canonical column order.

        Used to construct a blank DataFrame and as the single source of truth for
        column ordering (its key order) throughout the index read/write code.
        """
        d: dict[str, list] = {
            "granule_id": ["placeholder"],
            "filename": ["placeholder"],
            "source_granule": ["placeholder"],
            "atl24_granule": [""],
            "laser_name": ["all"],
        }
        for base in cls._BBOX_BASES:
            for col in cls.bbox_cols(base):
                d[col] = [0]
        d["zbounds_zmin"] = [0.0]
        d["zbounds_zmax"] = [0.0]
        for col in cls._INDEX_INT_COLS:
            d[col] = [0]
        d["horizontal_datum"] = ["EPSG:4326"]
        d["vertical_datum"] = ["EPSG:4979"]
        return d

    @classmethod
    def _index_record_from_attrs(cls, attrs: dict, filename: str) -> dict:
        """Build a scalar-column index record from a granule's (list-form) attrs.

        `attrs` holds granule metadata in the same shape as the .nc granule-file
        global attributes: query_bbox / data_bbox as 6-element sequences and
        zbounds as a 2-element sequence. The result is a flat dict of scalar
        values matching the index schema (see _empty_db_dict). The polygon
        footprint is omitted; it is always box(data_bbox).
        """
        record: dict[str, str | float | int] = {
            "granule_id": str(
                attrs.get("granule_id", Path(filename).stem),
            ),
            "filename": filename,
            "source_granule": str(
                attrs.get(
                    "source_granule",
                    cls._source_granule_from_filename(filename),
                ),
            ),
            "atl24_granule": str(attrs.get("atl24_granule", "")),
            "laser_name": str(attrs.get("laser_name", "all")),
        }
        record.update(
            cls._bbox_to_cols(
                "query_bbox",
                attrs.get("query_bbox", [0.0, 0.0, 0.0, 0.0, 0, 0]),
            ),
        )
        record.update(cls._bbox_to_cols("data_bbox", attrs["data_bbox"]))
        zb = attrs.get("zbounds", [float("nan"), float("nan")])
        record["zbounds_zmin"] = float(zb[0])
        record["zbounds_zmax"] = float(zb[1])
        for col in cls._INDEX_INT_COLS:
            record[col] = int(attrs.get(cls._stored_col_name(col, attrs), 0))
        record["horizontal_datum"] = str(attrs.get("horizontal_datum", ""))
        record["vertical_datum"] = str(attrs.get("vertical_datum", ""))
        return record

    @classmethod
    def _read_nc_metadata(cls, nc_fn: str | Path) -> dict | None:
        """Read metadata attrs from a NetCDF granule file without loading photon arrays.

        This is deliberately fast: xarray reads only the file header, not the data.
        Returns a scalar-column index record (see _index_record_from_attrs), or
        None if the file's metadata can't be read.
        """
        try:
            with xarray.open_dataset(nc_fn) as ds:
                attrs = dict(ds.attrs)
            return cls._index_record_from_attrs(attrs, Path(nc_fn).name)
        except (OSError, ValueError, KeyError) as e:
            logger.warning(
                "Could not read metadata from %s: %s",
                Path(nc_fn).name,
                e,
            )
            return None

    @staticmethod
    def _query_bbox_suffix(query_bbox: tuple) -> str:
        """Return the filename suffix that identifies a query bounding box.

        Format: _<W|E><xmin>_<W|E><xmax>_<S|N><ymin>_<S|N><ymax>_<tmin>_<tmax>
        """

        def _lon_tag(v: float) -> str:
            return f"{'W' if v < 0 else 'E'}{abs(float(v)):09.5f}"

        def _lat_tag(v: float) -> str:
            return f"{'S' if v < 0 else 'N'}{abs(float(v)):08.5f}"

        xmin, xmax, ymin, ymax, tmin, tmax = query_bbox
        return (
            f"_{_lon_tag(xmin)}_{_lon_tag(xmax)}"
            f"_{_lat_tag(ymin)}_{_lat_tag(ymax)}"
            f"_{int(tmin)}_{int(tmax)}"
        )

    # The suffix built by _query_bbox_suffix(), at the end of a filename's stem.
    _QUERY_SUFFIX_RE = re.compile(
        r"_[EW]\d{3}\.\d{5}_[EW]\d{3}\.\d{5}_[NS]\d{2}\.\d{5}_[NS]\d{2}\.\d{5}_\d+_\d+$",
    )

    @classmethod
    def _granule_stem(cls, filename: str | Path) -> str:
        """Return a granule's filename without directory, extension or query suffix."""
        return cls._QUERY_SUFFIX_RE.sub("", Path(filename).stem)

    @classmethod
    def _subset_cache_filename(cls, h5_fn: str, query_bbox: tuple) -> str:
        """Name a downloaded Harmony subset after the granule and the box it was cut to.

        Harmony names every subset of a granule alike, whatever box it was cut to,
        and fetchez keeps any file that already exists rather than fetching it again.
        Adjacent parts of a request share granules, so under Harmony's name the second
        part would read the first part's subset and find none of its own photons in
        it. The query suffix keeps each part's subsets apart. The granule id fields
        stay in front, where globato and the release check read them.
        """
        return cls._granule_stem(h5_fn) + cls._query_bbox_suffix(query_bbox) + ".h5"

    def storage_tiles(self) -> list[tuple[float, float, float, float]]:
        """Return the database's distinct (xmin, xmax, ymin, ymax) storage tiles."""
        gdf = self.open_gdf()
        if gdf is None or len(gdf) == 0:
            return []
        cols = [
            "query_bbox_xmin",
            "query_bbox_xmax",
            "query_bbox_ymin",
            "query_bbox_ymax",
        ]
        return [
            (float(xmin), float(xmax), float(ymin), float(ymax))
            for xmin, xmax, ymin, ymax in gdf[cols].drop_duplicates().to_numpy()
        ]

    def _store_landmasks(self, storage_tiles: Sequence[BBox | BBoxWithDates]) -> None:
        """Copy the cached OSM landmask of each storage tile into the landmask store.

        Only from the cache, which globato has just filled for these tiles; a tile
        it could not fill is left for a validation to fetch. Never fails a download.
        """
        try:
            ivert.landmask.ensure_landmasks(
                storage_tiles,
                self.landmask_dir,
                self.icesat2_download_dir,
                fetch=False,
            )
        except Exception:
            logger.warning(
                "Could not store the landmasks of this part; validations will "
                "rebuild them when needed.",
                exc_info=True,
            )

    @classmethod
    def _nc_filename(cls, h5_fn: str, query_bbox: tuple) -> str:
        """Build a unique .nc filename: the granule base name plus the query bbox.

        Format:
        <granule_base>_<W|E><xmin>_<W|E><xmax>_<S|N><ymin>_<S|N><ymax>_<tmin>_<tmax>.nc

        This ensures that the same granule downloaded for different query regions or
        time spans produces distinct files rather than overwriting each other. A query
        suffix already on the h5 name (see _subset_cache_filename) is not repeated.
        """
        return cls._granule_stem(h5_fn) + cls._query_bbox_suffix(query_bbox) + ".nc"

    # Matches the "_<W|E><xmin>_<W|E><xmax>_<S|N><ymin>_<S|N><ymax>_<tmin>_<tmax>.nc"
    # suffix appended by _nc_filename(), so the source granule id can be recovered from
    # any nc filename regardless of which query bbox/dates produced it.
    _NC_SUFFIX_RE = re.compile(
        r"_[EW]\d{3}\.\d{5}_[EW]\d{3}\.\d{5}_[NS]\d{2}\.\d{5}_[NS]\d{2}\.\d{5}_\d+_\d+\.nc$",
    )

    @classmethod
    def _source_granule_from_filename(cls, filename: str) -> str:
        """Recover the original NASA granule id from a database/nc filename.

        Strips the bbox/date suffix appended by _nc_filename(), so that the same granule
        downloaded under different query regions or dates is still recognized as the
        same underlying source data (used to match records for --replace).
        """
        return cls._NC_SUFFIX_RE.sub("", filename)

    @staticmethod
    def _h5_along_track_m(h5_fn: str, beams: Iterable[str]) -> dict:
        """Read what each photon of the given beams needs for its along-track distance.

        Cumulative along-track distance is the sum of ``segment_length`` over the
        geolocation segments before the photon's, plus the photon's own
        ``dist_ph_along`` within it. The photons of a beam are stored segment
        after segment, ``segment_ph_cnt[i]`` of them for segment ``i``, which is
        how globato numbers them too (``ph_index_within_seg``).

        Returns ``{beam: (segment_id, segment_start_row, along_track_m)}`` with
        ``along_track_m`` in photon (heights) order; a beam missing from the file
        is left out.
        """
        tables = {}
        with h5py.File(h5_fn, "r") as f:
            for beam in beams:
                try:
                    dist_ph_along = f[f"{beam}/heights/dist_ph_along"][...]
                    segment_id = f[f"{beam}/geolocation/segment_id"][...]
                    seg_ph_cnt = f[f"{beam}/geolocation/segment_ph_cnt"][...]
                    seg_length = f[f"{beam}/geolocation/segment_length"][...]
                except KeyError:
                    continue

                n = len(dist_ph_along)
                seg_starts = np.concatenate(([0], np.cumsum(seg_ph_cnt)[:-1]))
                seg_cumul_start = np.concatenate(([0.0], np.cumsum(seg_length[:-1])))
                seg_of_ph = np.repeat(np.arange(len(seg_ph_cnt)), seg_ph_cnt)[:n]
                along = seg_cumul_start[seg_of_ph] + dist_ph_along[: len(seg_of_ph)]
                tables[beam] = (segment_id, seg_starts, along)
        return tables

    @staticmethod
    def _along_track_of_photons(df: pd.DataFrame, tables: dict) -> np.ndarray:
        """Look up each photon's along-track distance by beam, segment and place in it.

        The lookup is by the photon's row in the file (``ph_segment_id`` and
        ``ph_index_within_seg``, which globato carries through), not by its
        coordinates: globato moves ATL24 bathymetry photons to ATL24's positions,
        so their coordinates no longer match the file. NaN where a photon's
        segment is not in the file's table.
        """
        out = np.full(len(df), np.nan)
        # globato yields the beam name as 4 bytes; a str is accepted too.
        lasers = np.char.decode(df["laser"].to_numpy().astype("S4"))
        seg = df["ph_segment_id"].to_numpy()
        idx = df["ph_index_within_seg"].to_numpy()
        for beam, (segment_id, seg_starts, along) in tables.items():
            sel = np.flatnonzero(lasers == beam)
            if len(sel) == 0 or len(segment_id) == 0:
                continue
            pos = np.clip(np.searchsorted(segment_id, seg[sel]), 0, len(segment_id) - 1)
            rows = seg_starts[pos] + idx[sel] - 1
            ok = (segment_id[pos] == seg[sel]) & (rows >= 0) & (rows < len(along))
            out[sel[ok]] = along[rows[ok]]
        return out

    @staticmethod
    def _validate_vertical_datum(raw_value: str) -> str:
        """Validate and normalize icesat2_vertical_datum to 'ellipsoid' or 'geoid'."""
        normalized = str(raw_value).strip().lower()
        if normalized not in ("ellipsoid", "geoid"):
            msg = (
                f"Invalid icesat2_vertical_datum value: {raw_value!r}. "
                "Must be 'ellipsoid' or 'geoid' (case-insensitive)."
            )
            raise ValueError(msg)
        return normalized

    @staticmethod
    def _vertical_datum_to_vertical_epsg(vertical_datum: str) -> str:
        """Map a validated vertical_datum value to its vertical EPSG code string."""
        return "EPSG:4979" if vertical_datum == "ellipsoid" else "EPSG:3855"

    # Maps IVERT's internal vertical-datum EPSG codes to the literal strings
    # globato.read()'s vertical_datum kwarg accepts. globato silently falls back
    # to "ellipsoid" for any value it doesn't recognize (it does not raise), so
    # passing an EPSG code straight through would be a silent no-op rather than
    # an error -- always go through this lookup instead.
    _EPSG_TO_GLOBATO_VERTICAL_DATUM: ClassVar[dict[str, str]] = {
        "EPSG:4979": "ellipsoid",
        "EPSG:3855": "geoid",
    }

    # Kept separately from the mapping above so a divergence between the two
    # (e.g. if globato's ICESat2Reader changes its accepted vocabulary) is
    # caught explicitly rather than silently mis-mapped.
    _GLOBATO_ACCEPTED_VERTICAL_DATUMS = frozenset(
        {"ellipsoid", "ellipsoid-mean-tide", "geoid", "geoid-mean-tide"},
    )

    @classmethod
    def _vertical_epsg_to_globato_datum(cls, vertical_epsg: str) -> str:
        """Map an IVERT vertical-datum EPSG code to the literal globato.read() expects.

        Raises ValueError if the EPSG code has no known mapping, or if the mapped
        value isn't one globato's ICESat2Reader currently accepts.
        """
        try:
            globato_datum = cls._EPSG_TO_GLOBATO_VERTICAL_DATUM[vertical_epsg]
        except KeyError:
            msg = (
                f"No globato vertical_datum mapping for {vertical_epsg!r}. "
                "Known mappings: "
                f"{cls._EPSG_TO_GLOBATO_VERTICAL_DATUM}."
            )
            raise ValueError(msg) from None

        if globato_datum not in cls._GLOBATO_ACCEPTED_VERTICAL_DATUMS:
            msg = (
                f"Mapped globato vertical_datum {globato_datum!r} (from "
                f"{vertical_epsg!r}) is not one of globato's accepted values "
                f"{sorted(cls._GLOBATO_ACCEPTED_VERTICAL_DATUMS)}. globato's "
                "ICESat2Reader may have changed its accepted vertical_datum "
                "vocabulary; update _EPSG_TO_GLOBATO_VERTICAL_DATUM / "
                "_GLOBATO_ACCEPTED_VERTICAL_DATUMS to match."
            )
            raise ValueError(msg)
        return globato_datum

    def _classify_h5(
        self,
        h5_fn: str,
        query_bbox: tuple,
        classes_to_keep: Sequence[int] = (1, 2, 3, 6, 7, 40, 41, 42),
        min_confidence_level: int = 1,
        *,
        use_external_masks: bool = True,
    ) -> tuple[pd.DataFrame, str] | None:
        """Classify an ATL03 HDF5 file with globato and return its photons over a box.

        This is the expensive step, so it is done once per granule and box; the
        result can then be cut into storage tiles without reading the file again.

        Returns (photons, vertical_datum), where photons holds only the classes in
        classes_to_keep with the columns the database stores, or None if no
        photons survived filtering.
        """
        vertical_datum = self._validate_vertical_datum(
            self.config.icesat2_vertical_datum,
        )
        vertical_datum = self._vertical_datum_to_vertical_epsg(vertical_datum)

        classes_str = "/".join([str(int(c)) for c in classes_to_keep])
        region_str = f"{query_bbox[0]}/{query_bbox[1]}/{query_bbox[2]}/{query_bbox[3]}"

        # The reader's options go on the stream-init hook: fetchez (since #471) no
        # longer hands options given to globato.read() on to the reader. region
        # stays with read(), which gives it to the reader itself.
        stream = globato.read(
            h5_fn,
            data_type="icesat-atl03",  # globato's ATL03 reader
            region=region_str,
        ).pipe(
            "stream-init",
            classes=classes_str,
            vertical_datum=self._vertical_epsg_to_globato_datum(vertical_datum),
            reject_failed_qa=True,
            atl_version=normalize_atl_version(self.config.nsidc_atl_version),
            cache_dir=str(self.icesat2_download_dir),  # a string, for globato
            use_external_masks=use_external_masks,
        )

        chunks = [pd.DataFrame(chunk) for chunk in stream]

        if not chunks:
            return None

        df = pd.concat(chunks, ignore_index=True)
        df = df.rename(columns={"ph_h_classed": "class_code"})

        # Temporal filter
        if "delta_time" in df.columns:
            dt_min = _yyyymmdd_to_delta_time(query_bbox[4])
            dt_max = _yyyymmdd_to_delta_time(query_bbox[5])
            df = df[(df["delta_time"] >= dt_min) & (df["delta_time"] < dt_max)]

        if len(df) == 0:
            return None

        df = _drop_low_signal_confidence(df, min_confidence_level)
        if len(df) == 0:
            return None

        # Each photon's cumulative along-track distance, looked up by its row in
        # the file (see _along_track_of_photons).
        if {"laser", "ph_segment_id", "ph_index_within_seg"} <= set(df.columns):
            beams = sorted(set(np.char.decode(df["laser"].to_numpy().astype("S4"))))
            tables = self._h5_along_track_m(h5_fn, beams)
            df = df.assign(along_track_m=self._along_track_of_photons(df, tables))

        # Keep only the columns needed for validation; drop large/redundant ones.
        keep_cols = [
            "x",
            "y",
            "z",
            "class_code",
            "bathy_confidence",
            "delta_time",
            "confidence",
            "laser",
            "along_track_m",
        ]
        df = df[[c for c in keep_cols if c in df.columns]].copy()

        return df, vertical_datum

    @classmethod
    def _granule_attrs(
        cls,
        df: pd.DataFrame,
        nc_fn: str | Path,
        query_bbox: tuple,
        base_attrs: dict,
    ) -> dict:
        """Return the global attributes of a granule file holding the photons in df.

        Everything that describes the photons themselves (data_bbox, zbounds, the
        per-class counts) is computed from df. base_attrs supplies the rest:
        'source_granule', 'downloaded_on_utc', 'horizontal_datum' and
        'vertical_datum', and optionally 'laser_name' and 'atl24_granule' (the ATL24
        file that the class-40 photons came from).
        """
        xmin, xmax = float(df["x"].min()), float(df["x"].max())
        ymin, ymax = float(df["y"].min()), float(df["y"].max())
        zmin = float(df["z"].min()) if "z" in df.columns else float("nan")
        zmax = float(df["z"].max()) if "z" in df.columns else float("nan")
        if "delta_time" in df.columns:
            tmin = int(_delta_time_to_yyyymmdd(float(df["delta_time"].min())))
            tmax = int(_delta_time_to_yyyymmdd(float(df["delta_time"].max())))
        else:
            tmin, tmax = int(query_bbox[4]), int(query_bbox[5])

        cc = df["class_code"]
        return {
            "granule_id": Path(nc_fn).stem,
            "source_granule": str(base_attrs["source_granule"]),
            "atl24_granule": str(base_attrs.get("atl24_granule", "")),
            "laser_name": str(base_attrs.get("laser_name", "all")),
            "query_bbox": [float(v) for v in query_bbox[:4]]
            + [int(v) for v in query_bbox[4:]],
            "data_bbox": [xmin, xmax, ymin, ymax, tmin, tmax],
            "zbounds": [zmin, zmax],
            "numphotons": len(df),
            "numphotons_unclassified": int(np.count_nonzero(cc == UNCLASSIFIED)),
            "numphotons_noise": int(np.count_nonzero(cc == NOISE)),
            "numphotons_ground": int(np.count_nonzero(cc == GROUND)),
            "numphotons_canopy": int(np.count_nonzero(cc == CANOPY)),
            "numphotons_canopy_top": int(np.count_nonzero(cc == TOP_CANOPY)),
            "numphotons_ice_surface": int(np.count_nonzero(cc == LAND_ICE)),
            "numphotons_buildings": int(np.count_nonzero(cc == BUILDINGS)),
            "numphotons_bathy_floor": int(np.count_nonzero(cc == SEAFLOOR)),
            "numphotons_bathy_surface": int(
                np.count_nonzero(cc == NEARSHORE_WATER_SURFACE),
            ),
            "numphotons_inland_water_surface": int(
                np.count_nonzero(cc == INLAND_WATER_SURFACE),
            ),
            "downloaded_on_utc": int(base_attrs["downloaded_on_utc"]),
            "horizontal_datum": str(base_attrs["horizontal_datum"]),
            "vertical_datum": str(base_attrs["vertical_datum"]),
        }

    @staticmethod
    def _save_nc(df: pd.DataFrame, nc_fn: str | Path, attrs: dict) -> None:
        """Write photons and their global attributes to a NetCDF granule file.

        class_code is stored as int8, the row-number 'index' coordinate is left
        out, and every variable is zlib-compressed with the shuffle filter.
        """
        df = df.reset_index(drop=True)
        if "class_code" in df.columns:
            cc = df["class_code"]
            int8 = np.iinfo(np.int8)
            if len(cc) and (cc.min() < int8.min or cc.max() > int8.max):
                msg = f"class_code values {cc.min()}..{cc.max()} don't fit in int8."
                raise ValueError(msg)
            df = df.assign(class_code=cc.astype(np.int8))

        xr_ds = xarray.Dataset.from_dataframe(df).drop_vars("index")
        xr_ds.attrs = attrs

        # There is nothing to chunk in an empty file, so leave it uncompressed.
        encoding = {}
        if len(df):
            encoding = {
                var: {"zlib": True, "complevel": _GRANULE_COMPLEVEL, "shuffle": True}
                for var in xr_ds.data_vars
            }

        Path(nc_fn).parent.mkdir(parents=True, exist_ok=True)
        xr_ds.to_netcdf(nc_fn, encoding=encoding)

    @staticmethod
    def _read_granule_nc(nc_fn: str | Path) -> tuple[pd.DataFrame, dict]:
        """Read a granule file's photons and global attributes.

        Reads files in the current format as well as older ones, which are
        uncompressed, carry an 'index' coordinate and store class_code as int64.
        Either way, the photons come back with a plain RangeIndex and class_code
        as int8.
        """
        with xarray.open_dataset(nc_fn) as ds:
            df = ds.to_dataframe().reset_index(drop=True)
            attrs = dict(ds.attrs)

        if "index" in df.columns:
            df = df.drop(columns="index")
        if "class_code" in df.columns:
            df["class_code"] = df["class_code"].astype(np.int8)
        return df, attrs

    def _write_nc(
        self,
        df: pd.DataFrame,
        h5_fn: str,
        nc_fn: str,
        query_bbox: tuple,
        vertical_datum: str,
        *,
        progress: str = "",
    ) -> dict:
        """Save classified photons as a NetCDF granule file and return its index record.

        The file carries rich metadata attributes so the database can be rebuilt
        from headers alone.
        """
        metadata_attrs = self._granule_attrs(
            df,
            nc_fn,
            query_bbox,
            {
                "source_granule": self._granule_stem(h5_fn),
                "atl24_granule": _atl24_granule_on_disk(
                    h5_fn,
                    self.icesat2_download_dir,
                )
                if (df["class_code"] == SEAFLOOR).any()
                else "",
                "downloaded_on_utc": datetime.datetime.now(datetime.UTC).strftime(
                    "%Y%m%d",
                ),
                "horizontal_datum": "EPSG:4326",
                "vertical_datum": vertical_datum,
            },
        )
        self._save_nc(df, nc_fn, metadata_attrs)
        logger.info(
            "%sSaved %s (%s photons, %s ground, %s bathy).",
            progress,
            Path(nc_fn).name,
            f"{metadata_attrs['numphotons']:,}",
            f"{metadata_attrs['numphotons_ground']:,}",
            f"{metadata_attrs['numphotons_bathy_floor']:,}",
        )

        return self._index_record_from_attrs(metadata_attrs, Path(nc_fn).name)

    # The start of the name of a file that records a storage tile as downloaded
    # though no photons were kept for it; see _write_empty_tile().
    EMPTY_TILE_PREFIX = "EMPTY_TILE"

    @classmethod
    def is_empty_tile(cls, filename: str | Path) -> bool:
        """Return True if filename names an empty-tile marker, not a granule file."""
        return Path(filename).name.startswith(cls.EMPTY_TILE_PREFIX)

    @classmethod
    def empty_tile_rows(cls, gdf: pd.DataFrame) -> pd.Series:
        """Return a boolean Series marking the empty-tile markers in an index's rows."""
        return gdf["filename"].map(cls.is_empty_tile).astype(bool)

    def _write_empty_tile(self, tile_bbox: tuple, vertical_datum: str) -> dict:
        """Record a storage tile as downloaded although no photons were kept for it.

        The download only requests what the index does not cover yet, and coverage
        comes from the records' query boxes, so a tile left with no photons would
        otherwise be requested again by every later download. The marker is a granule
        file with no photons: its query_bbox is the tile and the part's dates, and its
        data_bbox has no extent (NaN), so no query ever reads it. Being a file, it
        survives 'ivert database rebuild'. Returns its index record.
        """
        nc_fn = self.granules_dir / (
            self.EMPTY_TILE_PREFIX + self._query_bbox_suffix(tile_bbox) + ".nc"
        )
        attrs = self._granule_attrs(
            _NO_PHOTONS,
            nc_fn,
            tile_bbox,
            {
                "source_granule": self.EMPTY_TILE_PREFIX,
                "downloaded_on_utc": datetime.datetime.now(datetime.UTC).strftime(
                    "%Y%m%d",
                ),
                "horizontal_datum": "EPSG:4326",
                "vertical_datum": vertical_datum,
            },
        )
        self._save_nc(_NO_PHOTONS, nc_fn, attrs)
        return self._index_record_from_attrs(attrs, nc_fn.name)

    @classmethod
    def clip_granule_file(
        cls,
        nc_fn: str | Path,
        cuboids: Sequence[BBoxWithDates],
        out_dir: str | Path,
    ) -> list[dict]:
        """Write a granule file's photons in each cuboid to a file of its own.

        Each (xmin, xmax, ymin, ymax, tmin, tmax) cuboid, with tmin/tmax as YYYYMMDD,
        becomes the query_bbox of a new file in out_dir, named like any granule file
        for that box. Boxes are half-open, as in read_granule(): x < xmax, y < ymax,
        and dates before tmax, so a photon on a shared edge goes to exactly one
        piece. Every column is kept. The new files keep the original's source
        granule, download date and datums; their photon bounds and per-class counts
        are recomputed. A cuboid holding no photons writes no file, except that an
        empty-tile marker (see _write_empty_tile) is cut into markers of its own, so
        the coverage it records is kept.

        Returns:
            The index records (see _index_record_from_attrs) of the files written.

        """
        df, attrs = cls._read_granule_nc(nc_fn)

        base_attrs = {
            "source_granule": attrs.get(
                "source_granule",
                cls._source_granule_from_filename(Path(nc_fn).name),
            ),
            "atl24_granule": attrs.get("atl24_granule", ""),
            "laser_name": attrs.get("laser_name", "all"),
            "downloaded_on_utc": attrs.get(
                cls._stored_col_name("downloaded_on_utc", attrs),
                0,
            ),
            "horizontal_datum": attrs.get("horizontal_datum", "EPSG:4326"),
            "vertical_datum": attrs.get("vertical_datum", "EPSG:4979"),
        }

        is_marker = cls.is_empty_tile(nc_fn)
        records = []
        for cuboid in cuboids:
            piece = cls._photons_in_bbox(df, cuboid[:4])
            if "delta_time" in piece.columns:
                dt = piece["delta_time"]
                piece = piece[
                    (dt >= _yyyymmdd_to_delta_time(cuboid[4]))
                    & (dt < _yyyymmdd_to_delta_time(cuboid[5]))
                ]
            if len(piece) == 0 and not is_marker:
                continue
            out_fn = Path(out_dir) / (
                cls._granule_stem(nc_fn) + cls._query_bbox_suffix(cuboid) + ".nc"
            )
            piece_attrs = cls._granule_attrs(piece, out_fn, cuboid, base_attrs)
            cls._save_nc(piece, out_fn, piece_attrs)
            records.append(cls._index_record_from_attrs(piece_attrs, out_fn.name))
        return records

    @staticmethod
    def _photons_in_bbox(df: pd.DataFrame, bbox: BBox) -> pd.DataFrame:
        """Return the photons inside a box, by the same edge rule as read_granule()."""
        return df[
            (df["x"] >= bbox[0])
            & (df["x"] < bbox[1])
            & (df["y"] >= bbox[2])
            & (df["y"] < bbox[3])
        ]

    def _process_h5_to_nc_tiles(
        self,
        h5_fn: str,
        query_bbox: tuple,
        tiles: list,
        *,
        classes_to_keep: Sequence[int] = (1, 2, 3, 6, 7, 40, 41, 42),
        overwrite: bool = False,
        min_confidence_level: int = 1,
        min_bathy_confidence: float = 0.0,
        granule_num: int | None = None,
        total_granules: int | None = None,
        use_external_masks: bool = True,
    ) -> list[dict]:
        """Classify one downloaded subset and store it as one .nc file per storage tile.

        The subset was cut by Harmony to ``query_bbox``; it is classified once, and
        its photons are then dealt out to ``tiles``, a list of (tile_bbox, nc_fn)
        pairs that partition that box. A tile that already has its file keeps it
        unless ``overwrite`` is set, and a tile that receives no photons gets no
        file. Bathy-floor (class 40) photons with an ATL24 confidence below
        ``min_bathy_confidence`` are dropped before the photons are dealt out.

        Returns the index records of the tiles that have a file.
        """
        records = []
        to_write = []
        for tile_bbox, nc_fn in tiles:
            if Path(nc_fn).exists() and not overwrite:
                meta = self._read_nc_metadata(nc_fn)
                if meta is not None:
                    records.append(meta)
            else:
                to_write.append((tile_bbox, nc_fn))

        if not to_write:
            return records

        classified = self._classify_h5(
            h5_fn,
            query_bbox,
            classes_to_keep=classes_to_keep,
            min_confidence_level=min_confidence_level,
            use_external_masks=use_external_masks,
        )
        if classified is None:
            return records
        df, vertical_datum = classified
        df = _drop_low_confidence_bathy(df, min_bathy_confidence)

        progress = (
            f"{granule_num}/{total_granules} "
            if granule_num is not None and total_granules is not None
            else ""
        )
        for tile_bbox, nc_fn in to_write:
            tile_df = self._photons_in_bbox(df, tile_bbox)
            if len(tile_df) == 0:
                continue
            records.append(
                self._write_nc(
                    tile_df,
                    h5_fn,
                    nc_fn,
                    tile_bbox,
                    vertical_datum,
                    progress=progress,
                ),
            )
        return records

    def _start_aux_prefetch(
        self,
        h5_files: list,
    ) -> "tuple[BaseProcess, Queue[str | None]] | None":
        """Start fetching the subsets' ATL08 and ATL24 granules in a child process.

        Returns ``(child, ready)``: the child process to join, and a queue on
        which it reports each subset's path once that subset's files have been
        looked for, then ``None``. Returns ``None`` where fork is unavailable, in
        which case the classifiers fetch for themselves as before. The fetching
        happens in a forked child rather than in threads here, because the
        classification pool forks this process too, and forking with live
        threads is unsafe.
        """
        if not h5_files or not (
            sys.platform.startswith("linux")
            and "fork" in multiprocessing.get_all_start_methods()
        ):
            return None
        context = multiprocessing.get_context("fork")
        ready = context.Queue()
        child = context.Process(
            target=_prefetch_aux_granules,
            args=(
                list(h5_files),
                str(self.icesat2_download_dir),  # a string, for globato
                _AUX_PREFETCH_THREADS,
                ready,
            ),
            daemon=True,
        )
        child.start()
        return child, ready

    @staticmethod
    def _as_ready(
        h5_files: list,
        prefetch: "tuple[BaseProcess, Queue[str | None]] | None",
    ) -> Iterator[str]:
        """Yield the subsets in the order their aux granules become available.

        With no prefetch, that is the given order. Otherwise each subset is
        yielded when the prefetch child reports it, and whatever it has not
        reported when it finishes (or dies) is yielded in the given order, so a
        prefetch failure costs downloads, not granules.
        """
        if prefetch is None:
            yield from h5_files
            return
        child, ready = prefetch
        pending = list(h5_files)
        while pending:
            try:
                item = ready.get(timeout=_READY_POLL_SECONDS)
            except queue.Empty:
                if child.is_alive():
                    continue
                logger.warning(
                    "The aux prefetch stopped early; the remaining %d granules "
                    "fetch their own ATL08/ATL24.",
                    len(pending),
                )
                break
            if item is None:
                break
            if item in pending:
                pending.remove(item)
                yield item
        yield from pending

    def _classify_files(
        self,
        files_to_process: list,
        query_bbox: tuple,
        *,
        classes_to_keep: Sequence[int] = (1, 2, 3, 6, 7, 40, 41, 42),
        min_confidence_level: int = 1,
        min_bathy_confidence: float = 0.0,
        use_external_masks: bool = True,
    ) -> tuple[list[dict], list[str]]:
        """Classify each downloaded subset and store its tiles, in parallel if possible.

        ``files_to_process`` holds ``(h5_fn, tiles)`` pairs as
        :meth:`_process_h5_to_nc_tiles` takes them. The subsets are taken largest
        first. Their ATL08 and ATL24 granules are fetched ahead by a child process
        (see :meth:`_start_aux_prefetch`), and each subset is classified once its
        files are in: the first in this process, which also leaves globato's mask
        trees built here for the workers to inherit when they fork, and the rest
        by a pool sized by :func:`classify_worker_count`, or here one after
        another when that size is 1. So only the prefetch downloads, and its
        progress bars are the only ones on the screen. Granules that produce no
        photons are logged, as are those whose ATL08 or ATL24 granule globato
        could not fetch or apply; the others are classified all the same.

        Returns (the index records of every tile written, the subsets that could
        not be classified for want of their ATL08 or ATL24).
        """
        total = len(files_to_process)
        ordered = sorted(
            files_to_process,
            key=lambda item: Path(item[0]).stat().st_size,
            reverse=True,
        )
        tiles_of = dict(ordered)
        records: list[dict] = []
        failed: list[str] = []
        if not ordered:
            return records, failed

        def job(index: int, h5_fn: str) -> dict:
            return {
                "h5_fn": h5_fn,
                "query_bbox": query_bbox,
                "tiles": tiles_of[h5_fn],
                "classes_to_keep": classes_to_keep,
                "min_confidence_level": min_confidence_level,
                "min_bathy_confidence": min_bathy_confidence,
                "granule_num": index,
                "total_granules": total,
                "use_external_masks": use_external_masks,
            }

        def take(
            index: int,
            h5_fn: str,
            metas: list | None,
            error: str | None = None,
        ) -> None:
            if error is not None:
                failed.append(h5_fn)
                logger.error(
                    "%d/%d Could not classify %s: %s",
                    index,
                    total,
                    Path(h5_fn).name,
                    error,
                )
            elif metas:
                records.extend(metas)
            else:
                logger.info(
                    "%d/%d No valid classified photons in %s.",
                    index,
                    total,
                    Path(h5_fn).name,
                )

        h5_files = [h5_fn for h5_fn, _ in ordered]
        prefetch = self._start_aux_prefetch(h5_files)
        try:
            ready = self._as_ready(h5_files, prefetch)
            first = next(ready)
            take(1, first, *_classify_granule(self, job(1, first)))
            if total == 1:
                return records, failed

            workers, why = classify_worker_count(
                getattr(self.config, "icesat2_classify_workers", "auto"),
                h5_files[1:],
            )
            workers = min(workers, total - 1)
            numbered = ((index, h5_fn) for index, h5_fn in enumerate(ready, start=2))
            if workers <= 1:
                for index, h5_fn in numbered:
                    take(index, h5_fn, *_classify_granule(self, job(index, h5_fn)))
                return records, failed

            logger.info(
                "Classifying the remaining %d granules with %d worker processes (%s).",
                total - 1,
                workers,
                why,
            )
            jobs = ((index, job(index, h5_fn)) for index, h5_fn in numbered)
            self._classify_in_pool(jobs, workers, take)
            return records, failed
        finally:
            if prefetch is not None:
                prefetch[0].join()

    def _classify_in_pool(
        self,
        jobs: Iterable[tuple[int, dict]],
        workers: int,
        take: Callable[..., None],
    ) -> None:
        """Classify the (index, job) pairs in a pool of forked worker processes.

        Each result is handed to ``take`` as it arrives, in whatever order the
        workers finish. The pool is terminated if anything goes wrong, including
        a KeyboardInterrupt.
        """
        pool = multiprocessing.get_context("fork").Pool(
            workers,
            initializer=_start_classify_worker,
            initargs=(self.config, _CLASSIFY_NICE),
        )
        try:
            for result in pool.imap_unordered(_classify_in_worker, jobs):
                take(*result)
            pool.close()
        except BaseException:
            pool.terminate()
            raise
        finally:
            pool.join()

    def _process_h5_to_nc(
        self,
        h5_fn: str,
        nc_fn: str,
        query_bbox: tuple,
        *,
        classes_to_keep: Sequence[int] = (1, 2, 3, 6, 7, 40, 41, 42),
        overwrite: bool = False,
        min_confidence_level: int = 1,
        min_bathy_confidence: float = 0.0,
        granule_num: int | None = None,
        total_granules: int | None = None,
        use_external_masks: bool = True,
    ) -> dict | None:
        """Classify an ATL03 HDF5 file with globato and save it as one NetCDF file.

        The single-tile form of :meth:`_process_h5_to_nc_tiles`: the whole box goes
        into one file. Returns its index record, or None if no photons survived.
        """
        records = self._process_h5_to_nc_tiles(
            h5_fn,
            query_bbox,
            [(tuple(query_bbox), nc_fn)],
            classes_to_keep=classes_to_keep,
            overwrite=overwrite,
            min_confidence_level=min_confidence_level,
            min_bathy_confidence=min_bathy_confidence,
            granule_num=granule_num,
            total_granules=total_granules,
            use_external_masks=use_external_masks,
        )
        return records[0] if records else None

    def _write_index(self, df: pd.DataFrame) -> None:
        """Serialize the index DataFrame to the single NetCDF index file.

        Every column is written as a plain 1-D variable over the "record"
        dimension (strings as object arrays, everything else as int64/float64),
        and the numeric variables are zlib-compressed. No geometry is stored: the
        footprint is always box(data_bbox) and is rebuilt from the data_bbox_*
        columns if ever needed. This layout lets the index read straight back
        into a DataFrame with no shapely reconstruction.
        """
        n = len(df)
        data_vars = {}

        for col in self._INDEX_STR_COLS:
            values = (
                np.array(
                    ["" if v is None else str(v) for v in df[col]],
                    dtype=object,
                )
                if n
                else np.array([], dtype=object)
            )
            data_vars[col] = ("record", values)

        int_cols = (*self._INDEX_INT_COLS, *self._INDEX_BBOX_INT_COLS)
        for col in int_cols:
            values = (
                np.asarray(df[col].to_list(), dtype="int64")
                if n
                else np.array([], dtype="int64")
            )
            data_vars[col] = ("record", values)

        float_cols = (*self._INDEX_BBOX_FLOAT_COLS, *self._INDEX_ZBOUNDS_COLS)
        for col in float_cols:
            values = (
                np.asarray(df[col].to_list(), dtype="float64")
                if n
                else np.array([], dtype="float64")
            )
            data_vars[col] = ("record", values)

        ds = xarray.Dataset(data_vars)
        ds.attrs["crs"] = self.crs

        # Compress the numeric variables. Variable-length string variables can't
        # take zlib under the netCDF4 engine, and there is nothing to chunk when
        # the index is empty.
        encoding = {}
        if n:
            for col in (*int_cols, *float_cols):
                encoding[col] = {"zlib": True, "complevel": 4}

        self.db_fname.parent.mkdir(parents=True, exist_ok=True)
        ds.to_netcdf(self.db_fname, encoding=encoding)

    @classmethod
    def read_index_file(cls, index_fname: str | Path) -> pd.DataFrame:
        """Read any IVERT NetCDF index file into a plain pandas DataFrame.

        Every column comes back as a numpy array with no per-row Python loops and
        no geometry reconstruction, which is what makes this read fast; spatial
        filtering is done downstream with vectorized bbox comparisons on the
        data_bbox_* / query_bbox_* columns. Columns are in the canonical order
        given by _empty_db_dict().
        """
        with xarray.open_dataset(index_fname) as ds_on_disk:
            ds = ds_on_disk.load()

        data = {}
        for col in cls._INDEX_STR_COLS:
            # Indexes written before atl24_granule was added have no such column.
            data[col] = (
                ds[col].to_numpy().astype(str)
                if col in ds or col != "atl24_granule"
                else np.full(ds.sizes["record"], "")
            )
        for col in (
            *cls._INDEX_INT_COLS,
            *cls._INDEX_BBOX_INT_COLS,
            *cls._INDEX_BBOX_FLOAT_COLS,
            *cls._INDEX_ZBOUNDS_COLS,
        ):
            data[col] = ds[cls._stored_col_name(col, ds)].to_numpy()

        df = pd.DataFrame(data)
        # Restore the canonical column order used elsewhere in the codebase.
        return df[list(cls._empty_db_dict().keys())]

    def _read_index(self) -> pd.DataFrame | None:
        """Read this database's index file back into a plain pandas DataFrame.

        Returns None if the index file does not exist.
        """
        if not self.db_fname.exists():
            return None

        return self.read_index_file(self.db_fname)

    def open_gdf(
        self,
        *,
        force_reread: bool = False,
    ) -> pd.DataFrame | None:
        """Get the index DataFrame from the database.

        Args:
            force_reread: If True, read the file again even if we've already read the
                database into memory.

        Returns:
            pandas.DataFrame of the granule records in the database (bounding boxes
            held as the scalar query_bbox_* / data_bbox_* columns; no geometry).
            None if no current database file exists locally.

        """
        if self.gdf is not None and not force_reread:
            return self.gdf

        gdf = self._read_index()
        if gdf is None:
            return None

        self.gdf = gdf
        logger.info(
            "Loaded %s with %d records.",
            self.db_fname.name,
            len(self.gdf),
        )

        return self.gdf

    def read_database_file(
        self,
        bbox: BBox | None = None,
        date_range: list | tuple | None = None,
    ) -> pd.DataFrame | None:
        """Read the master database into a DataFrame.

        Subset list of granules by bounding box and date range of the data (not the
        query box).

        Return the subset of the database read off of disk.
        """
        gdf_subset = self._read_index()
        if gdf_subset is None:
            return None

        if bbox is not None:
            # bbox is (xmin, ymin, xmax, ymax); keep granules whose data bbox overlaps.
            xmin, ymin, xmax, ymax = bbox
            gdf_subset = gdf_subset[
                (gdf_subset["data_bbox_xmin"] <= xmax)
                & (gdf_subset["data_bbox_xmax"] >= xmin)
                & (gdf_subset["data_bbox_ymin"] <= ymax)
                & (gdf_subset["data_bbox_ymax"] >= ymin)
            ]

        if date_range is not None:
            date_range = self.convert_date_range(date_range)
            gdf_subset = gdf_subset[
                (gdf_subset["data_bbox_tmin"] >= date_range[0])
                & (gdf_subset["data_bbox_tmax"] <= date_range[1])
            ]

        self.last_gdf_date_range = date_range
        self.last_gdf_bbox = tuple(bbox) if bbox is not None else None

        return gdf_subset

    @staticmethod
    def read_granule(
        granule_fn: str | Path,
        subset_bbox: BBoxWithDates | None = None,
        photon_classes: Sequence[int] | None = None,
    ) -> pd.DataFrame:
        """Read classified photons from a NetCDF granule file.

        Args:
            granule_fn: Path to a processed .nc granule file in the granules directory.
            subset_bbox: 6-value bounding box (xmin, xmax, ymin, ymax, tmin, tmax) where
                t is YYYYMMDD.
            photon_classes: Photon class codes to return. Defaults to (1, 40) (ground
                and bathy floor).

        Returns:
            pandas.DataFrame with columns x, y, z, class_code, bathy_confidence,
            delta_time.

        """
        if photon_classes is None:
            photon_classes = (1, 40)

        df, _ = IS2Database._read_granule_nc(granule_fn)

        # Filter by photon class.
        df = df[df["class_code"].isin(photon_classes)]

        if subset_bbox is not None:
            if len(subset_bbox) != BBOX_WITH_DATES_LEN:
                msg = (
                    "subset_bbox must have 6 values (xmin, xmax, ymin, ymax, tmin, "
                    "tmax)."
                )
                raise ValueError(msg)
            x, y = df["x"], df["y"]
            df = df[
                (x >= subset_bbox[0])
                & (x < subset_bbox[1])
                & (y >= subset_bbox[2])
                & (y < subset_bbox[3])
            ]

            if "delta_time" in df.columns:
                dt_min = _yyyymmdd_to_delta_time(subset_bbox[4])
                dt_max = _yyyymmdd_to_delta_time(subset_bbox[5])
                df = df[(df["delta_time"] >= dt_min) & (df["delta_time"] < dt_max)]

        return df

    @staticmethod
    def _mismatched_atl24_rows(gdf: pd.DataFrame) -> pd.Series:
        """Return a boolean Series marking tiles whose ATL24 is of another release.

        A tile is marked if it holds class-40 photons and its ATL24 granule was built
        from a different ATL03 release than the tile's own photons, or was not
        recorded (by an earlier version of IVERT).
        """
        atl03_release = gdf["source_granule"].map(_atl_release_from_filename)
        atl24_release = gdf["atl24_granule"].map(_atl_release_from_filename)
        return (gdf["numphotons_bathy_floor"] > 0) & (atl24_release != atl03_release)

    def _warn_of_mismatched_atl24(self, gdf: pd.DataFrame) -> None:
        """Warn, once per database object, of tiles _mismatched_atl24_rows() marks."""
        n_tiles = int(self._mismatched_atl24_rows(gdf).sum())
        if n_tiles == 0 or self._warned_of_atl24:
            return
        self._warned_of_atl24 = True
        logger.warning(
            "%d of the %d photon tiles here have seafloor (class 40) photons from an "
            "ATL24 release that does not match their ATL03 data, or was not recorded. "
            "Run 'ivert database download --replace' over this area to get seafloor "
            "photons from the matching ATL24 release, where there is one. First "
            "delete any ATL24 files of the older release (such as ATL24_*_006_*.h5) "
            "from %s, or update globato: versions up to 0.6.1 reuse them.",
            n_tiles,
            len(gdf),
            self.icesat2_download_dir / "icesat2",
        )

    def query_photons(
        self,
        bbox: BBoxWithDates,
        photon_classes: Sequence[int] | None = (1, 6, 40),
        min_bathy_confidence: float = 0.75,
        min_confidence_level: int = 1,
    ) -> pd.DataFrame | None:
        """Query the database for photons in a given bounding box and date range.

        Args:
            bbox: Bounding box to limit the data to, in [xmin, xmax, ymin, ymax, tmin,
                tmax]. Must be in WGS84 (EPSG: 4326) coordinates, and yyyymmdd integers
                for the date. Date range is not inclusive of the max date.
            photon_classes: Photon classes to include in the query. See
                'ivert classes' for the full list. Defaults to (1, 6,
                40) (ground, land_ice, and bathy_floor photons).
            min_bathy_confidence: The minimum ATL24 confidence for bathymetric
                (class 40) photons to include (0.0-1.0).
            min_confidence_level: The minimum ATL03 signal confidence level to include
                (1-4). 1 keeps all photons. Not applied to bathy-floor (class 40)
                photons.
            # download_new_data : bool
            #     Whether to download new ICESat-2 data from NASA if the current
            database doesn't contain the entire bounding box.

        Returns:
            pandas.DataFrame containing classified photons that fit in the bounding box
            and date range. If no photons are found, return None.

        """
        if bbox is None or len(bbox) != BBOX_WITH_DATES_LEN:
            msg = (
                "bbox must be a list or tuple of length 6 (xmin, xmax, ymin, ymax, "
                "tmin, tmax)."
            )
            raise ValueError(msg)

        gdf_subset = self.query_granules(bbox)
        if gdf_subset is None or len(gdf_subset) == 0:
            return None

        logger.debug("Reading %d granules overlapping %r.", len(gdf_subset), bbox)

        if photon_classes is None or SEAFLOOR in photon_classes:
            self._warn_of_mismatched_atl24(gdf_subset)

        granules_dir = self.granules_dir
        logger.debug(
            "%d granules exist with %s ground photons and %s bathy_floor photons.",
            sum((granules_dir / fn).exists() for fn in gdf_subset["filename"]),
            f"{gdf_subset['numphotons_ground'].sum():,}",
            f"{gdf_subset['numphotons_bathy_floor'].sum():,}",
        )

        granule_dfs = _read_granules(
            [granules_dir / fn for fn in gdf_subset["filename"]],
            subset_bbox=bbox,
            photon_classes=photon_classes,
        )

        if len(granule_dfs) == 0:
            return None

        photons_df = pd.concat(granule_dfs, ignore_index=True)

        photons_df = _drop_low_confidence_bathy(photons_df, min_bathy_confidence)

        photons_df = _drop_low_signal_confidence(photons_df, min_confidence_level)

        if len(photons_df) > 0:
            logger.debug(
                "Trimmed granules from %s to %s photons (%s ground, %s bathy).",
                f"{gdf_subset['numphotons'].sum():,}",
                f"{len(photons_df):,}",
                f"{np.count_nonzero(photons_df['class_code'] == GROUND):,}",
                f"{np.count_nonzero(photons_df['class_code'] == SEAFLOOR):,}",
            )
        else:
            logger.info("No photons in bbox.")

        # all of this subsetting can create a fractured dataframe that is a
        # subset-of-subset-of... iteration. If we simply copy the dataframe upon
        # returning it will be cleaner, without pointing to larger datasets and masks.
        return photons_df.copy()

    @overload
    def convert_date_range(self, date_range: None) -> None: ...
    @overload
    def convert_date_range(self, date_range: list | tuple) -> tuple[int, int]: ...
    def convert_date_range(
        self,
        date_range: list | tuple | None,
    ) -> tuple[int, int] | None:
        """Convert date range to the format required by the database."""
        if date_range is None:
            return None
        try:
            start, end = date_range
        except ValueError:
            msg = "Date range must be a list or tuple of length 2."
            raise ValueError(msg) from None
        return self.convert_date_to_yyyymmdd(start), self.convert_date_to_yyyymmdd(end)

    def convert_date_to_yyyymmdd(
        self,
        date: int | str | datetime.datetime | datetime.date,
    ) -> int:
        """Convert date to the YYYYMMDD integer format required by the database.

        Raises:
            TypeError: If date is not an int, str, datetime.datetime or datetime.date.
            ValueError: If an int date is not 8 digits, or a string date can't be
                parsed.
        """
        if isinstance(date, int):
            # If it's an integer, make sure it's 8 digits and then return as-is.
            if len(str(date)) != len("YYYYMMDD"):
                msg = "Date must be an 8 digit integer in YYYYMMDD."
                raise ValueError(msg)
            return date
        if isinstance(date, str):
            try:
                # If it's a string in "YYYYMMDD" format, convert it to an int.
                date_int = int(date)
                return self.convert_date_to_yyyymmdd(date_int)
            except ValueError:
                # If it isn't a YYYYMMDD string, parse it with dateparser, imported
                # only here because it is slow to import and rarely needed.
                import dateparser  # noqa: PLC0415 - slow import

                parsed = dateparser.parse(date)
                if parsed is None:
                    msg = f"{date!r} is not a recognizable date."
                    raise ValueError(msg) from None
                return int(parsed.strftime("%Y%m%d"))
        elif isinstance(date, (datetime.datetime, datetime.date)):
            return int(date.strftime("%Y%m%d"))
        else:
            msg = "Date must be an int, str, datetime.datetime, or datetime.date."
            raise TypeError(msg)

    def query_granules(self, bbox: BBoxWithDates) -> pd.DataFrame | None:
        """Return the granules whose data bounding boxes may intersect the bbox."""
        gdf = self.open_gdf()
        if gdf is None or len(gdf) == 0:
            return None

        bbox = (
            float(bbox[0]),
            float(bbox[1]),
            float(bbox[2]),
            float(bbox[3]),
            int(bbox[4]),
            int(bbox[5]),
        )

        # Vectorized bbox-overlap test (x, y, and time) on the scalar data_bbox_*
        # columns. A granule's tmin and tmax are the days of its first and last
        # photons, both included, while the test is strict, so a granule whose last
        # day is the query's first day would be dropped. Comparing against tmax + 1
        # makes that granule count: for whole YYYYMMDD days, tmax + 1 > start is
        # tmax >= start, and the sum needn't be a real date.
        int_mask = ivert.utils.cuboid_funcs.cuboids_intersect_vectorized(
            xmin=gdf["data_bbox_xmin"].to_numpy(),
            xmax=gdf["data_bbox_xmax"].to_numpy(),
            ymin=gdf["data_bbox_ymin"].to_numpy(),
            ymax=gdf["data_bbox_ymax"].to_numpy(),
            zmin=gdf["data_bbox_tmin"].to_numpy(),
            zmax=gdf["data_bbox_tmax"].to_numpy() + 1,
            query=bbox,
            bbox_order="axis",
        )

        # Return the subset of the dataframe of granules whose data bounding-box
        # intersects the query bounding box.
        return gdf[int_mask]

    def get_photon_src_epsg(self) -> str:
        """Return the compound EPSG string for the photon coordinates in this database.

        Reads horizontal_datum and vertical_datum from the first database record and
        builds a compound string (e.g. 'EPSG:4326+3855' or 'EPSG:4326+4979'). Falls back
        to 'EPSG:4326+3855' for databases created before datum fields were added.
        """
        gdf = self.open_gdf()
        if (
            gdf is not None
            and len(gdf) > 0
            and "horizontal_datum" in gdf.columns
            and "vertical_datum" in gdf.columns
        ):
            hd_vals = gdf["horizontal_datum"].dropna()
            hd_vals = hd_vals[hd_vals != ""]
            vd_vals = gdf["vertical_datum"].dropna()
            vd_vals = vd_vals[vd_vals != ""]
            if len(hd_vals) > 0 and len(vd_vals) > 0:
                hd = str(hd_vals.iloc[0])  # e.g. "EPSG:4326"
                vd = str(vd_vals.iloc[0])  # e.g. "EPSG:3855" or "EPSG:4979"
                vd_num = vd.rsplit(":", maxsplit=1)[-1]  # strip "EPSG:" prefix
                return f"{hd}+{vd_num}"  # e.g. "EPSG:4326+3855"
        return "EPSG:4326+4979"

    def download_new_granules(
        self,
        bbox: list | tuple,
        *,
        classes_to_keep: Sequence[int] = (1, 2, 3, 6, 7, 40, 41, 42),
        tile_size_deg: float = 2.0,
        max_tile_scale_factor: float = 1.5,
        min_bathy_confidence: float = 0.01,
        min_confidence_level: int = 1,
        cache_subdir: str | None = None,
        replace: bool = False,
        geometry: BaseGeometry | None = None,
    ) -> DownloadSummary:
        """Download ATL03 granules from NASA with fetchez and add them to the database.

        Downloads raw HDF5 files into granules_dir; classification is deferred to read
        time via globato. Only downloads granules covering bboxes not already in the
        database, unless 'replace' is True, in which case the full requested bbox is
        (re-)downloaded and any existing granules it overlaps are replaced with the
        newly-downloaded data.

        The area is ``geometry`` (a shapely polygon or multipolygon in WGS84) if
        given, else the horizontal part of ``bbox``. Either way it is covered with as
        few rectangles as possible (2-degree squares over its bounding box, minus the
        squares it does not reach, merged; see :func:`tile_geometry_into_bboxes`), and
        each rectangle is one request to fetchez, since one large subset of a granule
        costs Harmony less than several small ones. The time range always comes
        from ``bbox``.

        Storage goes the other way: each downloaded subset is classified once and
        then stored as one .nc file per tile of roughly ``tile_size_deg`` degrees
        (see :func:`split_bbox_into_parts`; ``max_tile_scale_factor`` bounds how far
        an edge tile may stretch rather than leave a sliver), because a query reads
        every file that touches it whole, and small files make small queries cheap.

        Returns a :class:`DownloadSummary` counting how each sub-region of the request
        turned out, so callers can tell a download that failed from one that succeeded
        and found no data. Errors are logged and counted rather than raised: one
        unreachable sub-region does not abandon the rest of the request.
        """
        # Validate the configured water surface and derive the target vertical datum.
        vertical_datum_cfg = self._validate_vertical_datum(
            self.config.icesat2_vertical_datum,
        )
        target_vd = self._vertical_datum_to_vertical_epsg(vertical_datum_cfg)

        # Reject the download if existing records use a different datum.
        if self._datum_mismatch(target_vd, vertical_datum_cfg):
            return DownloadSummary(parts_failed=1)

        bboxes = self._boxes_to_download(bbox, geometry, replace=replace)
        if len(bboxes) == 0:
            return DownloadSummary()

        actual_bbox = (
            min(bb[0] for bb in bboxes),
            max(bb[1] for bb in bboxes),
            min(bb[2] for bb in bboxes),
            max(bb[3] for bb in bboxes),
            int(min(bb[4] for bb in bboxes)),
            int(max(bb[5] for bb in bboxes)),
        )
        logger.info(
            "Downloading granules over %s in %d parts.",
            actual_bbox,
            len(bboxes),
        )

        self.granules_dir.mkdir(parents=True, exist_ok=True)

        atl_version = normalize_atl_version(self.config.nsidc_atl_version)

        summary = DownloadSummary()
        for i, sbbox in enumerate(bboxes):
            logger.info("=" * 85)
            logger.info("Part %d of %d: %s", i + 1, len(bboxes), sbbox)
            logger.info("=" * 85)

            part = self._download_part(
                sbbox,
                atl_version=atl_version,
                target_vd=target_vd,
                cache_subdir=cache_subdir,
                replace=replace,
                classes_to_keep=classes_to_keep,
                tile_size_deg=tile_size_deg,
                max_tile_scale_factor=max_tile_scale_factor,
                min_bathy_confidence=min_bathy_confidence,
                min_confidence_level=min_confidence_level,
            )
            summary = DownloadSummary(
                *(total + n for total, n in zip(summary, part, strict=True)),
            )
        return summary

    def _datum_mismatch(self, target_vd: str, vertical_datum_cfg: str) -> bool:
        """Return whether the database already holds data in another vertical datum.

        All granules in a single database must share one datum. A mismatch is logged
        as an error, naming the configured 'icesat2_vertical_datum'.
        """
        gdf = self.open_gdf()
        if gdf is None or len(gdf) == 0 or "vertical_datum" not in gdf.columns:
            return False
        existing_vd = _first_set_value(gdf["vertical_datum"])
        if existing_vd is None or existing_vd == target_vd:
            return False
        existing_hd = None
        if "horizontal_datum" in gdf.columns:
            existing_hd = _first_set_value(gdf["horizontal_datum"])
        logger.error(
            "Datum mismatch: the existing database stores data in "
            "horizontal datum %s and vertical datum %s, but the current "
            "configuration requests vertical datum %s "
            "(icesat2_vertical_datum=%r). All granules in a single "
            "database must share the same datum. Change "
            "'icesat2_vertical_datum' in your user config to match the "
            "existing database, or create a new database.",
            existing_hd or "EPSG:4326",
            existing_vd,
            target_vd,
            vertical_datum_cfg,
        )
        return True

    def _boxes_to_download(
        self,
        bbox: list | tuple,
        geometry: BaseGeometry | None,
        *,
        replace: bool,
    ) -> list[BBoxWithDates]:
        """Return the query boxes to request: the area asked for, less what is stored.

        The area is the fewest rectangles that cover 'geometry', or else the
        horizontal part of 'bbox', over the dates of 'bbox'. With 'replace', all of
        it is requested again. An empty list means there is nothing to download.
        """
        # The regions actually asked for: the fewest rectangles that cover the
        # area, whether it came in as a geometry or as a plain box.
        tmin, tmax = int(bbox[4]), int(bbox[5])
        if geometry is None:
            geometry = shapely.box(bbox[0], bbox[2], bbox[1], bbox[3])
        requested = [
            (*tile, tmin, tmax) for tile in tile_geometry_into_bboxes(geometry)
        ]
        if len(requested) == 0:
            logger.info(
                "The requested area has no extent. Nothing to download.",
            )
            return []
        logger.info(
            "The requested area is covered by %d rectangular query region(s).",
            len(requested),
        )

        if replace:
            logger.info(
                "--replace enabled: re-downloading the full requested region and "
                "overwriting any overlapping existing granules.",
            )
            return requested

        bboxes = self.filter_query_bboxes(requested)
        if len(bboxes) == 0:
            logger.info(
                "All required granules already exist in the database. Nothing new "
                "to download.",
            )
            return []

        def _as_floats(
            boxes: Iterable[Sequence[float]],
        ) -> list[tuple[float, ...]]:
            return sorted(tuple(float(v) for v in b) for b in boxes)

        if _as_floats(bboxes) != _as_floats(requested):
            logger.info(
                "Existing database coverage partially overlaps the requested "
                "region. Downloading only the missing sub-region(s) (%d area(s) "
                "to fill).",
                len(bboxes),
            )
        return bboxes

    def _download_part(
        self,
        sbbox: BBoxWithDates,
        *,
        atl_version: str,
        target_vd: str,
        cache_subdir: str | None,
        replace: bool,
        classes_to_keep: Sequence[int],
        tile_size_deg: float,
        max_tile_scale_factor: float,
        min_bathy_confidence: float,
        min_confidence_level: int,
    ) -> DownloadSummary:
        """Download, classify and store one query box; return how that part went.

        The returned summary counts this one part as downloaded, empty or failed.

        Raises:
            OSError: if the database index could not be written.

        """
        mod = self._fetchez_module(
            sbbox,
            atl_version=atl_version,
            cache_subdir=cache_subdir,
        )

        requests_csv = ICESat2RequestsCSV(self.config)
        if not self._attach_harmony_job(mod, sbbox, requests_csv, atl_version):
            return _PART_FAILED

        mod.run()

        # Give each subset a name that says which box it was cut to, before
        # anything is fetched; see _subset_cache_filename for why.
        for entry in mod.results:
            dst = entry.get("dst_fn")
            if dst:
                # fetchez's own entry, so it stays a string.
                entry["dst_fn"] = str(
                    Path(dst).with_name(self._subset_cache_filename(dst, sbbox)),
                )

        # Update the CSV with the final status (links, progress=100, etc.)
        if mod.subset_job_id:
            final_status = mod.harmony_ping_for_status(mod.subset_job_id)
            if final_status:
                requests_csv.update_record(
                    "ATL03",
                    sbbox,
                    final_status,
                    fail_quietly=True,
                )

        results = fetchez.core.run_fetchez([mod])
        if not results:
            logger.warning(
                "Harmony request returned no results for bbox %s. Skipping for "
                "now. This may be because zero files were returned or Harmony is "
                "temporarily down. You may re-run the command later if you feel "
                "this was in error.",
                sbbox,
            )
            return _PART_FAILED
        h5_files, n_failed = _downloaded_h5_files(results)

        # One request, many files: the subset is stored per storage tile.
        storage_tiles = split_bbox_into_parts(
            sbbox,
            tile_size_deg=tile_size_deg,
            max_tile_scale_factor=max_tile_scale_factor,
        )

        if not h5_files:
            return self._part_without_files(
                sbbox,
                storage_tiles,
                target_vd,
                n_failed=n_failed,
            )

        h5_files = _of_release(h5_files, atl_version)
        if not h5_files:
            return _PART_FAILED

        logger.info(
            "Downloaded %d ATL03 granule(s). Classifying and saving as NetCDF...",
            len(h5_files),
        )

        new_records, unclassified = self._classify_files(
            self._files_to_process(h5_files, storage_tiles, replace=replace),
            sbbox,
            classes_to_keep=classes_to_keep,
            min_confidence_level=min_confidence_level,
            min_bathy_confidence=min_bathy_confidence,
            use_external_masks=True,
        )

        # Keep the landmask globato just fetched for this part, one file per
        # storage tile, so validations here need not query OSM for it again.
        self._store_landmasks(storage_tiles)

        self._record_part_coverage(
            sbbox,
            storage_tiles,
            new_records,
            target_vd,
            n_failed=n_failed,
            n_unclassified=len(unclassified),
        )

        if not new_records:
            return _PART_FAILED if unclassified else _PART_EMPTY

        self._add_records_to_index(new_records, sbbox, replace=replace)
        return DownloadSummary(parts_downloaded=1, granules_added=len(new_records))

    def _fetchez_module(
        self,
        sbbox: BBoxWithDates,
        *,
        atl_version: str,
        cache_subdir: str | None,
    ) -> _FetchezIceSat2:
        """Return the fetchez ATL03 module for one query box, its cache folder made.

        Its results are not taken from fetchez's own cache.
        """
        # A string: it is handed to fetchez.
        cache_dir = str(
            self.icesat2_download_dir / cache_subdir
            if cache_subdir is not None
            else self.icesat2_download_dir,
        )
        Path(cache_dir).mkdir(parents=True, exist_ok=True)

        # fetchez region is "xmin/xmax/ymin/ymax"
        region_str = f"{sbbox[0]}/{sbbox[1]}/{sbbox[2]}/{sbbox[3]}"
        time_start = (
            datetime.datetime.strptime(str(int(sbbox[4])), "%Y%m%d")
            .replace(tzinfo=datetime.UTC)
            .strftime("%Y-%m-%dT00:00:00")
        )
        time_end = (
            datetime.datetime.strptime(str(int(sbbox[5])), "%Y%m%d")
            .replace(tzinfo=datetime.UTC)
            .strftime("%Y-%m-%dT00:00:00")
        )

        logger.info(
            "Fetching ATL03 v%s granules: region=%s  %s -> %s",
            atl_version,
            region_str,
            time_start,
            time_end,
        )
        src_region = fetchez.spatial.parse_region(region_str)[0]
        # requests.csv decides which Harmony job this part uses. fetchez's own
        # cache of a module's results is keyed without the job ID, so it would
        # hand back the links of whichever job ran first for this box.
        return _FetchezIceSat2(
            src_region=src_region,
            outdir=cache_dir,
            subset=True,
            version=atl_version,
            time_start=time_start,
            time_end=time_end,
            use_cache=False,
        )

    @staticmethod
    def _attach_harmony_job(
        mod: _FetchezIceSat2,
        sbbox: BBoxWithDates,
        requests_csv: ICESat2RequestsCSV,
        atl_version: str,
    ) -> bool:
        """Give the module a Harmony job: a cached one if usable, else a new one.

        A new job is recorded in requests.csv. Returns False if Harmony refused the
        request, leaving the part for a later run.
        """
        # Check for a cached Harmony job for this bbox before submitting.
        cached = requests_csv.find_matching_request(
            "ATL03",
            sbbox,
            only_unexpired=True,
            atl_version=atl_version,
        )
        if cached:
            # Ping Harmony to verify the cached job completed without errors.
            # Jobs with "complete_with_errors", "failed", or "canceled" status
            # cannot be reliably reused, so a new job must be submitted instead.
            cached_job_id = cached["jobID"]
            current_status = mod.harmony_ping_for_status(cached_job_id)
            current_state = current_status.get("status", "") if current_status else ""
            if current_state not in _HARMONY_ERROR_STATES:
                mod.subset_job_id = cached_job_id
                logger.info(
                    "Reusing cached Harmony job (%s ATL03 granules): "
                    "https://harmony.earthdata.nasa.gov/jobs/%s",
                    cached.get("numInputGranules", "?"),
                    mod.subset_job_id,
                )
                return True
            logger.warning(
                "Cached Harmony job %s has status '%s'; submitting a new job.",
                cached_job_id,
                current_state,
            )

        harmony_status = mod.harmony_make_request()
        if not (harmony_status and "jobID" in harmony_status):
            # Without a job ID, mod.run() would submit a job of its own, which
            # requests.csv would never record. Leave this part for a rerun.
            logger.warning(
                "Harmony did not accept the request for bbox %s. Skipping for "
                "now. You may re-run the command later to try again.",
                sbbox,
            )
            return False
        mod.subset_job_id = harmony_status["jobID"]
        logger.info(
            "Harmony job submitted (%s ATL03 granules): "
            "https://harmony.earthdata.nasa.gov/jobs/%s",
            harmony_status.get("numInputGranules", "?"),
            mod.subset_job_id,
        )
        requests_csv.add_record(
            "ATL03",
            sbbox,
            harmony_status,
            atl_version=atl_version,
        )
        return True

    def _part_without_files(
        self,
        sbbox: BBoxWithDates,
        storage_tiles: Sequence[BBoxWithDates],
        target_vd: str,
        *,
        n_failed: int,
    ) -> DownloadSummary:
        """Return how a part that downloaded no file went, marking its tiles if empty.

        It failed if any download failed; else the region has no granules, and each
        of its tiles is recorded as holding no photons.
        """
        if n_failed:
            logger.warning(
                "All %d granule download(s) for bbox %s failed. Skipping for "
                "now; you may re-run the command later to try again.",
                n_failed,
                sbbox,
            )
            return _PART_FAILED
        logger.info("No granules downloaded for this bbox.")
        self._record_empty_tiles(storage_tiles, [], target_vd)
        return _PART_EMPTY

    def _files_to_process(
        self,
        h5_files: list[str],
        storage_tiles: Sequence[BBoxWithDates],
        *,
        replace: bool,
    ) -> list[tuple[str, list[tuple[BBoxWithDates, Path]]]]:
        """Pair each downloaded file with the storage tiles to write it to.

        A tile whose file is already in the database is skipped, unless 'replace'.
        Files with no tile left to write are left out.
        """
        existing_gdf = self.open_gdf()
        existing_filenames = (
            set(existing_gdf["filename"].values) if existing_gdf is not None else set()
        )

        files_to_process = []
        for h5_src in h5_files:
            targets = []
            for tile in storage_tiles:
                nc_basename = self._nc_filename(h5_src, tile)
                if nc_basename in existing_filenames and not replace:
                    logger.info("Skipping %s (already in database).", nc_basename)
                else:
                    targets.append((tile, self.granules_dir / nc_basename))
            if targets:
                files_to_process.append((h5_src, targets))
        return files_to_process

    def _record_part_coverage(
        self,
        sbbox: BBoxWithDates,
        storage_tiles: Sequence[BBoxWithDates],
        new_records: list[dict],
        target_vd: str,
        *,
        n_failed: int,
        n_unclassified: int,
    ) -> None:
        """Mark the part's tiles left without photons, if every granule was read.

        A granule that failed to download or classify might have had photons for
        any tile of the part, so then no tile is marked, and a later run tries the
        part again.
        """
        if n_failed:
            logger.warning(
                "%d granule download(s) for bbox %s failed, so its tiles without "
                "photons are not recorded as downloaded; a later run tries them "
                "again.",
                n_failed,
                sbbox,
            )
        if n_unclassified:
            logger.warning(
                "%d granule(s) for bbox %s could not be classified, so its tiles "
                "without photons are not recorded as downloaded; a later run "
                "tries them again.",
                n_unclassified,
                sbbox,
            )
        if not (n_failed or n_unclassified):
            self._record_empty_tiles(storage_tiles, new_records, target_vd)

    def _add_records_to_index(
        self,
        new_records: list[dict],
        sbbox: BBoxWithDates,
        *,
        replace: bool,
    ) -> None:
        """Add a part's new records to the index and write it out.

        With 'replace', the records they re-download are dropped, files and all.

        Raises:
            OSError: if the index file could not be written.

        """
        existing_gdf = self._drop_empty_tiles_now_filled(new_records)

        new_gdf = pd.DataFrame(new_records)[list(self._empty_db_dict().keys())]
        if existing_gdf is None or len(existing_gdf) == 0:
            self.gdf = new_gdf
        else:
            if replace:
                existing_gdf = self._drop_replaced_records(existing_gdf, new_gdf, sbbox)
            self.gdf = pd.concat(
                [existing_gdf, new_gdf],
                ignore_index=True,
            )

        logger.info("Created %d new record(s).", len(new_records))

        self._write_index(self.gdf)

        if self.db_fname.exists():
            logger.info(
                "Updated %s with %d total records.",
                self.db_fname.name,
                len(self.gdf),
            )
        else:
            msg = f"Failed to write {self.db_fname.name}"
            raise OSError(msg)

    def _drop_replaced_records(
        self,
        existing_gdf: pd.DataFrame,
        new_gdf: pd.DataFrame,
        sbbox: BBoxWithDates,
    ) -> pd.DataFrame:
        """Return the existing records less the ones replaced, whose files are deleted.

        A record is replaced if it is of a source granule just downloaded again, and
        its query box overlaps 'sbbox'.
        """
        # Match on the underlying NASA granule id (source_granule), not the
        # full nc filename: the nc filename embeds the query bbox/dates,
        # which can differ between the original download and this --replace
        # re-download, so a filename-only comparison would fail to find the
        # old record to drop.
        new_source_granules = set(new_gdf["source_granule"].values)
        from_filename = existing_gdf["filename"].apply(
            self._source_granule_from_filename,
        )
        if "source_granule" in existing_gdf.columns:
            existing_source_granules = existing_gdf["source_granule"].fillna(
                from_filename,
            )
        else:
            existing_source_granules = from_filename
        same_granule = existing_source_granules.isin(new_source_granules)
        # Only replace records whose query bbox (lat/lon + time) overlaps
        # the region/dates just (re-)downloaded (sbbox). Records for the
        # same source granule but a non-overlapping query bbox are
        # legitimately distinct data (e.g. a different date range or region)
        # and must not be dropped, since doing so would discard original
        # data rather than de-duplicate it.
        bbox_overlaps = pd.Series(
            ivert.utils.cuboid_funcs.cuboids_intersect_vectorized(
                xmin=existing_gdf["query_bbox_xmin"].to_numpy(),
                xmax=existing_gdf["query_bbox_xmax"].to_numpy(),
                ymin=existing_gdf["query_bbox_ymin"].to_numpy(),
                ymax=existing_gdf["query_bbox_ymax"].to_numpy(),
                zmin=existing_gdf["query_bbox_tmin"].to_numpy(),
                zmax=existing_gdf["query_bbox_tmax"].to_numpy(),
                query=sbbox,
                bbox_order="axis",
            ),
            index=existing_gdf.index,
        )
        is_replaced = same_granule & bbox_overlaps
        n_replaced = int(is_replaced.sum())
        if n_replaced:
            logger.info(
                "Replacing %d existing record(s) with newly-downloaded data.",
                n_replaced,
            )
            for old_fname in existing_gdf.loc[is_replaced, "filename"]:
                (self.granules_dir / old_fname).unlink(missing_ok=True)
            existing_gdf = existing_gdf[~is_replaced]
        return existing_gdf

    @staticmethod
    def _tile_key(bbox: Sequence[float]) -> BBoxWithDates:
        """Return a hashable key for a (xmin, xmax, ymin, ymax, tmin, tmax) query box.

        The dates are part of it: a record for the same tile over other dates does
        not cover these. Coordinates are rounded so float noise can't split a key.
        """
        return (
            round(float(bbox[0]), 9),
            round(float(bbox[1]), 9),
            round(float(bbox[2]), 9),
            round(float(bbox[3]), 9),
            int(bbox[4]),
            int(bbox[5]),
        )

    @classmethod
    def _record_query_bbox(cls, record: Mapping[str, float]) -> tuple:
        """Return an index record's query box as a 6-tuple."""
        return tuple(record[c] for c in cls.bbox_cols("query_bbox"))

    def _record_empty_tiles(
        self,
        storage_tiles: Sequence[BBoxWithDates],
        new_records: list[dict],
        vertical_datum: str,
    ) -> int:
        """Write and index a marker for each storage tile of a part that has no record.

        Called only for a part whose downloads all succeeded. A tile counts as
        covered if any record, new or already in the index, has it as its query box.
        Returns the number of markers written.
        """
        gdf = self.open_gdf()
        covered = {self._tile_key(self._record_query_bbox(r)) for r in new_records}
        if gdf is not None and len(gdf) > 0:
            qcols = list(self.bbox_cols("query_bbox"))
            covered |= {self._tile_key(r) for r in gdf[qcols].itertuples(index=False)}

        markers = [
            self._write_empty_tile(tile, vertical_datum)
            for tile in storage_tiles
            if self._tile_key(tile) not in covered
        ]
        if not markers:
            return 0
        logger.info(
            "Recorded %d storage tile(s) with no photons as downloaded, so later "
            "downloads skip them.",
            len(markers),
        )
        marker_gdf = pd.DataFrame(markers)[list(self._empty_db_dict().keys())]
        self.gdf = (
            marker_gdf
            if gdf is None or len(gdf) == 0
            else pd.concat([gdf, marker_gdf], ignore_index=True)
        )
        self._write_index(self.gdf)
        return len(markers)

    def _drop_empty_tiles_now_filled(
        self,
        new_records: list[dict],
    ) -> pd.DataFrame | None:
        """Remove the markers of tiles that new_records now hold photons for.

        A marker can be left over from a run that found no photons where a later
        one over the same tile and dates (with --replace) did. Returns the index
        without those markers; their files are deleted.
        """
        gdf = self.open_gdf()
        if gdf is None or len(gdf) == 0:
            return gdf
        filled = {self._tile_key(self._record_query_bbox(r)) for r in new_records}
        qcols = list(self.bbox_cols("query_bbox"))
        stale = self.empty_tile_rows(gdf) & pd.Series(
            [self._tile_key(r) in filled for r in gdf[qcols].itertuples(index=False)],
            index=gdf.index,
        )
        for fname in gdf.loc[stale, "filename"]:
            (self.granules_dir / fname).unlink(missing_ok=True)
        return gdf[~stale]

    def bounds(self, axis: str, data_or_query: str = "data") -> tuple | None:
        """Return each database entry's min, max bounds on one axis ('x', 'y' or 't').

        Args:
            axis: The axis to get bounds for. Must be one of 'x', 'y', or 't'.
            data_or_query: Whether to use the data bounds or query-box bounds, by
                default "data". Must be one of "data" or "query".

        Raises:
            ValueError if parameters are invalid.

        Returns:
            list or None
                A 2-tuple containing (min, max) values for the requested axis.
                Returns None if no data is available or if invalid parameters are
                provided.

        """
        gdf = self.open_gdf()
        if gdf is None or len(gdf) == 0:
            return None

        data_or_query = data_or_query.lower().strip()
        if data_or_query == "data":
            base = "data_bbox"
        elif data_or_query == "query":
            base = "query_bbox"
        else:
            msg = "Invalid data_or_query parameter. Must be one of 'data' or 'query'."
            raise ValueError(msg)

        axis = axis.lower().strip()
        if axis == "x":
            mins = gdf[f"{base}_xmin"]
            maxs = gdf[f"{base}_xmax"]
        elif axis == "y":
            mins = gdf[f"{base}_ymin"]
            maxs = gdf[f"{base}_ymax"]
        elif axis == "t":
            mins = gdf[f"{base}_tmin"].astype(int)
            maxs = gdf[f"{base}_tmax"].astype(int)
        else:
            msg = "Invalid axis parameter. Must be one of 'x', 'y', or 't'."
            raise ValueError(msg)

        return mins, maxs

    def unique_bboxes(
        self,
        gdf: pd.DataFrame | None = None,
        data_or_query: str = "query",
    ) -> list | None:
        """Return a numpy array of unique query bounding boxes in the database.

        This is useful to see what query bounding-boxes have already been populated in
        the database.

        Args:
            gdf: An already-loaded granule index to read the boxes from. When None
                (the default), the database index is opened with open_gdf().
            data_or_query: Whether to use the data bounds or query-box bounds, by
                default "query". Must be one of "data" or "query".

        Raises:
            ValueError: If data_or_query parameter is invalid or not one of 'data' or
                'query'.

        Returns:
            list or None
                List of unique bounding boxes from the database, where each box is a
                6-tuple containing (xmin, xmax, ymin, ymax, tmin, tmax). Returns None if
                no data is available in the database.

        """
        if gdf is None:
            gdf = self.open_gdf()
        if gdf is None or len(gdf) == 0:
            return None

        data_or_query = data_or_query.lower().strip()
        if data_or_query == "data":
            base = "data_bbox"
        elif data_or_query == "query":
            base = "query_bbox"
        else:
            msg = "Invalid data_or_query parameter. Must be one of 'data' or 'query'."
            raise ValueError(msg)

        # Build a (xmin, xmax, ymin, ymax, tmin, tmax) tuple per row from the
        # scalar bbox columns, keep the unique ones, and cast the dates to int.
        cols = list(self.bbox_cols(base))
        # Return it as a list of bbox tuples.
        return sorted(
            {
                (
                    float(r[0]),
                    float(r[1]),
                    float(r[2]),
                    float(r[3]),
                    int(r[4]),
                    int(r[5]),
                )
                for r in gdf[cols].itertuples(index=False)
            },
        )

    @staticmethod
    def bbox_valid(bbox: list | tuple) -> bool:
        """Validate a bounding box. Make sure all min-max values are correctly ordered.

        Args:
            bbox: A 6-item bounding box in [xmin, xmax, ymin, ymax, tmin, tmax] format
                where t is YYYYMMDD. In each case, the following cases must be true:
                    xmin < mmax
                    ymin < ymax
                    tmin <= tmax

        Returns:
            Boolean, True if all conditions are met, False if not.

        """
        xmin, xmax, ymin, ymax, tmin, tmax = bbox
        return bool((xmin < xmax) and (ymin < ymax) and (tmin <= tmax))

    def filter_query_bbox(self, query_bbox: BBoxWithDates) -> list[BBoxWithDates]:
        """Return bboxes for the parts of an (x,y,t) box not already in the database.

        Args:
            query_bbox: The input bounding box to filter, in [xmin, xmax, ymin, ymax,
                tmin, tmax] format where t is YYYYMMDD.

        Raises:
            ValueError: If query_bbox is not in the correct format or contains invalid
                values.

        Returns:
            List of bounding boxes that represent areas not already in the database,
                where each box is a 6-tuple containing (xmin, xmax, ymin, ymax, tmin,
                tmax). tmin and tmax are in YYYYMMDD format and are inclusive. Returns
                an empty list if the entire query_bbox is already present in the
                database.

        """
        return self.filter_query_bboxes([query_bbox])

    def filter_query_bboxes(
        self,
        query_bboxes: Sequence[BBoxWithDates],
    ) -> list[BBoxWithDates]:
        """Remove the regions already in the database from several (x,y,t) boxes.

        The same as :meth:`filter_query_bbox`, but the database's existing coverage
        is read once and subtracted from every box, and the remainders of all the
        boxes are merged together before being returned.

        Args:
            query_bboxes: The bounding boxes to filter, each in
                [xmin, xmax, ymin, ymax, tmin, tmax] format where t is YYYYMMDD.

        Raises:
            ValueError: If any box is not in the correct format or contains invalid
                values.

        Returns:
            List of (xmin, xmax, ymin, ymax, tmin, tmax) boxes covering the parts of
                the input boxes not already in the database, or an empty list if all
                of them are.

        """
        for query_bbox in query_bboxes:
            if not self.bbox_valid(query_bbox):
                msg = (
                    "query_bbox must be a non-zero-volume valid 6-tuple or 6-value "
                    "bbox, with values in the correct order."
                )
                raise ValueError(msg)

        # First, get a list of the active unique query cuboids within the current
        # database
        existing_bboxes = self.unique_bboxes(data_or_query="query")
        if existing_bboxes is None or len(existing_bboxes) == 0:
            return list(query_bboxes)

        # Simplify by merging these bboxes together (could have been gathered on a
        # number of queries).
        e_bboxes = ivert.utils.cuboid_funcs.merge_cuboids(
            existing_bboxes,
            bbox_order="axis",
        )

        # Now do a cuboid subtraction of the query bboxes by all the e_bboxes:
        remaining: list[ivert.utils.cuboid_funcs.Cuboid] = list(query_bboxes)
        for e_bbox in e_bboxes:
            new_bboxes = []
            for q_bbox in remaining:
                new_bboxes.extend(
                    ivert.utils.cuboid_funcs.subtract_cuboids(
                        q_bbox,
                        e_bbox,
                        bbox_order="axis",
                    ),
                )

            remaining = new_bboxes

        # Do a quick merger on all the remaining bboxes to make sure they're simplified.
        # merge_cuboids() returns floats throughout, so the dates go back to integers.
        return [
            with_int_dates(b)
            for b in ivert.utils.cuboid_funcs.merge_cuboids(
                remaining,
                bbox_order="axis",
            )
        ]

    @staticmethod
    def increment_yyyymmdd_by_n(yyyymmdd: float | str, days: int) -> int:
        """Increment a YYYYMMDD integer by N calendar days (positive or negative).."""
        ymd = int(yyyymmdd)
        ymd_dt = datetime.datetime.strptime(str(ymd), "%Y%m%d").replace(
            tzinfo=datetime.UTC,
        ) + datetime.timedelta(days=int(days))
        return int(ymd_dt.strftime("%Y%m%d"))


def _tile_edges(
    vmin: float,
    vmax: float,
    tile_size: float,
    sliver_fraction: float,
) -> list[float]:
    """Return the cell edges that split [vmin, vmax] into tiles of ``tile_size``.

    The tiles are anchored at ``vmin`` and the last one is clipped to ``vmax``. If
    that clipped tile is narrower than ``sliver_fraction`` of a full tile, it is
    merged into its neighbour, which then grows to a little over ``tile_size``.
    """
    edges = [float(v) for v in np.arange(vmin, vmax, tile_size)]
    edges.append(float(vmax))
    # Floating-point stepping can land an edge a hair short of vmax; that is
    # also a sliver and is merged away by the same rule.
    # A sliver can only be merged when it has a neighbouring tile to merge into.
    num_tiles = len(edges) - 1
    if num_tiles > 1 and (edges[-1] - edges[-2]) < sliver_fraction * tile_size:
        del edges[-2]
    return edges


def tile_geometry_into_bboxes(
    geometry: BaseGeometry,
    tile_size_deg: float = 2.0,
    sliver_fraction: float = 0.25,
) -> list[tuple[float, float, float, float]]:
    """Cover a WGS84 geometry with as few axis-aligned rectangles as practical.

    The geometry's bounding box is cut into ``tile_size_deg`` squares, anchored at
    its south-west corner and clipped to the box on the north and east. A clipped
    edge row or column narrower than ``sliver_fraction`` of a full tile is merged
    into its neighbour, so no request is a thin sliver. Squares whose interior does
    not overlap the geometry are dropped, and the rest are merged into a minimal
    set of rectangles with :func:`ivert.utils.cuboid_funcs.merge_cuboids`, asking
    it to prefer north-south strips when either orientation would do. ICESat-2
    ground tracks run closer to north-south than east-west, so tall rectangles cut
    across fewer passes, and each pass then needs fewer granule subsets.

    Args:
        geometry: A shapely geometry in WGS84 (EPSG:4326). Reproject first; the
            tiles are cut in degrees.
        tile_size_deg: The side of the squares the bounding box is cut into.
        sliver_fraction: Clipped edge tiles narrower than this fraction of a full
            tile are merged into their neighbour.

    Returns:
        (xmin, xmax, ymin, ymax) rectangles in WGS84, together covering the
        geometry, with no two overlapping. Empty if the geometry is empty.
    """
    if geometry is None or geometry.is_empty:
        return []

    xmin, ymin, xmax, ymax = (float(v) for v in geometry.bounds)
    xedges = _tile_edges(xmin, xmax, tile_size_deg, sliver_fraction)
    yedges = _tile_edges(ymin, ymax, tile_size_deg, sliver_fraction)

    # Squares that share only an edge or a corner with the geometry hold none
    # of it, so they are not kept: "touches" is the interiors-disjoint case.
    prepared = shapely.prepared.prep(geometry)
    squares = []
    for y0, y1 in itertools.pairwise(yedges):
        for x0, x1 in itertools.pairwise(xedges):
            square = shapely.box(x0, y0, x1, y1)
            if prepared.intersects(square) and not prepared.touches(square):
                squares.append((x0, x1, y0, y1))

    if not squares:
        return []

    # merge_cuboids works in three dimensions; give the squares a unit thickness.
    cuboids = [(x0, x1, y0, y1, 0.0, 1.0) for (x0, x1, y0, y1) in squares]
    merged = ivert.utils.cuboid_funcs.merge_cuboids(
        cuboids,
        bbox_order="axis",
        prefer="column",
    )
    return [(x0, x1, y0, y1) for (x0, x1, y0, y1, _z0, _z1) in merged]


def split_bbox_into_parts(
    bbox: list | tuple,
    tile_size_deg: float = 2.0,
    max_tile_scale_factor: float = 1.5,
) -> list[tuple]:
    """Split a bounding box into parts of size approximately deg_size degrees.."""
    # if we included a 6-value bbox, save the last two and append them at the end.
    tmin, tmax = None, None
    if len(bbox) == BBOX_WITH_DATES_LEN:
        tmin, tmax = bbox[4], bbox[5]
        bbox = bbox[:4]
    if len(bbox) != BBOX_LEN:
        msg = "bbox must be a 4-tuple or 6-tuple."
        raise ValueError(msg)

    xmin, xmax, ymin, ymax = bbox
    max_deg_size = tile_size_deg * max_tile_scale_factor

    xbins = np.arange(xmin, xmax, tile_size_deg)
    ybins = np.arange(ymin, ymax, tile_size_deg)

    if xbins[-1] < xmax:
        if len(xbins) == 1 or ((xmax - xbins[-2]) > max_deg_size):
            xbins = np.append(xbins, xmax)
        else:
            xbins[-1] = xmax

    if ybins[-1] < ymax:
        if len(ybins) == 1 or ((ymax - ybins[-2]) > max_deg_size):
            ybins = np.append(ybins, ymax)
        else:
            ybins[-1] = ymax

    binxs, binys = np.meshgrid(xbins, ybins)
    bin_xmins = binxs[:-1, :-1].flatten()
    bin_xmaxs = binxs[1:, 1:].flatten()
    bin_ymins = binys[:-1, :-1].flatten()
    bin_ymaxs = binys[1:, 1:].flatten()

    bboxes: list[tuple]
    if tmin is not None and tmax is not None:
        bboxes = [
            (
                float(xbmin),
                float(xbmax),
                float(ybmin),
                float(ybmax),
                int(tmin),
                int(tmax),
            )
            for (xbmin, xbmax, ybmin, ybmax) in zip(
                bin_xmins,
                bin_xmaxs,
                bin_ymins,
                bin_ymaxs,
                strict=True,
            )
        ]
    else:
        bboxes = [
            (float(xbmin), float(xbmax), float(ybmin), float(ybmax))
            for (xbmin, xbmax, ybmin, ybmax) in zip(
                bin_xmins,
                bin_xmaxs,
                bin_ymins,
                bin_ymaxs,
                strict=True,
            )
        ]

    return bboxes
