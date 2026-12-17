"""Convert Zemax OpticStudio (.zmx) lens files into Batoid-compatible YAML descriptions."""

from .zmx2yaml import ZMX2YAML
from .zmx_parser import GlobalCoord, OpticalSystem, Surface, parse_zmx

try:
    from ._version import __version__
except ImportError:  # pragma: no cover - only when running from a source tree without a build
    __version__ = "0.0.0"

__all__ = ["ZMX2YAML", "GlobalCoord", "OpticalSystem", "Surface", "parse_zmx", "__version__"]
