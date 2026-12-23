"""globato's ICESat-2 reader module, from wherever the installed globato keeps it.

globato #363 moves the module from ``globato.streams.readers.icesat2`` to
``globato.elevation.streams.readers.icesat2``. Import it from here, as ``icesat2``,
to work with releases from before and after the move. Once IVERT requires a globato
that has the new path, this module can go.

Importing globato takes over a second, so modules that must load quickly should
import this one only where they need it.
"""

try:
    from globato.elevation.streams.readers import icesat2
except ImportError as e:
    # Only a missing path means an older globato. A package that the reader itself
    # needs must not be hidden by the fallback. (This is not ModuleNotFoundError
    # because a leftover, empty "readers" folder raises a plain ImportError.)
    if not (e.name or "").startswith("globato"):
        raise
    from globato.streams.readers import icesat2

__all__ = ["icesat2"]
