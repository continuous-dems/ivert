"""Tests that globato's ICESat-2 reader is found wherever globato keeps it.

Each test writes a tiny stand-in globato package and imports it for real, in a
Python process of its own that can see no other globato.
"""

import subprocess
import sys

import pytest

from ivert.utils import globato_reader

NEW = "globato.elevation.streams.readers.icesat2"
OLD = "globato.streams.readers.icesat2"


def _import_reader(root, modules: dict[str, str]):
    """Run globato_reader.py against a globato made of these {module name: source}."""
    for name, source in modules.items():
        path = root.joinpath(*name.split(".")).with_suffix(".py")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source)
        for folder in path.relative_to(root).parents[:-1]:
            (root / folder / "__init__.py").touch()
    code = (
        "import runpy, sys; sys.path.insert(0, sys.argv[1]); "
        "print(runpy.run_path(sys.argv[2])['icesat2'].__name__)"
    )
    # -S leaves out site-packages, and with it the installed globato.
    return subprocess.run(  # noqa: S603 - runs this file's own fixed code
        [sys.executable, "-S", "-c", code, str(root), globato_reader.__file__],
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(
    ("paths", "used"),
    [((NEW,), NEW), ((OLD,), OLD), ((NEW, OLD), NEW)],
    ids=["after the move", "before the move", "both, so the new one"],
)
def test_the_reader_is_found_at_either_path(tmp_path, paths, used):
    """Globato #363 moves the module; IVERT works with releases from either side."""
    result = _import_reader(tmp_path, dict.fromkeys(paths, ""))

    assert result.stdout.strip() == used, result.stderr


def test_elevation_without_a_reader_falls_back(tmp_path):
    """Releases before the move already have a globato.elevation, without readers."""
    result = _import_reader(tmp_path, {"globato.elevation.fusion": "", OLD: ""})

    assert result.stdout.strip() == OLD, result.stderr


def test_an_empty_folder_at_the_new_path_falls_back(tmp_path):
    """Switching branches in a git checkout leaves __pycache__ folders behind."""
    leftover = "globato/elevation/streams/readers/__pycache__"
    (tmp_path / leftover).mkdir(parents=True)

    result = _import_reader(tmp_path, {OLD: ""})

    assert result.stdout.strip() == OLD, result.stderr


def test_a_dependency_the_new_reader_lacks_is_reported(tmp_path):
    """Falling back would blame the path, not the package that is missing."""
    result = _import_reader(tmp_path, {NEW: "import not_installed", OLD: ""})

    assert result.returncode != 0
    assert "No module named 'not_installed'" in result.stderr
