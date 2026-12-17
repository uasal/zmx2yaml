"""Unit tests for the ZMX text parser and its global-coordinate computation."""

import numpy as np
import pytest

from zmx2yaml.zmx_parser import (
    OpticalSystem,
    Surface,
    _collapse,
    _tokenize,
    _typed_value,
    parse_zmx,
)


@pytest.mark.parametrize(
    "token, expected",
    [
        ("12", 12),
        ("-3", -3),
        ("1.5E-3", 1.5e-3),
        ("INFINITY", float("inf")),
        ('"7"', "7"),  # quoted stays a string
        ('""', None),  # empty literal is ignored
        ("N-BK7", "N-BK7"),
    ],
)
def test_typed_value(token, expected):
    assert _typed_value(token) == expected


def test_tokenize_keeps_quoted_strings():
    assert _tokenize('QF "COATING.DAT" 3') == ["QF", '"COATING.DAT"', "3"]


def test_collapse():
    assert _collapse([]) is True
    assert _collapse([4]) == 4
    assert _collapse([1, "a"]) == [1, "a"]


def test_parse_system_level_attributes(simple_zmx):
    osys = parse_zmx(simple_zmx)
    assert isinstance(osys, OpticalSystem)
    assert osys.UNIT[0] == "MM"
    assert osys.ENPD == 50
    assert osys.NAME == ["Synthetic", "test", "system"]
    # Repeated keywords become a list of records
    assert osys.WAVM == [[1, 0.55, 1], [2, 0.65, 0.5]]
    # Flush-left lines after the last surface belong to the system, not to the last surface
    assert osys.BLNK is True
    assert osys.FMIU == [["PROJ", "PROJECT", "simple_system.zmx"], ["ROOT", "GLASSCA", "SCHOTT.AGF"]]
    assert not hasattr(osys.get_surface(8), "FMIU")
    assert osys.COFN == ["QF", "COATING.DAT", "SCATTER_PROFILE.DAT"]
    assert "FMIU" in osys.keys()


def test_parse_surfaces(simple_zmx):
    osys = parse_zmx(simple_zmx)
    assert len(osys) == 9
    assert [s.index for s in osys] == list(range(9))
    s3 = osys.get_surface(3)
    assert isinstance(s3, Surface)
    assert s3.TYPE == "EVENASPH"
    assert s3.CONI == -0.5
    assert s3.PARM == [[1, 0], [2, 1.0e-6], [3, -2.0e-10]]
    assert s3.GLAS[0] == "N-BK7"
    assert s3.get("MISSING", "default") == "default"
    assert osys.get_surface(0).DISZ == float("inf")
    assert osys.get_surface(8).COMM == [420, "x", "180mm", "Detector"]
    assert "Lens front" in repr(s3) or "'Lens', 'front'" in repr(s3)


def test_stop_surface(simple_zmx):
    osys = parse_zmx(simple_zmx)
    assert osys.stop_index == 2
    assert osys.stop_surface.is_stop
    assert not osys.get_surface(3).is_stop


def test_get_surface_missing_index(simple_zmx):
    osys = parse_zmx(simple_zmx)
    with pytest.raises(KeyError):
        osys.get_surface(99)


def test_utf16_file_is_read(simple_zmx, tmp_path):
    utf16 = tmp_path / "utf16.zmx"
    utf16.write_text(simple_zmx.read_text(encoding="utf-8"), encoding="utf-16")
    assert len(parse_zmx(utf16)) == 9


def test_unreadable_file_raises(tmp_path):
    bad = tmp_path / "empty.zmx"
    bad.write_text("VERS 1\nMODE SEQ\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Could not read surface data"):
        parse_zmx(bad)


def test_global_coords_thickness_only(simple_zmx):
    osys = parse_zmx(simple_zmx)
    gc = osys.get_surface(4).global_coords(ref_index=1)
    np.testing.assert_allclose(gc.translation, [0, 0, 115])
    np.testing.assert_allclose(gc.matrix, np.eye(3), atol=1e-12)


def test_global_coords_coordinate_breaks(simple_zmx):
    osys = parse_zmx(simple_zmx)
    mirror = osys.get_surface(6).global_coords()
    np.testing.assert_allclose(mirror.translation, [0, 0, 135], atol=1e-12)
    np.testing.assert_allclose(mirror.rotation.as_euler("XYZ"), [np.pi / 4, 0, 0], atol=1e-12)

    # Two 45 deg tilts about x, then -50 mm along the new local z axis
    detector = osys.get_surface(8).global_coords()
    np.testing.assert_allclose(detector.translation, [0, 50, 135], atol=1e-9)
    np.testing.assert_allclose(detector.rotation.as_euler("XYZ"), [np.pi / 2, 0, 0], atol=1e-9)
    assert "GlobalCoord" in repr(detector)


def test_global_coords_reference_frame(simple_zmx):
    osys = parse_zmx(simple_zmx)
    gc = osys.compute_global_coords(4, ref_index=2)
    np.testing.assert_allclose(gc.translation, [0, 0, 15])
    with pytest.raises(ValueError, match="only walks forward"):
        osys.compute_global_coords(1, ref_index=4)


def test_global_coords_surface_level_tilt(tmp_path):
    zmx = tmp_path / "scbd.zmx"
    zmx.write_text(
        "UNIT MM\n"
        "SURF 0\n  DISZ INFINITY\n"
        "SURF 1\n  TYPE STANDARD\n  DISZ 10\n"
        "SURF 2\n  TYPE STANDARD\n  DISZ 0\n"
        # before: decenter y by 2 mm, tilt x by 10 deg; after: undo the tilt
        "  SCBD 0 0 0 0 2 10 0 0\n"
        "  SCBD 1 1 0 0 -2 -10 0 0\n"
        "SURF 3\n  TYPE STANDARD\n  DISZ 0\n",
        encoding="utf-8",
    )
    osys = parse_zmx(zmx)
    s2 = osys.get_surface(2).global_coords()
    np.testing.assert_allclose(s2.translation, [0, 2, 10], atol=1e-12)
    np.testing.assert_allclose(s2.rotation.as_euler("XYZ", degrees=True), [10, 0, 0], atol=1e-9)
    # The "after" data returns the beam to its original axis for later surfaces
    s3 = osys.get_surface(3).global_coords()
    np.testing.assert_allclose(s3.translation, [0, 0, 10], atol=1e-9)
    np.testing.assert_allclose(s3.matrix, np.eye(3), atol=1e-9)


def test_surface_without_system_raises():
    with pytest.raises(RuntimeError, match="no parent OpticalSystem"):
        Surface(1).global_coords()
