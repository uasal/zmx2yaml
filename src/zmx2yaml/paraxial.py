"""
Paraxial (first-order) helpers for a parsed ZMX OpticalSystem.

Rays are described by their height ``y`` and reduced angle ``n*u`` and are
propagated with 2x2 ray-transfer (ABCD) matrices:

    refraction at a surface:   [[1, 0], [-phi, 1]],  phi = (n' - n) * c
    transfer over a thickness: [[1, t / n'], [0, 1]]

Mirrors follow the Zemax sign convention: the index changes sign after a
reflection (n' = -n), so that the negative thickness that follows a mirror
still gives a positive reduced distance t / n'.

Coordinate breaks only contribute their thickness: tilts and decenters are
ignored, as in any paraxial (on-axis) calculation.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass

import numpy as np

from .zmx_parser import OpticalSystem, Surface

logger = logging.getLogger(__name__)

# Callable returning the refractive index *after* a surface, given that surface
# and the index before it (the sign of the index flips at mirrors).
IndexFunc = Callable[[Surface, float], float]


@dataclass
class EntrancePupil:
    """Paraxial entrance pupil, in lens units.

    Attributes
    ----------
    position : float
        Distance from the vertex of surface 1 to the entrance pupil, along the
        optical axis (positive to the right), as Zemax reports it.
    diameter : float or None
        Entrance pupil diameter, or None when the aperture type is not supported.
    aperture_type : str
        Aperture type found in the file (``EPD``, ``FLOAT_BY_STOP``, ``IMAGE_FNUM``...).
    """

    position: float
    diameter: float | None
    aperture_type: str


def _float(v, default: float = 0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _parm(surface: Surface, n: int, default: float = 0.0) -> float:
    rows = getattr(surface, "PARM", None)
    if rows is None:
        return default
    if isinstance(rows, list) and rows and not isinstance(rows[0], list):
        rows = [rows]
    for row in rows:
        if isinstance(row, list) and len(row) > 1 and _float(row[0], -1) == n:
            return _float(row[1], default)
    return default


def paraxial_curvature(surface: Surface) -> float:
    """Vertex curvature seen by paraxial rays (lens units^-1).

    For an even asphere, the r^2 coefficient (PARM 1) adds 2 * a1 to the curvature.
    """
    curv = getattr(surface, "CURV", 0.0)
    c = _float(curv[0] if isinstance(curv, list) else curv)
    if str(getattr(surface, "TYPE", "")).upper() == "EVENASPH":
        c += 2.0 * _parm(surface, 1)
    return c


def surface_power(surface: Surface, n_before: float, n_after: float) -> float:
    """Paraxial power phi of a surface (lens units^-1)."""
    typ = str(getattr(surface, "TYPE", "")).upper()
    if typ == "COORDBRK":
        return 0.0
    if typ == "PARAXIAL":
        f = _parm(surface, 1)
        return 0.0 if f == 0 else 1.0 / f
    return (n_after - n_before) * paraxial_curvature(surface)


def _thickness(surface: Surface) -> float:
    disz = getattr(surface, "DISZ", 0.0)
    if isinstance(disz, str):  # "INFINITY"
        return np.inf
    return _float(disz)


def _warn_tilts(surface: Surface) -> None:
    if str(getattr(surface, "TYPE", "")).upper() == "COORDBRK" and any(
        _parm(surface, k) != 0 for k in (1, 2, 3, 4)
    ):
        logger.warning(
            f"Surface {surface.index} is a tilted/decentered coordinate break: "
            "it is ignored by the paraxial entrance pupil calculation."
        )


def system_matrix(
    osys: OpticalSystem, first: int, last: int, index: IndexFunc, n_start: float = 1.0
) -> tuple[np.ndarray, float]:
    """ABCD matrix from just before surface ``first`` to just before surface ``last``.

    Includes the refraction at every surface from ``first`` to ``last - 1`` and the
    thickness that follows each of them; the refraction at ``last`` is not included.

    Returns
    -------
    (M, n) : the 2x2 matrix acting on (y, n*u), and the index just before ``last``.
    """
    M = np.eye(2)
    n = n_start
    for i in range(first, last):
        surf = osys.get_surface(i)
        _warn_tilts(surf)
        n_after = index(surf, n)
        phi = surface_power(surf, n, n_after)
        t = _thickness(surf)
        refraction = np.array([[1.0, 0.0], [-phi, 1.0]])
        transfer = np.array([[1.0, t / n_after], [0.0, 1.0]])
        M = transfer @ refraction @ M
        n = n_after
    return M, n


def aperture_type(osys: OpticalSystem) -> tuple[str, float | None]:
    """Aperture type and value, from the ENPD / FLOA / FNUM / OBNA keywords."""
    if getattr(osys, "FLOA", False):
        return "FLOAT_BY_STOP", None
    fnum = getattr(osys, "FNUM", None)
    if fnum is not None:
        vals = fnum if isinstance(fnum, list) else [fnum]
        kind = int(_float(vals[1])) if len(vals) > 1 else 0
        return ("IMAGE_FNUM" if kind == 0 else "PARAXIAL_WORKING_FNUM"), _float(vals[0])
    obna = getattr(osys, "OBNA", None)
    if obna is not None:
        vals = obna if isinstance(obna, list) else [obna]
        kind = int(_float(vals[1])) if len(vals) > 1 else 0
        return ("OBJECT_NA" if kind == 0 else "OBJECT_CONE_ANGLE"), _float(vals[0])
    return "EPD", _float(getattr(osys, "ENPD", None), None)  # type: ignore[arg-type]


def stop_semi_diameter(stop: Surface) -> float:
    """Semi-diameter of the stop surface (first value of DIAM)."""
    diam = getattr(stop, "DIAM", 0.0)
    return _float(diam[0] if isinstance(diam, list) else diam)


def entrance_pupil(osys: OpticalSystem, index: IndexFunc) -> EntrancePupil:
    """Paraxial entrance pupil position and diameter, in lens units.

    The entrance pupil is the image of the stop through the surfaces in front of it.
    With ``[[A, B], [C, D]]`` the matrix from surface 1 to the stop, and ``n0`` the
    object-space index:

    * a ray crossing the axis at the pupil, ``z_ep`` after surface 1, reaches the stop
      center when ``A*(-u*z_ep) + B*n0*u = 0``, so ``z_ep = n0 * B / A``;
    * a ray parallel to the axis at height ``h`` reaches the stop at ``A*h``, so the
      pupil magnification is ``1/A`` and, with a floating stop, ``EPD = 2 * r_stop / |A|``.

    For an image-space F/# (infinite conjugates), ``EPD = EFL / F#`` with the paraxial
    EFL of the whole system. Other aperture types give ``diameter=None``.
    """
    stop = osys.stop_surface
    if stop is None:
        raise ValueError("No STOP surface in the system.")
    surfaces = [s.index for s in osys.surfaces]
    first = min(i for i in surfaces if i > 0)
    n0 = index(osys.get_surface(0), 1.0) if 0 in surfaces else 1.0

    M, _ = system_matrix(osys, first, stop.index, index, n_start=n0)
    A, B = M[0]
    if A == 0:
        raise ValueError("Entrance pupil is at infinity (object-space telecentric system).")
    position = n0 * B / A

    ap_type, value = aperture_type(osys)
    diameter: float | None
    if ap_type == "EPD":
        diameter = value
    elif ap_type == "FLOAT_BY_STOP":
        diameter = 2.0 * stop_semi_diameter(stop) / abs(A)
    elif ap_type == "IMAGE_FNUM" and value:
        image = max(surfaces)
        M_sys, n_img = system_matrix(osys, first, image, index, n_start=n0)
        power = -M_sys[1, 0]
        diameter = None if power == 0 else abs(n_img / power) / value
    else:
        logger.warning(f"Aperture type {ap_type} is not supported: entrance pupil diameter left empty.")
        diameter = None

    return EntrancePupil(position=float(position), diameter=diameter, aperture_type=ap_type)
