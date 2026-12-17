"""
ZMX (Zemax/OpticStudio) file parser.

Parses a .ZMX text file into an OpticalSystem object holding general
system-level attributes, plus a list of Surface objects (one per SURF
block). Every 4-6 letter ZMX keyword becomes an attribute you can access
with dot notation. Types (int / float / str / list of any of these) are
inferred automatically from the raw tokens.

Also supports computing the global (rotation, translation) of any surface
relative to a reference surface, walking DISZ (thickness), dedicated
COORDBRK surfaces (via PARM), and surface-level tilt/decenter (via SCBD
"before"/"after" data), using scipy.spatial.transform.Rotation.
"""

import re
import shlex
from typing import Any, Dict, List, Optional, Tuple, Union

import numpy as np
from scipy.spatial.transform import Rotation


# --------------------------------------------------------------------------- #
# Raw rotation-matrix helpers (mirrors zmx_global_coords.py exactly, so
# composition matches bit-for-bit instead of going through scipy's
# quaternion-based Rotation, which is mathematically equivalent but
# numerically diverges over a long surface chain)
# --------------------------------------------------------------------------- #
def _rot_x(deg):
    a = np.radians(deg)
    c, s = np.cos(a), np.sin(a)
    return np.array([[1, 0, 0], [0, c, -s], [0, s, c]])


def _rot_y(deg):
    a = np.radians(deg)
    c, s = np.cos(a), np.sin(a)
    return np.array([[c, 0, s], [0, 1, 0], [-s, 0, c]])


def _rot_z(deg):
    a = np.radians(deg)
    c, s = np.cos(a), np.sin(a)
    return np.array([[c, -s, 0], [s, c, 0], [0, 0, 1]])


# --------------------------------------------------------------------------- #
# Encoding-tolerant file reader (as supplied)
# --------------------------------------------------------------------------- #
def _read_text_any_encoding(path):
    """Read a .zmx file, trying encodings Zemax commonly uses (often UTF-16)."""
    for enc in ("utf-16", "utf-8-sig", "utf-8", "latin-1"):
        try:
            with open(path, "r", encoding=enc) as f:
                text = f.read()
            if "SURF " in text:
                return text
        except (UnicodeError, UnicodeDecodeError):
            continue
    raise ValueError(
        f"Could not read surface data from {path} with any of the tried "
        f"encodings (utf-16, utf-8-sig, utf-8, latin-1)."
    )


# --------------------------------------------------------------------------- #
# Tokenizing / typing helpers
# --------------------------------------------------------------------------- #
def _tokenize(line: str) -> List[str]:
    """
    Split a data line into whitespace-separated tokens, keeping quoted
    strings (e.g. "COATING.DAT") intact as single tokens.
    """
    try:
        # shlex handles quotes; posix=True strips the quote chars for us,
        # but we want to know a token WAS quoted (to keep it as str even
        # if it looks numeric) so use posix=False and strip manually.
        lexer = shlex.shlex(line, posix=False)
        lexer.whitespace_split = True
        return list(lexer)
    except ValueError:
        # Unbalanced quotes etc. -> fall back to naive split
        return line.split()


def _is_quoted(token: str) -> bool:
    return len(token) >= 2 and token[0] == '"' and token[-1] == '"'


def _strip_quotes(token: str) -> str:
    return token[1:-1] if _is_quoted(token) else token


def _typed_value(token: str) -> Optional[Union[int, float, str]]:
    """
    Convert a single raw token to int, float, or str.
    Returns None for tokens that are empty / bare '""' (per spec: ignore).
    """
    was_quoted = _is_quoted(token)
    core = _strip_quotes(token)

    if core == "":
        # Empty string literal ("" ) or genuinely empty token -> ignore
        return None

    if was_quoted:
        return core

    # Try int first (handles leading +/-, but not things like "1.0")
    try:
        return int(core)
    except ValueError:
        pass

    # Try float (handles scientific notation, INFINITY-style tokens fall through)
    try:
        return float(core)
    except ValueError:
        pass

    return core


def _typed_values(tokens: List[str]) -> List[Union[int, float, str]]:
    values = []
    for tok in tokens:
        v = _typed_value(tok)
        if v is not None:
            values.append(v)
    return values


def _collapse(values: List[Any]) -> Any:
    """
    A single-occurrence attribute:
      - 0 values  -> True (bare flag, e.g. 'STOP')
      - 1 value   -> that scalar (int/float/str)
      - >1 values -> the list, as-is (may be mixed types)
    """
    if len(values) == 0:
        return True
    if len(values) == 1:
        return values[0]
    return values


# --------------------------------------------------------------------------- #
# Attribute container shared by OpticalSystem and Surface
# --------------------------------------------------------------------------- #
class _AttrBag:
    """
    Base class that accumulates ZMX keyword -> value(s), automatically
    turning repeated keywords into a list-of-records.
    """

    def __init__(self):
        # keyword -> list of "raw value lists", one entry per occurrence
        self._occurrences: Dict[str, List[List[Any]]] = {}
        # preserves the order keywords were first seen
        self._order: List[str] = []

    def _add_line(self, code: str, tokens: List[str]):
        values = _typed_values(tokens)
        if code not in self._occurrences:
            self._occurrences[code] = []
            self._order.append(code)
        self._occurrences[code].append(values)

    def _finalize(self):
        """Collapse accumulated occurrences into final attribute values."""
        for code, occ_list in self._occurrences.items():
            if len(occ_list) == 1:
                value = _collapse(occ_list[0])
            else:
                # Repeated keyword -> list of records (each collapsed).
                value = [_collapse(v) for v in occ_list]
            setattr(self, code, value)

    def keys(self) -> List[str]:
        """All ZMX keywords present on this object, in file order."""
        return list(self._order)

    def get(self, code: str, default=None):
        return getattr(self, code, default)

    def __repr__(self):
        return f"<{self.__class__.__name__} keys={self.keys()}>"


# --------------------------------------------------------------------------- #
# Global-coordinate helpers
# --------------------------------------------------------------------------- #
class GlobalCoord:
    """
    Result of a global-coordinate computation: an orientation (as a scipy
    Rotation) plus a translation (as a length-3 numpy array), both expressed
    in the frame of whatever reference surface was requested.
    """

    __slots__ = ("rotation", "translation")

    def __init__(self, rotation: Rotation, translation: np.ndarray):
        self.rotation = rotation
        self.translation = np.asarray(translation, dtype=float)

    @property
    def matrix(self) -> np.ndarray:
        """3x3 rotation matrix (local axes expressed in the reference frame)."""
        return self.rotation.as_matrix()

    def __repr__(self):
        import warnings

        t = np.array2string(self.translation, precision=4, suppress_small=True)
        with warnings.catch_warnings():
            # as_euler() warns on gimbal lock; harmless for a display repr.
            warnings.simplefilter("ignore")
            euler = self.rotation.as_euler("xyz", degrees=True).round(4).tolist()
        return f"<GlobalCoord t={t} euler_xyz_deg={euler}>"


def _decenter_tilt(dx, dy, tx, ty, tz, order) -> Tuple[np.ndarray, np.ndarray]:
    """
    One decenter+tilt operation. Returns (R, dec) as a raw 3x3 matrix and
    a length-3 vector, matching zmx_global_coords.cb_transform exactly.
    """
    dx, dy, tx, ty, tz = float(dx), float(dy), float(tx), float(ty), float(tz)
    if int(order) == 0:
        R = _rot_x(tx) @ _rot_y(ty) @ _rot_z(tz)
        dec = np.array([dx, dy, 0.0])
    else:
        R = _rot_z(tz) @ _rot_y(ty) @ _rot_x(tx)
        dec = R @ np.array([dx, dy, 0.0])
    return R, dec


def _get_coordbrk_params(surf: "Surface") -> Tuple[float, float, float, float, float, int]:
    parm = getattr(surf, "PARM", None)

    # Single-occurrence PARM collapses to a flat list (e.g. [1, 0.5])
    # instead of a list-of-records — wrap it so indexing is uniform,
    # same as _get_scbd_params does for SCBD.
    if isinstance(parm, list) and parm and not isinstance(parm[0], list):
        parm = [parm]

    pmap: Dict[int, Any] = {}
    if parm:
        for rec in parm:
            if isinstance(rec, list) and len(rec) >= 2 and isinstance(rec[0], (int, float)):
                pmap[int(rec[0])] = rec[1]
    dx = pmap.get(1, 0.0)
    dy = pmap.get(2, 0.0)
    tx = pmap.get(3, 0.0)
    ty = pmap.get(4, 0.0)
    tz = pmap.get(5, 0.0)
    order = int(pmap.get(6, 0))
    return dx, dy, tx, ty, tz, order


def _get_scbd_params(surf: "Surface"):
    """
    Extract 'before' and 'after' tilt/decenter data from a surface's SCBD
    field, each as (dx, dy, tx, ty, tz, order), or None if not present.

    SCBD is expected as two records: SCBD[0] = before-surface data,
    SCBD[1] = after-surface data, each record laid out as
    [_, order, _, dx, dy, tx, ty, tz, ...] (order at index 1, the five
    decenter/tilt values starting at index 3), per the ZMX SCBD format.
    """
    scbd = getattr(surf, "SCBD", None)
    if not scbd:
        return None, None

    # Normalize: a single SCBD occurrence collapses to one flat record
    # rather than a list-of-records; wrap it so indexing is uniform.
    if isinstance(scbd, list) and scbd and not isinstance(scbd[0], list):
        scbd = [scbd]

    def _record(rec):
        if not isinstance(rec, list) or len(rec) < 8:
            return None
        try:
            order = int(rec[1])
            dx, dy, tx, ty, tz = rec[3], rec[4], rec[5], rec[6], rec[7]
        except (IndexError, TypeError, ValueError):
            return None
        return dx, dy, tx, ty, tz, order

    before = _record(scbd[0]) if len(scbd) > 0 else None
    after = _record(scbd[1]) if len(scbd) > 1 else None
    return before, after


def _surface_before_transform(surf):
    if str(getattr(surf, "TYPE", "")).upper() == "COORDBRK":
        dx, dy, tx, ty, tz, order = _get_coordbrk_params(surf)
        return _decenter_tilt(dx, dy, tx, ty, tz, order)
    before, _after = _get_scbd_params(surf)
    if before is not None:
        return _decenter_tilt(*before)
    return np.eye(3), np.zeros(3)


def _surface_after_transform(surf):
    if str(getattr(surf, "TYPE", "")).upper() == "COORDBRK":
        return np.eye(3), np.zeros(3)
    _before, after = _get_scbd_params(surf)
    if after is not None:
        return _decenter_tilt(*after)
    return np.eye(3), np.zeros(3)


def _target_own_before_transform(surf):
    if str(getattr(surf, "TYPE", "")).upper() == "COORDBRK":
        return np.eye(3), np.zeros(3)
    before, _after = _get_scbd_params(surf)
    if before is not None:
        return _decenter_tilt(*before)
    return np.eye(3), np.zeros(3)


# --------------------------------------------------------------------------- #
# Surface
# --------------------------------------------------------------------------- #
class Surface(_AttrBag):
    def __init__(self, index: int):
        super().__init__()
        self.index = index  # the N in "SURF N"
        self._system: Optional["OpticalSystem"] = None  # set by parse_zmx

    @property
    def is_stop(self) -> bool:
        """True if this surface is the aperture stop (carries the ZMX STOP keyword)."""
        return bool(getattr(self, "STOP", False))

    def global_coords(self, ref_index: int = 1) -> GlobalCoord:
        """
        Global (rotation, translation) of this surface relative to the
        frame of surface `ref_index` (which is treated as the identity
        frame: R = I, t = 0) in the parent OpticalSystem.

        Walks forward from `ref_index` to this surface, accumulating:
          - DISZ (thickness) translations along the running local z axis
          - dedicated COORDBRK surfaces, via their PARM decenter/tilt data
          - surface-level tilt/decenter on any surface type, via its SCBD
            'before' and 'after' data

        For every surface strictly between `ref_index` and this one, both
        the 'before' and 'after' tilt/decenter are applied (since both
        affect where later surfaces end up). For this surface itself, only
        its own 'before' data is applied - its 'after' data only matters
        for surfaces beyond it, not for its own position.

        Returns a GlobalCoord(rotation, translation); use .matrix for the
        3x3 rotation matrix.

        Raises RuntimeError if this Surface wasn't produced by parse_zmx()
        (and so has no back-reference to its OpticalSystem).
        """
        if self._system is None:
            raise RuntimeError(
                "This Surface has no parent OpticalSystem reference; "
                "global_coords() requires a Surface produced by parse_zmx()."
            )
        return self._system.compute_global_coords(self.index, ref_index=ref_index)

    def __repr__(self):
        typ = getattr(self, "TYPE", "?")
        comm = getattr(self, "COMM", None)
        extra = f" COMM={comm!r}" if comm is not None else ""
        stop = " [STOP]" if self.is_stop else ""
        return f"<Surface {self.index} TYPE={typ}{extra}{stop} keys={self.keys()}>"


# --------------------------------------------------------------------------- #
# OpticalSystem
# --------------------------------------------------------------------------- #
class OpticalSystem(_AttrBag):
    def __init__(self):
        super().__init__()
        self.surfaces: List[Surface] = []
        self._surfaces_by_index: Dict[int, Surface] = {}

    def get_surface(self, index: int) -> "Surface":
        """Return the Surface whose 'SURF <index>' number matches `index`."""
        try:
            return self._surfaces_by_index[index]
        except KeyError:
            raise KeyError(
                f"No surface with index {index}. Available indices: {sorted(self._surfaces_by_index)}"
            )

    @property
    def stop_surface(self) -> Optional[Surface]:
        """
        The aperture stop surface, i.e. the one Surface in this system that
        carries the ZMX 'STOP' keyword. Returns None if no surface is
        marked as the stop (unusual, but not impossible for a partial file).
        """
        for surf in self.surfaces:
            if getattr(surf, "STOP", False):
                return surf
        return None

    @property
    def stop_index(self) -> Optional[int]:
        """The SURF index (the N in 'SURF N') of the aperture stop, or None."""
        stop = self.stop_surface
        return stop.index if stop is not None else None

    def compute_global_coords(self, target_index: int, ref_index: int = 1) -> GlobalCoord:
        """
        Compute the global (rotation, translation) of surface
        `target_index`, relative to surface `ref_index` treated as the
        identity frame (R = I, t = [0, 0, 0]) - i.e. `ref_index`'s own
        tilt/decenter, if any, is ignored; it purely anchors the frame.

        Walking forward surface-by-surface from `ref_index` to
        `target_index - 1`, each surface's full effect is folded in:
          1. its own 'before' tilt/decenter (COORDBRK PARM, or SCBD before)
          2. its 'after' tilt/decenter (SCBD after, if present)
          3. its DISZ thickness, translated along the resulting local z axis

        At `target_index` itself, only step 1 ('before') is applied, since
        that's what defines this surface's own frame; its 'after' data (if
        any) is irrelevant to its own position.

        Rotation composition uses scipy.spatial.transform.Rotation
        throughout, so `GlobalCoord.rotation` is a Rotation object
        (`.matrix` gives the 3x3 matrix, `.rotation.as_euler(...)` gives
        Euler angles, etc.).
        """
        if target_index < ref_index:
            raise ValueError(
                "compute_global_coords only walks forward through the "
                f"system; target_index ({target_index}) must be >= "
                f"ref_index ({ref_index})."
            )

        self.get_surface(ref_index)  # validate existence, raises if missing

        R_arr = np.eye(3)
        t_arr = np.zeros(3)

        i = ref_index
        while i < target_index:
            surf = self.get_surface(i)
            disz = getattr(surf, "DISZ", 0.0)
            if not isinstance(disz, (int, float)):
                disz = 0.0

            R_before, dec_before = _surface_before_transform(surf)
            R_own = R_arr @ R_before
            t_own = t_arr + R_arr @ dec_before

            R_after, dec_after = _surface_after_transform(surf)
            R_depart = R_own @ R_after
            t_depart = t_own + R_own @ dec_after

            thickness_vec = R_depart @ np.array([0.0, 0.0, float(disz)])

            R_arr = R_depart
            t_arr = t_depart + thickness_vec
            i += 1

        # Arrival state, plus the target's OWN before-transform only if it's
        # SCBD (a real surface's own pose) -- never for COORDBRK, whose PARM
        # transform belongs to the surface after it, not itself.
        target_surf = self.get_surface(target_index)
        R_before_self, dec_before_self = _target_own_before_transform(target_surf)
        R_target = R_arr @ R_before_self
        t_target = t_arr + R_arr @ dec_before_self

        return GlobalCoord(Rotation.from_matrix(R_target), t_target)

    def __len__(self):
        return len(self.surfaces)

    def __iter__(self):
        return iter(self.surfaces)

    def __repr__(self):
        return f"<OpticalSystem surfaces={len(self.surfaces)} keys={self.keys()}>"


# --------------------------------------------------------------------------- #
# Main parse function
# --------------------------------------------------------------------------- #
_SURF_RE = re.compile(r"^SURF\s+(-?\d+)\s*$")


def parse_zmx(path: str) -> OpticalSystem:
    text = _read_text_any_encoding(path)
    lines = text.splitlines()

    system = OpticalSystem()
    current: _AttrBag = system
    current_surface: Optional[Surface] = None

    for raw_line in lines:
        line = raw_line.rstrip("\r\n")
        stripped = line.strip()
        if not stripped:
            continue  # blank line (e.g. after FIMP) -> skip

        # Indentation is the structural signal in ZMX: fields belonging to
        # a surface are indented (leading whitespace); system-level
        # directives (before the first SURF, or after the last one) are
        # flush against column 0. Use this to decide where the line goes,
        # rather than assuming everything after "SURF 0" is surface data.
        is_indented = line[0] in (" ", "\t")

        tokens = _tokenize(stripped)
        if not tokens:
            continue

        code = tokens[0]
        rest = tokens[1:]

        m = _SURF_RE.match(stripped)
        if m:
            idx = int(m.group(1))
            current_surface = Surface(idx)
            current_surface._system = system
            system.surfaces.append(current_surface)
            system._surfaces_by_index[idx] = current_surface
            current = current_surface
            continue

        if not is_indented:
            # Flush-left line outside a SURF header -> system-level directive,
            # even if it appears after the surface blocks (e.g. BLNK, RWCH,
            # merit-function operands like ANCX/ANCY, TOL, MNUM, MOFF...).
            current = system

        current._add_line(code, rest)

    system._finalize()
    for surf in system.surfaces:
        surf._finalize()

    return system
