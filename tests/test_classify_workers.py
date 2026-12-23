# tests/test_classify_workers.py
"""How many processes classify a request's granules, and that the pool works."""

import logging
import math
import multiprocessing
import os
import queue
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import pytest

from ivert import icesat2_database_v2 as is2db
from ivert.utils.globato_reader import icesat2 as g

GiB = 1 << 30


def _files(tmp_path, *sizes: int):
    """Sparse files of the given sizes, standing in for ATL03 subsets."""
    paths = []
    for i, size in enumerate(sizes):
        path = tmp_path / f"ATL03_{i}_subsetted.h5"
        with path.open("wb") as f:
            f.truncate(size)
        paths.append(str(path))
    return paths


def _auto(tmp_path, sizes=(100 << 20, 448 << 20), **machine: object):
    machine = {
        "cpu_count": 40,
        "available_bytes": 200 * GiB,
        "fork_available": True,
        **machine,
    }
    return is2db.classify_worker_count("auto", _files(tmp_path, *sizes), **machine)


def test_an_integer_setting_is_taken_as_given():
    """A number overrides auto, as an int or as the string a config file gives.

    0 still means one.
    """
    assert is2db.classify_worker_count(3, [], cpu_count=1)[0] == 3
    assert is2db.classify_worker_count("3", [], cpu_count=1)[0] == 3
    assert is2db.classify_worker_count(0, [], cpu_count=1)[0] == 1


def test_a_setting_that_is_not_a_number_falls_back_to_auto(tmp_path, caplog):
    """A typo in the setting warns, naming it, rather than stopping a long download."""
    with caplog.at_level(logging.WARNING):
        count, _ = is2db.classify_worker_count(
            "lots",
            _files(tmp_path, 1 << 20),
            cpu_count=4,
            available_bytes=64 * GiB,
            fork_available=True,
        )
    assert count == 3
    assert "icesat2_classify_workers" in caplog.text


def test_auto_leaves_one_core_free(tmp_path):
    """The machine stays usable during a download; one core still gets one worker."""
    assert _auto(tmp_path, cpu_count=4)[0] == 3
    assert _auto(tmp_path, cpu_count=1)[0] == 1


def test_auto_is_capped_on_a_big_machine(tmp_path):
    """A 40-core server with memory to spare still stops at _CLASSIFY_MAX_WORKERS."""
    assert _auto(tmp_path)[0] == is2db._CLASSIFY_MAX_WORKERS


def test_auto_fits_the_pool_to_the_memory_available(tmp_path):
    """A laptop with a few GB free runs one or two workers, not out of memory."""
    # A subset as large as the per-worker minimum, so its own budget, a multiple
    # of its size, sets what each worker needs.
    largest = is2db._CLASSIFY_MIN_WORKER_BYTES
    per_worker = is2db._CLASSIFY_BYTES_PER_H5_BYTE * largest

    def memory_for(workers):
        """Return just enough available memory for this many workers."""
        return math.ceil(workers * per_worker / is2db._CLASSIFY_MEMORY_SHARE) + 1

    count, reason = _auto(tmp_path, sizes=(largest,), available_bytes=memory_for(1))
    assert count == 1
    assert "GB per worker" in reason
    assert _auto(tmp_path, sizes=(largest,), available_bytes=memory_for(4))[0] == 4


def test_small_files_still_budget_the_minimum_each(tmp_path):
    """A tiny or missing subset still budgets _CLASSIFY_MIN_WORKER_BYTES per worker.

    Not almost nothing.
    """
    # Just enough memory for three workers at the minimum each.
    room_for_three = 3 * is2db._CLASSIFY_MIN_WORKER_BYTES
    available = math.ceil(room_for_three / is2db._CLASSIFY_MEMORY_SHARE) + 1

    assert _auto(tmp_path, sizes=(1 << 20,), available_bytes=available)[0] == 3
    assert _auto(tmp_path, sizes=(), available_bytes=available)[0] == 3


def test_auto_is_serial_where_fork_is_unavailable(tmp_path):
    """Workers are forked to share the trees globato builds in the parent.

    Without fork, there is one process.
    """
    count, reason = _auto(tmp_path, fork_available=False)
    assert count == 1
    assert "fork" in reason


# ---------------------------------------------------------------------------
# The pipeline: prefetch, then the pool
# ---------------------------------------------------------------------------
class _RecordingReader:
    """Stands in for globato's ATL03Reader: records what was asked for."""

    asked: ClassVar[list] = []
    delay: ClassVar[dict] = {}

    def __init__(self, _h5_fn, cache_dir=None, **_kwargs: object) -> None:
        self.cache_dir = cache_dir

    def fetch_atlxx(self, h5_fn, short_name):
        time.sleep(self.delay.get(Path(h5_fn).name, 0.0))
        type(self).asked.append((Path(h5_fn).name, short_name, self.cache_dir))
        return None if short_name == "ATL24" else f"{short_name}_for_{h5_fn}"


@pytest.fixture
def fake_globato(monkeypatch):
    """Replace globato's ATL03Reader with _RecordingReader, cleared for each test."""
    monkeypatch.setattr(g, "ATL03Reader", _RecordingReader)
    _RecordingReader.asked = []
    _RecordingReader.delay = {}
    return _RecordingReader


def _fake_classify(_self, h5_fn, **kwargs: object):
    """Stands in for _process_h5_to_nc_tiles: says which process did the work."""
    if "empty" in h5_fn:
        return []
    if "no_aux" in h5_fn:
        msg = "ATL24 granule could not be fetched"
        raise is2db.AuxiliaryDataError(msg)
    return [
        {
            "filename": Path(h5_fn).name,
            "pid": os.getpid(),
            "granule_num": kwargs["granule_num"],
            "total_granules": kwargs["total_granules"],
        },
    ]


def _db(tmp_path):
    config = SimpleNamespace(
        ivert_database_directory=str(tmp_path / "db"),
        ivert_landmask_directory=str(tmp_path / "landmasks"),
        icesat2_download_directory=str(tmp_path / "cache"),
        icesat2_vertical_datum="ellipsoid",
        icesat2_classify_workers="auto",
    )
    return is2db.IS2Database(ivert_config=config)


BBOX = (0, 1, 0, 1, 20200101, 20210101)
forks = pytest.mark.skipif(
    not sys.platform.startswith("linux")
    or "fork" not in multiprocessing.get_all_start_methods(),
    reason="the pipeline forks its processes",
)


def _work(files):
    return [(f, [((0, 1, 0, 1), f + ".nc")]) for f in files]


@forks
def test_granules_are_classified_by_forked_workers(
    tmp_path,
    monkeypatch,
    caplog,
    fake_globato,
):
    """The pool runs in other processes, numbers granules once and logs an empty one."""
    monkeypatch.setattr(is2db.IS2Database, "_process_h5_to_nc_tiles", _fake_classify)
    monkeypatch.setattr(is2db, "classify_worker_count", lambda *_a, **_k: (3, "test"))
    files = _files(tmp_path, 5 << 20, 9 << 20, 1 << 20, 3 << 20, 7 << 20)
    files.append(str(tmp_path / "ATL03_empty_subsetted.h5"))
    Path(files[-1]).touch()

    with caplog.at_level(logging.INFO):
        records, failed = _db(tmp_path)._classify_files(_work(files), BBOX)
        assert failed == []

    # Every file with photons gave one record, each with its own number out of 6.
    by_name = {r["filename"]: r for r in records}
    assert sorted(by_name) == sorted(Path(f).name for f in files[:-1])
    numbers = sorted(r["granule_num"] for r in records)
    assert len(set(numbers)) == 5
    assert set(numbers) <= set(range(1, 7))
    assert {r["total_granules"] for r in records} == {6}
    # Whichever subset the prefetch reported first was done here (granule 1), the
    # rest by other processes. The order of readiness is the fetches', so which
    # file that is varies.
    here = [r["granule_num"] for r in records if r["pid"] == os.getpid()]
    assert here in ([], [1])
    elsewhere = {r["pid"] for r in records if r["granule_num"] != 1}
    assert elsewhere
    assert os.getpid() not in elsewhere
    assert "No valid classified photons in ATL03_empty_subsetted.h5" in caplog.text
    assert "3 worker processes" in caplog.text
    # The prefetch child logs through its own handlers, not this process's caplog.
    assert sorted(a[0] for a in fake_globato.asked) == []  # nothing fetched here


@forks
def test_granules_are_classified_as_their_aux_files_arrive(
    tmp_path,
    monkeypatch,
    fake_globato,
):
    """Work follows the prefetch: a granule with slow aux files doesn't block others."""
    monkeypatch.setattr(is2db.IS2Database, "_process_h5_to_nc_tiles", _fake_classify)
    monkeypatch.setattr(is2db, "classify_worker_count", lambda *_a, **_k: (2, "test"))
    files = _files(tmp_path, 5 << 20, 9 << 20, 1 << 20)
    # The largest file's aux granules take longest to fetch, so it is ready last.
    fake_globato.delay = {"ATL03_1_subsetted.h5": 1.5}

    records, failed = _db(tmp_path)._classify_files(_work(files), BBOX)

    assert failed == []

    by_name = {r["filename"]: r for r in records}
    assert by_name["ATL03_1_subsetted.h5"]["granule_num"] == 3
    assert by_name["ATL03_1_subsetted.h5"]["pid"] != os.getpid()
    first = next(r for r in records if r["granule_num"] == 1)
    assert first["pid"] == os.getpid()


@pytest.mark.usefixtures("fake_globato")
@forks
def test_one_worker_means_everything_runs_here(tmp_path, monkeypatch):
    """Setting 1 is the old one-granule-at-a-time path, with no worker processes."""
    monkeypatch.setattr(is2db.IS2Database, "_process_h5_to_nc_tiles", _fake_classify)
    monkeypatch.setattr(is2db, "classify_worker_count", lambda *_a, **_k: (1, "test"))
    files = _files(tmp_path, 5 << 20, 9 << 20, 1 << 20)

    records, failed = _db(tmp_path)._classify_files(_work(files), BBOX)

    assert failed == []

    assert len(records) == 3
    assert {r["pid"] for r in records} == {os.getpid()}
    assert sorted(r["granule_num"] for r in records) == [1, 2, 3]


@pytest.mark.usefixtures("fake_globato")
@forks
@pytest.mark.parametrize("workers", [1, 3])
def test_a_granule_without_its_aux_data_is_reported_and_the_rest_go_on(
    tmp_path,
    monkeypatch,
    caplog,
    workers,
):
    """Here or in a worker, the failure is that granule's, not the request's end."""
    monkeypatch.setattr(is2db.IS2Database, "_process_h5_to_nc_tiles", _fake_classify)
    monkeypatch.setattr(
        is2db,
        "classify_worker_count",
        lambda *_a, **_k: (workers, "test"),
    )
    files = _files(tmp_path, 5 << 20, 9 << 20, 1 << 20, 3 << 20)
    no_aux = str(tmp_path / "ATL03_no_aux_subsetted.h5")
    Path(no_aux).touch()

    with caplog.at_level(logging.ERROR):
        records, failed = _db(tmp_path)._classify_files(_work([*files, no_aux]), BBOX)

    assert failed == [no_aux]
    assert sorted(r["filename"] for r in records) == sorted(Path(f).name for f in files)
    assert "Could not classify ATL03_no_aux_subsetted.h5: ATL24 granule" in caplog.text


def test_no_files_means_no_records(tmp_path):
    """An empty list must return at once; unguarded, next() raises StopIteration."""
    assert _db(tmp_path)._classify_files([], BBOX) == ([], [])


def test_prefetch_asks_globato_for_both_aux_products(tmp_path, caplog, fake_globato):
    """The prefetch gets ATL08 and ATL24 via globato, landing where its reader looks.

    The queue ends with None, which tells the classifiers the prefetch is done.
    """
    files = _files(tmp_path, 1 << 20, 2 << 20)
    ready = queue.Queue()

    with caplog.at_level(logging.INFO):
        is2db._prefetch_aux_granules(files, str(tmp_path / "cache"), 2, ready)

    assert sorted(fake_globato.asked) == sorted(
        (Path(f).name, name, str(tmp_path / "cache"))
        for f in files
        for name in ("ATL08", "ATL24")
    )
    reported = [ready.get_nowait() for _ in range(3)]
    assert sorted(reported[:2]) == sorted(files)
    assert reported[2] is None
    assert "Aux granules ready for 2 subsets: 2 ATL08, 0 ATL24." in caplog.text


@pytest.mark.usefixtures("fake_globato")
@forks
def test_prefetch_runs_in_a_child_that_reports_each_subset(tmp_path):
    """The forked child reports each subset on the queue and exits cleanly when done."""
    files = _files(tmp_path, 1 << 20, 3 << 20, 2 << 20)

    child, ready = _db(tmp_path)._start_aux_prefetch(files)
    reported = [ready.get(timeout=30) for _ in range(4)]
    child.join(timeout=30)

    assert child.exitcode == 0
    assert sorted(reported[:3]) == sorted(files)
    assert reported[3] is None


def test_prefetch_has_nothing_to_do_without_files(tmp_path):
    """No child process is forked when there is nothing to fetch."""
    assert _db(tmp_path)._start_aux_prefetch([]) is None


def test_subsets_the_prefetch_never_reported_are_still_classified(
    monkeypatch,
    caplog,
):
    """If the prefetch dies, the subsets it never reported are classified anyway.

    A warning is logged.
    """
    monkeypatch.setattr(is2db, "_READY_POLL_SECONDS", 0.05)
    files = ["a.h5", "b.h5", "c.h5"]
    ready = queue.Queue()
    ready.put("b.h5")
    dead_child = SimpleNamespace(is_alive=lambda: False)

    with caplog.at_level(logging.WARNING):
        order = list(is2db.IS2Database._as_ready(files, (dead_child, ready)))

    assert order == ["b.h5", "a.h5", "c.h5"]
    assert "prefetch stopped early" in caplog.text


def test_without_a_prefetch_the_given_order_is_kept():
    """Without fork there is no prefetch, and subsets go in the order given."""
    assert list(is2db.IS2Database._as_ready(["a", "b"], None)) == ["a", "b"]


# ---------------------------------------------------------------------------
# The worker pool on its own
# ---------------------------------------------------------------------------
def _fake_worker(job):
    """Stands in for _classify_in_worker: one record naming the worker's process."""
    index, kwargs = job
    if kwargs["h5_fn"] == "fails":
        msg = "classification blew up"
        raise RuntimeError(msg)
    return index, kwargs["h5_fn"], [{"pid": os.getpid()}], None


@forks
def test_the_pool_hands_every_result_to_take(tmp_path, monkeypatch):
    """Each job's result reaches the callback, from a process other than this one."""
    monkeypatch.setattr(is2db, "_start_classify_worker", lambda *_args: None)
    monkeypatch.setattr(is2db, "_classify_in_worker", _fake_worker)
    taken = []

    _db(tmp_path)._classify_in_pool(
        ((i, {"h5_fn": f"granule_{i}"}) for i in range(2, 6)),
        2,
        lambda *result: taken.append(result),
    )

    assert sorted((index, h5_fn) for index, h5_fn, _, _ in taken) == [
        (i, f"granule_{i}") for i in range(2, 6)
    ]
    pids = {metas[0]["pid"] for _, _, metas, _ in taken}
    assert os.getpid() not in pids


@forks
def test_a_worker_error_is_raised_here(tmp_path, monkeypatch):
    """An unexpected error in a worker stops the pool and reaches the caller."""
    monkeypatch.setattr(is2db, "_start_classify_worker", lambda *_args: None)
    monkeypatch.setattr(is2db, "_classify_in_worker", _fake_worker)

    with pytest.raises(RuntimeError, match="classification blew up"):
        _db(tmp_path)._classify_in_pool(
            iter([(2, {"h5_fn": "granule_2"}), (3, {"h5_fn": "fails"})]),
            2,
            lambda *_result: None,
        )
