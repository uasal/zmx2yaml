"""
ZMX to YAML Conversion Module

This module converts Zemax prescription files to YAML format
suitable for use with Batoid optics simulations.

Author: Pierre Raphaël Nicolas
Date: 05/30/2025
"""

from __future__ import annotations

import logging
import os
import sys
from typing import TextIO, Generator

logger = logging.getLogger(__name__)
formatter = logging.Formatter("%(asctime)s - %(name)s - L%(lineno)s - %(levelname)s - %(message)s")
console_handler = logging.StreamHandler(sys.stdout)
console_handler.setFormatter(formatter)
logger.addHandler(console_handler)
logger.setLevel("INFO")

import numpy as np
import yaml

from .paraxial import EntrancePupil, entrance_pupil
from .zmx_parser import parse_zmx, Surface

from .anchored_yaml import _ID_AND_NODE, _MEDIA, _NAME_AND_NODE, AnchorDumper, AnchoredValue
from .glass_database import *
from .local_types import _BATOID_AVAILABLE, ConstMedium, SellmeierMedium

# Global medium for air
if _BATOID_AVAILABLE:
    import batoid

    # AIR = AnchoredValue(batoid.Air(pressure=101.325, temperature=293.15, h2o_pressure=2.33), "AIR")
    AIR = AnchoredValue(batoid.vacuum, "AIR")  # Use batoid's vacuum medium
else:
    AIR = AnchoredValue(ConstMedium(1.0), "AIR")


def _as_list(v):
    if v is None:
        return []
    if isinstance(v, np.ndarray):
        return v.ravel().tolist()
    if isinstance(v, (list, tuple)):
        return list(v)
    return [v]  # scalar


def _as_rows(v):
    if v is None:
        return []
    if isinstance(v, np.ndarray):
        v = v.tolist()
    if isinstance(v, (int, float, str)):
        return [[v]]
    v = list(v)
    if len(v) == 0:
        return []
    if not isinstance(v[0], (list, tuple, np.ndarray)):
        return [v]  # single flat row -> one row
    return [list(r) for r in v]


def _surface_name(surface) -> str:
    """Return a surface's comment (COMM) as a string, or its index when it has none.

    The ZMX tokenizer types every token, so a comment such as ``420 x 180mm Detector``
    comes back as ``[420, "x", "180mm", "Detector"]``; join it back with ``str``.
    """
    comm = getattr(surface, "COMM", None)
    if comm is None:
        return str(surface.index)
    if isinstance(comm, list):
        return " ".join(str(c) for c in comm)
    return str(comm)


class ZMX2YAML:
    """
    Convert Zemax prescriptions into Batoid optics and export them to YAML.

    This class parses a Zemax file using a custom parser, selects specific surfaces,
    applies field bias and entrance pupil settings, and exports the resulting Batoid
    Optic as a YAML dictionary. It also ensures all media are properly anchored in
    the YAML output for reuse.

    Parameters
    ----------
    zmx_file_name : str
        Path to the Zemax prescription (.ZMX) file.
    wanted_surf_list : list of str or int
        List of surface names or indices to extract from the prescription.
    enpp : str or int, optional
        Fallback surface for the entrance pupil, only used when the paraxial entrance pupil
        cannot be computed (see `build_dict_penp`).
    wavelength : float, optional
        Reference wavelength in micrometers, used to convert Zernike phase coefficients
        (given in waves) into lengths. Defaults to the system's primary wavelength.
    """

    _sellmeier_cache = {}
    _metadata_cache = {}

    def __init__(self, zmx_file_name=None, wanted_surf_list=None, enpp=None, wavelength=None):
        """
        Initialize the converter with a Zemax file and conversion settings.

        Parameters
        ----------
        zmx_file_name : str, optional
            Path to the Zemax ZMX prescription file.
        wanted_surf_list : list of str or int
            Surface names or indices to include in the output.
        enpp : str or int, optional
            Fallback surface for the entrance pupil, only used when the paraxial entrance
            pupil cannot be computed. The PENP surface is otherwise built from the paraxial
            entrance pupil of the system.
        wavelength : float, optional
            Reference wavelength in micrometers for Zernike phase surfaces (SZERNPHA).
            Defaults to the primary wavelength of the file (PWAV entry of WAVM).

        Raises
        ------
        Exception
            If zmx_file_name or wanted_surf_list is missing.
        """
        if zmx_file_name is None:
            raise Exception("No Prescription data file given.")
        else:
            self.zmx_file_name = zmx_file_name
            self.osys = parse_zmx(self.zmx_file_name)

        if wanted_surf_list is None:
            raise Exception("No surface given.")
        else:
            self.wanted_surf_list = [str(x) if isinstance(x, int) else x for x in wanted_surf_list]

        self.enpp = None if enpp is None else int(enpp)

        self.conv_coef = 1000 if self.osys.UNIT[0] == "MM" else (1)  # Conversion to meters if not

        # Reference wavelength in micrometers (None -> primary wavelength of the file, looked up on use)
        self._wavelength_um = None if wavelength is None else float(wavelength)

        # Medium cache: {(medium_tuple, anchor_name): AnchoredValue}
        self._medium_cache = {}

    @property
    def wavelength_number(self) -> int | None:
        """
        Number of the reference wavelength in the file (the PWAV entry, 1 if absent).

        None when the reference wavelength was given explicitly to the constructor.
        """
        if self._wavelength_um is not None:
            return None
        return int(getattr(self.osys, "PWAV", 1))

    @property
    def wavelength(self) -> float:
        """
        Reference wavelength in micrometers.

        This is the value passed to the constructor, or else the system's primary
        wavelength: the WAVM entry whose index matches PWAV (wavelength 1 if PWAV is absent).

        Raises
        ------
        ValueError
            If the file defines no wavelength matching the primary wavelength index.
        """
        if self._wavelength_um is not None:
            return self._wavelength_um
        pwav = self.wavelength_number
        for row in _as_rows(getattr(self.osys, "WAVM", None)):
            if len(row) > 1 and int(row[0]) == pwav:
                return float(row[1])
        raise ValueError(f"Primary wavelength {pwav} not found in WAVM; pass wavelength= explicitly.")

    def refractive_index(self, surface: Surface, n_before: float = 1.0) -> float:
        """
        Refractive index after `surface` at the reference wavelength.

        No GLAS keeps air (1.0); MIRROR flips the sign of the incoming index (Zemax
        convention); ___BLANK uses its model index; a catalog glass uses its Sellmeier
        coefficients, falling back to the nd value stored in GLAS if the glass is not found.

        Parameters
        ----------
        surface : Surface
            Surface whose following medium is wanted.
        n_before : float
            Index before the surface, only used for mirrors.
        """
        glas = getattr(surface, "GLAS", None)
        if glas is None:
            return 1.0 if n_before > 0 else -1.0
        glas = glas if isinstance(glas, list) else [glas]
        sign = 1.0 if n_before > 0 else -1.0
        name = str(glas[0])
        if name == "MIRROR":
            return -n_before
        if name == "___BLANK":
            return sign * float(glas[3])
        try:
            b1, b2, b3, c1, c2, c3 = self.find_sellmeier_coefs(
                name, [c.lower() for c in self._fmiu("GLASSCA")]
            )
        except ValueError:
            if len(glas) > 3 and isinstance(glas[3], (int, float)) and glas[3] > 0:
                logger.warning(f"Glass {name} not found, using its nd = {glas[3]} for paraxial values")
                return sign * float(glas[3])
            raise
        l2 = self.wavelength**2
        n2 = 1 + b1 * l2 / (l2 - c1) + b2 * l2 / (l2 - c2) + b3 * l2 / (l2 - c3)
        return sign * float(np.sqrt(n2))

    @property
    def entrance_pupil(self) -> EntrancePupil:
        """
        Paraxial entrance pupil at the reference wavelength, in lens units.

        ``position`` is measured from the vertex of surface 1 (as Zemax ENPP does) and
        ``diameter`` follows the aperture type of the file (see `paraxial.entrance_pupil`).
        """
        return entrance_pupil(self.osys, self.refractive_index)

    def _fmiu(self, key: str) -> list[str]:
        """Return the last field of every FMIU row whose second column is `key`."""
        rows = _as_rows(getattr(self.osys, "FMIU", None))
        return [str(r[-1]) for r in rows if len(r) > 1 and r[1] == key]

    def extract_asphere_coefs(self, surface: Surface) -> list:
        """
        Extract aspheric surface coefficients from a prescription surface and convert them.

        Parameters
        ----------
        surface : Surface
            The surface object containing asphere parameters.

        Returns
        -------
        list
            List of converted aspheric coefficients.
        """
        converted_params_corrected = []
        for index, value in surface.PARM:
            if index == 0:
                continue  # Skip PARM0
            if index > 8:
                break  # Stop after PARM8
            exponent = np.log10(self.conv_coef) * (2 * index - 1)  # Compute the conversion exponent
            converted_value = value * (10**exponent)  # Apply conversion
            converted_params_corrected.append(
                float(converted_value)
            )  # r^2, r^4, r^6, r^8, r^10, r^12, r^14, r^16
        return converted_params_corrected

    def extract_diffraction_coefs(self, surface: Surface) -> list:
        """
        Extract Binary 2 phase coefficients from a prescription surface and convert them.

        Parameters
        ----------
        surface : Surface
            Surface whose PARM 0 holds the diffraction order, XDAT 1 the number of terms,
            XDAT 2 the normalization radius and XDAT 3... the phase coefficients.

        Returns
        -------
        list
            Coefficients multiplied by the diffraction order and divided by the normalization
            radius (in meters) to the power 2i, for i = 1..n_terms.
        """
        parm = {int(row[0]): row[1] for row in _as_rows(getattr(surface, "PARM", None)) if len(row) > 1}
        diff_order = int(parm.get(0, 1))
        xdat = {int(row[0]): row[1] for row in _as_rows(getattr(surface, "XDAT", None)) if len(row) > 1}
        n_terms = int(xdat.get(1, 1))
        norm_rad = float(xdat.get(2, 1.0)) / self.conv_coef
        diff_coefs = [0.0] * n_terms
        for i in range(1, n_terms + 1):
            value = float(xdat.get(i + 2, 0.0))  # XDAT 3 -> term 1, XDAT 4 -> term 2, ...
            diff_coefs[i - 1] = value * diff_order / (norm_rad ** (2 * i))
        return diff_coefs

    def extract_zernike_coefs(self, surface: Surface) -> list:
        """
        Extract Zernike polynomial coefficients from a prescription surface.

        Parameters
        ----------
        surface : SurfacePRD
            Surface containing Zernike data fields (e.g., XDAT3, XDAT4...).

        Returns
        -------
        list
            List of Zernike coefficients.
        """
        indexes = [row[0] for row in surface.XDAT]  # Get the first column of XDAT for indexes
        xdat = [row[1] for row in surface.XDAT]  # Get the second column of XDAT for values
        n_zernike = int(xdat[0])  # Number of Zernike coefficients

        znk = []
        for index, value in zip(indexes, xdat):
            if index < 3:
                continue  # Skip XDAT1 and XDAT2
            if index > n_zernike + 2:
                break  # Stop after the last Zernike coefficient

            znk.append(float(value))  # Adjust index to start from 0

        return znk

    @staticmethod
    def medium(n_or_coefs: float | list | tuple) -> ConstMedium | SellmeierMedium:
        """
        Create a constant-index or Sellmeier medium for use in an optical model.

        Parameters
        ----------
        n_or_coefs : float or list/tuple
            If float, returns ConstMedium(n). If list/tuple of 6, returns SellmeierMedium(*coefs).

        Returns
        -------
        object
            Batoid medium with constant index or Sellmeier coefficients.
        """
        if isinstance(n_or_coefs, (list, tuple)) and len(n_or_coefs) == 6:  # noqa: UP038
            return SellmeierMedium(n_or_coefs)  # type: ignore
        return ConstMedium(n_or_coefs)  # type: ignore

    @staticmethod
    def insert_swapped_mediums(a: dict, b: dict) -> dict:
        """
        Replace all mediums in optic `a` by those from optic `b` with matching anchors.

        Parameters
        ----------
        a : dict
            Target optic where mediums will be replaced.
        b : dict
            Source optic providing the AnchoredValue-wrapped mediums.

        Returns
        -------
        dict
            New optic object with swapped mediums.
        """
        new_b = {}
        for key in a:
            if key == "inMedium":
                new_b[key] = a["outMedium"]  # swap!
            elif key == "outMedium":
                new_b[key] = a["inMedium"]  # swap!
            elif key in b:
                new_b[key] = b[key]
        # Add any other fields from b that aren’t in a (fallback)
        for key in b:
            if key not in new_b:
                new_b[key] = b[key]
        return new_b

    def build_dict_surf(self, surf_idx: int | str) -> dict:
        """
        Build a surface dictionary for a specific optical surface.

        Parameters
        ----------
        surf_idx : int
            Index of the surface.

        Returns
        -------
        dict
            Dictionary describing the surface parameters.

        Raises
        ------
        ValueError
            If the surface type is not handled.
        """
        surf_idx = int(surf_idx)
        surface = self.osys.get_surface(surf_idx)
        conv_coef = self.conv_coef

        curv = getattr(surface, "CURV", [0.0])[0]
        r = np.inf if curv == 0.0 else 1.0 / (curv * conv_coef)

        # Plane case
        if (np.inf == r) and (surface.TYPE == "STANDARD"):
            return {"type": "Plane"}

        conic = getattr(surface, "CONI", 0.0)

        if surface.TYPE == "STANDARD":
            shape_type = "Paraboloid" if conic == -1 else ("Sphere" if conic == 0 else "Quadric")
            if shape_type == "Paraboloid" or shape_type == "Sphere":
                return {"type": shape_type, "R": r}
            else:
                return {"type": shape_type, "R": r, "conic": conic}
        elif surface.TYPE in ("EVENASPH", "BINARY_2"):
            coefs = self.extract_asphere_coefs(surface)
            return {"type": "Asphere", "imin": 1, "R": r, "conic": conic, "coefs": coefs}
        elif surface.TYPE == "BICONICX":
            conic_y = conic
            conic_x = surface.PARM[2]
            rx = surface.PARM[1] / conv_coef
            return {"type": "Biconic", "Ry": r, "Rx": rx, "ky": conic_y, "kx": conic_x}
        elif surface.TYPE == "SZERNSAG":
            norm_rad = surface.XDAT[1][1] / self.conv_coef
            znk_coefs = [c / self.conv_coef for c in self.extract_zernike_coefs(surface)]
            znk_coefs.insert(0, 0.0)
            asph_coefs = self.extract_asphere_coefs(surface)
            surfaces = [
                {"type": "Asphere", "imin": 1, "R": r, "conic": conic, "coefs": asph_coefs},
                {"type": "Zernike", "coef": znk_coefs, "R_outer": norm_rad, "R_inner": 0.0},
            ]
            return {"type": "Sum", "items": surfaces}
        elif surface.TYPE == "SZERNPHA":
            norm_rad = surface.XDAT[1][1] / self.conv_coef
            wavelength_m = self.wavelength * 1e-6  # micrometers -> meters
            znk_coefs = [c * wavelength_m for c in self.extract_zernike_coefs(surface)]  # waves -> meters
            znk_coefs.insert(0, 0.0)

            shape_type = (
                "Plane"
                if r == np.inf
                else ("Paraboloid" if conic == -1 else ("Sphere" if conic == 0 else "Quadric"))
            )
            base_surface = {"type": shape_type, "R": r}
            if shape_type == "Quadric":
                base_surface["conic"] = conic
            surfaces = [
                base_surface,
                {"type": "Zernike", "coef": znk_coefs, "R_outer": norm_rad, "R_inner": 0.0},
            ]
            return {"type": "Sum", "items": surfaces}
        elif surface.TYPE == "XPOLYNOM":
            norm_rad = surface.XDAT[1][1] / self.conv_coef
            ply_coefs = [c / self.conv_coef for c in self.extract_zernike_coefs(surface)]

            shape_type = (
                "Plane"
                if r == np.inf
                else ("Paraboloid" if conic == -1 else ("Sphere" if conic == 0 else "Quadric"))
            )
            base_surface = {"type": shape_type, "R": r}
            if shape_type == "Quadric":
                base_surface["conic"] = conic
            surfaces = [
                base_surface,
                {"type": "XPolynom", "coef": ply_coefs, "R_norm": norm_rad},
            ]
            return {"type": "Sum", "items": surfaces}
        else:
            raise ValueError(f"Surface type {surface.TYPE} not handled")

    def build_dict_obsc(self, surf_idx: int | str) -> dict:
        """
        Build an obscuration dictionary for a given surface.

        Parameters
        ----------
        surf_idx : int or str
            Index of the obscured surface.

        Returns
        -------
        dict
            Obscuration information dictionary.
        """
        surf_idx = int(surf_idx)
        conv_coef = self.conv_coef
        surface = self.osys.get_surface(surf_idx)

        obdc = getattr(surface, "OBDC", None)
        decents = [float(x) / conv_coef for x in obdc] if obdc is not None else [0.0, 0.0]

        shape_defs = {
            "CLAP": ("ClearAnnulus", ["inner", "outer"]),
            "OBSC": ("ClearAnnulus", ["inner", "outer"]),
            "ELAP": ("ClearEllipse", ["semi_major", "semi_minor"]),
            "ELOB": ("ObscEllipse", ["semi_major", "semi_minor"]),
            "SQAP": ("ClearRectangle", ["width", "height"]),
            "SQOB": ("ObscRectangle", ["width", "height"]),
            "USAP": ("ClearPolygon", ["xs", "ys"]),
            "USOB": ("ObscPolygon", ["xs", "ys"]),
        }

        for attr, (shape_type, keys) in shape_defs.items():
            data = getattr(surface, attr, None)
            if data is not None:
                if attr in ["USAP", "USOB"]:
                    xs = [float(row[1]) / conv_coef for row in surface.UDAD[1:-1]]
                    ys = [float(row[2]) / conv_coef for row in surface.UDAD[1:-1]]
                    # Save center point associated with surface name
                    name = _surface_name(surface)
                    ZMX2YAML._metadata_cache[name] = {
                        "center_point": (surface.UDAD[-1][1] / conv_coef, surface.UDAD[-1][2] / conv_coef)
                    }
                    dims = [xs, ys]
                    return {
                        "type": shape_type,
                        **dict(zip(keys, dims, strict=False)),
                    }
                else:
                    dims = (
                        [float(x) * 2 / conv_coef for x in data]
                        if attr in ["SQAP", "SQOB"]
                        else [float(x) / conv_coef for x in data]
                    )
                    return {
                        "type": shape_type,
                        "x": decents[0],
                        "y": decents[1],
                        **dict(zip(keys, dims, strict=False)),
                    }
        return {
            "type": "ClearCircle",
            "x": decents[0],
            "y": decents[1],
            "radius": float(surface.DIAM[0]) / 2 / conv_coef,
        }

    def build_dict_crds(self, surf_idx: int | str) -> dict:
        """
        Build a coordinate system dictionary for a given surface.

        Parameters
        ----------
        surf_idx : int or str
            Surface identifier to extract the coordinate break from.

        Returns
        -------
        dict
            Dictionary with coordinate system changes.
        """
        surf_idx = int(surf_idx)
        conv_coef = self.conv_coef

        surf_global_coords = self.osys.get_surface(surf_idx).global_coords(ref_index=1)

        rot_center = (surf_global_coords.translation / conv_coef).tolist()
        angles = surf_global_coords.rotation.as_euler(
            "XYZ", degrees=False
        ).tolist()  # Uppercase for intrinsic Rx * Ry * Rz sequence
        return {
            "x": rot_center[0],
            "y": rot_center[1],
            "z": rot_center[2],
            "rotX": angles[0],
            "rotY": angles[1],
            "rotZ": angles[2],
        }

    @staticmethod
    def find_sellmeier_coefs(glas: str, glass_catalogs: list[str]) -> list:
        """
        Find Sellmeier coefficients for a given glass type from Zemax AGF catalog files.

        This function searches through the provided list of glass catalog names and looks for
        the specified glass name. When found, it extracts the Sellmeier coefficients from the
        corresponding "CD" line and returns them in the order [B1, B2, B3, C1, C2, C3].
        Results are cached for efficiency.

        Parameters
        ----------
        glas : str
            The name of the glass to search for.
        glass_catalogs : list[str]
            List of glass catalog base names (without ".AGF" extension).

        Returns
        -------
        list
            List of Sellmeier coefficients [B1, B2, B3, C1, C2, C3].

        Raises
        ------
        ValueError
            If the glass type is not found in any of the provided AGF files.
        """
        # Check if the glass is already cached
        if glas in ZMX2YAML._sellmeier_cache:
            return ZMX2YAML._sellmeier_cache[glas]

        # Determine the AGF file to use based on the glass name
        agf_file = None
        found_catalog = None
        for cat in glass_catalogs:
            root, file_extension = os.path.splitext(cat)
            cat_upper = root.upper()
            catalog_dict = globals().get(cat_upper)
            if catalog_dict and glas in catalog_dict:
                agf_file = os.path.join(os.path.dirname(__file__), "AGF_files", catalog_dict[glas])
                found_catalog = cat_upper
                break
        if agf_file is None:
            raise ValueError(f"Glass {glas} not found in {' or '.join(glass_catalogs)}")

        # Delete unused catalog dicts from globals to free memory
        # for cat in glass_catalogs:
        #     cat_upper = cat.upper()
        #     if cat_upper != found_catalog and cat_upper in globals():
        #         del globals()[cat_upper]

        # Parse the AGF file to find Sellmeier coefficients
        with open(agf_file, "r") as file:
            lines = file.readlines()
            _glas_found = False
            sellmeier_coefs = None
            for line in lines:
                line = line.strip()
                parts = line.split()
                if _glas_found and parts[0] == "CD":
                    coefs = [float(x) for x in parts[1:7]]
                    sellmeier_coefs = [coefs[0], coefs[2], coefs[4], coefs[1], coefs[3], coefs[5]]
                    logger.debug(f"Found medium {glas} in {agf_file}")
                    ZMX2YAML._sellmeier_cache[glas] = sellmeier_coefs
                    return sellmeier_coefs
                if len(parts) > 1 and glas == parts[1]:
                    _glas_found = True
                    continue
        raise ValueError(f"Glass {glas} not found in {found_catalog or 'specified catalogs'}")

    def build_dict_optc(self, surf_idx: int | str) -> Generator[dict, None, None]:
        """
        Build an optical surface dictionary for a lens or mirror.

        Parameters
        ----------
        surf_idx : int or str
            Index or name of the optical surface.

        Returns
        -------
        Generator[dict, None, None]
            Yields dictionaries representing Batoid optical surfaces.
        """
        surf_idx = int(surf_idx)
        surface = self.osys.get_surface(surf_idx)

        name = _surface_name(surface)

        glass_catalogs = [c.lower() for c in self._fmiu("GLASSCA")]

        glas = getattr(surface, "GLAS", None)  # returns None if does not exist
        is_mirror = glas is not None and glas[0] == "MIRROR"
        is_refact = glas is None or glas[0] != "MIRROR" or glas[0] == "___BLANK"

        if is_refact and glas is not None:
            if glas[0] == "___BLANK":
                logger.debug(f"Surface {surf_idx} has GLAS=___BLANK, using constant medium")
                if _BATOID_AVAILABLE:
                    import batoid

                    medium = AnchoredValue(batoid.ConstMedium(float(glas[3])), str(glas[0]))
                else:
                    medium = AnchoredValue(ConstMedium(float(glas[3])), str(glas[0]))
            else:
                sellmeier_coefs = self.find_sellmeier_coefs(glas[0], glass_catalogs)
                logger.debug(f"Creating medium for glas={glas[0]} with coefs={sellmeier_coefs}")
                # Use a tuple for coefs to make it hashable
                cache_key = (tuple(sellmeier_coefs), str(glas[0]))
                if cache_key not in self._medium_cache:
                    self._medium_cache[cache_key] = AnchoredValue(self.medium(sellmeier_coefs), str(glas[0]))
                medium = self._medium_cache[cache_key]
                logger.debug(
                    f"medium type={type(medium.value)} anchor={medium.anchor_name} value={medium.value}"
                )
        else:
            medium = AIR
            logger.debug(
                f"Using AIR medium type={type(medium.value)} anchor={medium.anchor_name} value={medium.value}"
            )

        yield {
            "type": "Mirror" if is_mirror else ("RefractiveInterface"),
            "name": name,
            **({"inMedium": AIR, "outMedium": medium} if is_refact else {}),
            "surface": self.build_dict_surf(surf_idx),
            "obscuration": self.build_dict_obsc(surf_idx),
            "coordSys": self.build_dict_crds(surf_idx),
        }

        if surface.TYPE == "BINARY_2":
            bin_coefs = self.extract_diffraction_coefs(surface)
            sag_screen = {"type": "Asphere", "imin": 1, "R": np.inf, "conic": 0, "coefs": bin_coefs}
            yield {
                "type": "OPDScreen",
                "name": "diffraction_" + name,
                "surface": self.build_dict_surf(surf_idx),
                "screen": sag_screen,
                "obscuration": self.build_dict_obsc(surf_idx),
                "coordSys": self.build_dict_crds(surf_idx),
            }

    def _paraxial_penp(self) -> EntrancePupil | None:
        """Paraxial entrance pupil if both its position and diameter are known, else None."""
        try:
            enp = self.entrance_pupil
        except ValueError as err:
            logger.warning(f"Entrance pupil not computed: {err}")
            return None
        if enp.diameter is None:
            return None
        return enp

    def build_dict_penp(self) -> dict:
        """
        Build the PENP surface: a plane in air at the paraxial entrance pupil.

        The plane is centered on the object-space axis, at the entrance pupil position
        measured from the vertex of surface 1 (the origin of every ``coordSys``), with a
        clear circular aperture of the entrance pupil diameter.

        If the entrance pupil cannot be computed (unsupported aperture type, telecentric
        object space...), falls back to the ``enpp`` surface renamed "PENP".

        Returns
        -------
        dict
            Dictionary of the PENP surface, always named "PENP".

        Raises
        ------
        ValueError
            If the entrance pupil cannot be computed and no ``enpp`` surface was given.
        """
        enp = self._paraxial_penp()
        if enp is None:
            if self.enpp is None:
                raise ValueError(
                    "The paraxial entrance pupil cannot be computed for this system: "
                    "pass enpp= to use a surface of the file as the entrance pupil."
                )
            logger.warning(f"Using surface {self.enpp} as the entrance pupil (PENP).")
            d = next(self.build_dict_optc(self.enpp))
            d["name"] = "PENP"
            return d
        return {
            "type": "RefractiveInterface",
            "name": "PENP",
            "inMedium": AIR,
            "outMedium": AIR,
            "surface": {"type": "Plane"},
            "obscuration": {
                "type": "ClearCircle",
                "x": 0.0,
                "y": 0.0,
                "radius": enp.diameter / 2 / self.conv_coef,
            },
            "coordSys": {
                "x": 0.0,
                "y": 0.0,
                "z": enp.position / self.conv_coef,
                "rotX": 0.0,
                "rotY": 0.0,
                "rotZ": 0.0,
            },
        }

    def build_dict_stop(self) -> dict:
        """
        Build the dictionary representation of the system STOP surface (the PENP surface).

        Returns
        -------
        dict
            Dictionary of STOP surface parameters.
        """
        return self.build_dict_penp()

    def pupil_size(self) -> float:
        """Entrance pupil diameter in meters (the file's ENPD if it cannot be computed)."""
        enp = self._paraxial_penp()
        if enp is None:
            return float(getattr(self.osys, "ENPD", 0.0)) / self.conv_coef
        return enp.diameter / self.conv_coef

    def build_dict_dctr(self) -> dict:
        """
        Build the dictionary for the detector surface.

        Returns
        -------
        dict
            Dictionary with detector surface properties.
        """
        surface = self.osys.surfaces[-1]
        surf_idx = surface.index

        name = _surface_name(surface)

        return {
            "type": "Detector",
            "name": name,
            "surface": self.build_dict_surf(surf_idx),
            "obscuration": self.build_dict_obsc(surf_idx),
            "coordSys": self.build_dict_crds(surf_idx),
        }

    def _entrance_pupil_meta(self) -> dict:
        """Entrance pupil position and diameter for the metadata, in meters (empty if unavailable)."""
        try:
            enp = self.entrance_pupil
        except ValueError as err:
            logger.warning(f"Entrance pupil not computed: {err}")
            return {}
        return {
            "entrancePupilPosition": enp.position / self.conv_coef,
            **({"entrancePupilDiameter": enp.diameter / self.conv_coef} if enp.diameter is not None else {}),
            "apertureType": enp.aperture_type,
        }

    def build_dict_meta(self) -> dict:
        """
        Generate metadata for the entire optical system.

        Returns
        -------
        dict
            Dictionary containing system-level metadata (e.g., title, author).
        """
        # wavelengths = [float(row[1]) for row in self.osys.WAVM]  # Extract wavelengths from WAVM
        # wavelengths_w = [float(row[-1]) for row in self.osys.WAVM]  # Extract wavelength weights from WAVM
        # fields = [[float(x), float(y)] for x, y in zip(self.osys.XFLN, self.osys.YFLN)]  # Extract fields from XFLN and YFLN
        # fields_w = [float(x) for x in self.osys.FWGN]  # Extract field weights from XFLN

        wavelengths = [float(row[1]) for row in _as_rows(self.osys.WAVM)]  # Extract wavelengths from WAVM
        wavelengths_w = [
            float(row[-1]) for row in _as_rows(self.osys.WAVM)
        ]  # Extract wavelength weights from WAVM
        fields = [
            [float(x), float(y)] for x, y in zip(_as_list(self.osys.XFLN), _as_list(self.osys.YFLN))
        ]  # Extract fields from XFLN and YFLN
        fields_w = [float(x) for x in _as_list(self.osys.FWGN)]  # Extract field weights from FWGN

        return {
            "metaData": {
                "file": next(iter(self._fmiu("PROJECT")), ""),
                **({"glassCatalogs": [c.lower() for c in self._fmiu("GLASSCA")]}),
                "wavelengths": wavelengths,
                "wavelengthWeights": wavelengths_w,
                "referenceWavelength": self.wavelength,
                **(
                    {"referenceWavelengthNumber": self.wavelength_number}
                    if self.wavelength_number is not None
                    else {}
                ),
                "fields": fields,
                "fieldWeights": fields_w,
                "isAfocal": bool(
                    getattr(self.osys, "FTYP", [None, None, None, None, None, None, 0, None])[6]
                ),
                **(
                    {
                        "centerPoints": {
                            name: list(meta["center_point"])
                            for name, meta in ZMX2YAML._metadata_cache.items()
                        }
                    }
                    if ZMX2YAML._metadata_cache
                    else {}
                ),
                **self._entrance_pupil_meta(),
                "stopSurface": next(self.build_dict_optc(self.osys.stop_surface.index)),
            }
        }

    def build_dict_opsy(self) -> dict:
        """
        Build the top-level optical system dictionary.

        Returns
        -------
        dict
            The full Batoid optical system dictionary with nested elements.
        """
        conv_coef = self.conv_coef
        items = [d for surf in self.wanted_surf_list for d in self.build_dict_optc(surf)]

        has_glas = lambda surface: getattr(surface, "GLAS", [])
        is_refract = lambda glas: bool(glas) and isinstance(glas[0], str) and not glas[0].startswith("MIRROR")
        surfaces = [self.osys.get_surface(int(surf)) for surf in self.wanted_surf_list]
        are_refract = [is_refract(has_glas(surface)) for surface in surfaces]

        for i, (a, b) in enumerate(zip(items, items[1:], strict=False)):
            if a["type"] == "RefractiveInterface" and b["type"] == "RefractiveInterface":
                if are_refract[i] and not are_refract[i + 1]:
                    b["obscuration"] = a["obscuration"]
                    items[i + 1] = self.insert_swapped_mediums(a, b)  # Reassign updated b
        items.insert(0, self.build_dict_penp())
        items.append(self.build_dict_dctr())

        return {
            "opticalSystem": {
                "type": "CompoundOptic",
                "inMedium": AIR,
                "outMedium": AIR,
                "medium": AIR,
                "backDist": -float(self.osys.get_surface(1).DISZ) / conv_coef,
                "pupilSize": self.pupil_size(),
                "stopSurface": self.build_dict_stop(),
                "items": items,
            }
        }

    def build_dict_media(self) -> dict:
        """
        Collect all unique media AnchoredValue objects from the _MEDIA dict.

        .. important::
            "build_dict_opsy" should be called first to populate _MEDIA.

        .. danger::
            Should NOT be used because anchors are not natively given in
            "opticalSystem" by Batoid

        Returns
        -------
        dict
            Dictionary of all media with anchor names as keys.
        """
        media = {anchor_name: av for anchor_name, av in _MEDIA.items()}
        return {"media": media}

    def build_dict_file(self) -> dict:
        """
        Compile all optical system components and metadata into one dictionary.

        Returns
        -------
        dict
            Full optical system definition ready to be serialized.
        """
        return self.build_dict_opsy() | self.build_dict_meta()

    @staticmethod
    def anchor_correction(f: TextIO) -> None:
        """
        Post-process a YAML file to replace auto-generated anchor IDs with human-readable anchor names.

        This function reads the YAML file, replaces all occurrences of &idNNN and *idNNN
        (auto-generated YAML anchors and references) with the corresponding anchor names.

        Parameters
        ----------
        f : TextIO
            An open file object for the YAML file, opened in read/write mode.
        """
        id_to_name = {}
        for id_key, node in _ID_AND_NODE.items():
            id_to_name[id_key] = []
            for name_key, name_node in _NAME_AND_NODE.items():
                if node == name_node:
                    id_to_name[id_key].append(name_key)
        # Clear the global dictionaries
        logger.debug(f"YAML anchor names: {list(_NAME_AND_NODE.keys())}")
        logger.debug(f"YAML anchor ids: {list(_ID_AND_NODE.keys())}")
        _NAME_AND_NODE.clear()
        _ID_AND_NODE.clear()
        _MEDIA.clear()

        # Post-process YAML file to replace &idNNN and *idNNN with anchor names
        f.seek(0)  # Back to the start of the file
        yaml_str = f.read()
        for id_key, name_keys in id_to_name.items():
            for name_key in name_keys:
                yaml_str = yaml_str.replace(f"&{id_key}", f"&{name_key}")
                yaml_str = yaml_str.replace(f"*{id_key}", f"*{name_key}")
        f.seek(0)  # Back to the start of the file
        f.write(yaml_str)
        f.truncate()  # End of file truncation to remove old content (not necessary)

    def write_yaml(self, name: str) -> None:
        """
        Write the current optical system dictionary to a YAML file.

        Parameters
        ----------
        name : str
            File name or path to write the YAML output to.

        Returns
        -------
        None
        """

        with open(name, "w+", encoding="utf-8") as f:
            yaml.dump(
                self.build_dict_file(),
                f,
                Dumper=AnchorDumper,
                sort_keys=False,  # Keep field order if possible
                default_flow_style=False,  # Force expanded block style
                indent=2,  # 2 spaces
                width=80,  # Wrap lines sensibly
                allow_unicode=True,  # In case non-ASCII names show up
            )

            self.anchor_correction(f)
