"""Tests for the paraxial entrance pupil calculation."""

import logging

import pytest

from zmx2yaml import ZMX2YAML
from zmx2yaml.paraxial import aperture_type, paraxial_curvature

HEADER = """UNIT MM X W X CM MR CPMM
{aperture}
WAVM 1 0.55 1
PWAV 1
"""

FOOTER = """FMIU ROOT GLASSCA SCHOTT.AGF
"""


def _surf(i, typ="STANDARD", curv=0.0, disz=0.0, extra=""):
    return f'SURF {i}\n  TYPE {typ}\n  CURV {curv} 0 0 0 0 ""\n  DISZ {disz}\n{extra}'


def _write(tmp_path, aperture, surfaces):
    path = tmp_path / "system.zmx"
    path.write_text(HEADER.format(aperture=aperture) + "".join(surfaces) + FOOTER)
    return path


def _converter(path, stop=2):
    return ZMX2YAML(zmx_file_name=path, wanted_surf_list=[stop], enpp=stop)


# Biconvex singlet (R = +/-100, n = 1.5, 5 mm thick), stop 20 mm behind it.
# By hand: M(surface 1 -> stop) = [[0.785, 23.0], [-0.0099167, 0.98333]]
SINGLET = [
    _surf(0, disz="INFINITY"),
    _surf(1, curv=0.01, disz=5, extra="  GLAS ___BLANK 1 0 1.5 50 0 0 0 0 0 0\n"),
    _surf(2, curv=-0.01, disz=20),
    _surf(3, disz=80, extra='  STOP\n  DIAM 10 1 0 0 1 ""\n'),
    _surf(4),
]


def test_stop_behind_plane_surface(simple_zmx):
    enp = _converter(simple_zmx).entrance_pupil
    # Nothing with power in front of the stop: the pupil is the stop itself
    assert enp.position == pytest.approx(100.0)
    assert enp.diameter == pytest.approx(50.0)
    assert enp.aperture_type == "EPD"


def test_singlet_float_by_stop(tmp_path):
    enp = _converter(_write(tmp_path, "FLOA", SINGLET), stop=3).entrance_pupil
    assert enp.aperture_type == "FLOAT_BY_STOP"
    assert enp.position == pytest.approx(23.0 / 0.785)
    assert enp.diameter == pytest.approx(2 * 10 / 0.785)


def test_singlet_image_fnum(tmp_path):
    enp = _converter(_write(tmp_path, "FNUM 5 0", SINGLET), stop=3).entrance_pupil
    assert enp.aperture_type == "IMAGE_FNUM"
    efl = 1 / (0.005 + 0.005 - 5 / 1.5 * 0.005 * 0.005)  # Gullstrand: phi1 + phi2 - t/n phi1 phi2
    assert enp.diameter == pytest.approx(efl / 5)


def test_unsupported_aperture_type(tmp_path, caplog):
    with caplog.at_level(logging.WARNING):
        enp = _converter(_write(tmp_path, "OBNA 0.1 0", SINGLET), stop=3).entrance_pupil
    assert enp.diameter is None
    assert enp.position == pytest.approx(23.0 / 0.785)
    assert "not supported" in caplog.text


def test_concave_mirror_in_front_of_stop(tmp_path):
    # f = 50 mirror, stop 25 mm in front of it: virtual image 50 mm behind it, magnified x2
    surfaces = [
        _surf(0, disz="INFINITY"),
        _surf(1, curv=-0.01, disz=-25, extra="  GLAS MIRROR 0 0 1.5 40 0 0 0 0 0 0\n"),
        _surf(2, disz=-50, extra='  STOP\n  DIAM 5 1 0 0 1 ""\n'),
        _surf(3),
    ]
    enp = _converter(_write(tmp_path, "FLOA", surfaces)).entrance_pupil
    assert enp.position == pytest.approx(50.0)
    assert enp.diameter == pytest.approx(20.0)


def test_catalog_glass_index_at_reference_wavelength(simple_zmx):
    conv = _converter(simple_zmx)
    lens = conv.osys.get_surface(3)  # N-BK7
    assert conv.refractive_index(lens) == pytest.approx(1.51852, abs=1e-4)
    assert conv.refractive_index(conv.osys.get_surface(6), 1.0) == -1.0  # mirror
    assert conv.refractive_index(conv.osys.get_surface(1)) == 1.0  # air


def test_even_asphere_r2_term_adds_curvature(simple_zmx):
    conv = _converter(simple_zmx)
    lens = conv.osys.get_surface(3)
    assert paraxial_curvature(lens) == pytest.approx(0.01)  # PARM 1 = 0
    lens.PARM = [[1, 0.001]]
    assert paraxial_curvature(lens) == pytest.approx(0.012)


def test_aperture_type(simple_zmx):
    assert aperture_type(_converter(simple_zmx).osys) == ("EPD", 50.0)


def test_metadata_has_entrance_pupil_in_meters(simple_zmx):
    meta = _converter(simple_zmx).build_dict_meta()["metaData"]
    assert meta["entrancePupilPosition"] == pytest.approx(0.1)
    assert meta["entrancePupilDiameter"] == pytest.approx(0.05)
    assert meta["apertureType"] == "EPD"


def _penp(z, radius):
    return {
        "type": "RefractiveInterface",
        "name": "PENP",
        "surface": {"type": "Plane"},
        "obscuration": {"type": "ClearCircle", "x": 0.0, "y": 0.0, "radius": pytest.approx(radius)},
        "coordSys": {"x": 0.0, "y": 0.0, "z": pytest.approx(z), "rotX": 0.0, "rotY": 0.0, "rotZ": 0.0},
    }


def _without_media(d):
    return {k: v for k, v in d.items() if k not in ("inMedium", "outMedium")}


def test_penp_is_plane_at_entrance_pupil(simple_zmx):
    opsy = _converter(simple_zmx).build_dict_opsy()["opticalSystem"]
    penp = opsy["stopSurface"]
    assert _without_media(penp) == _penp(z=0.1, radius=0.025)
    assert penp["inMedium"].anchor_name == penp["outMedium"].anchor_name == "AIR"
    assert opsy["pupilSize"] == pytest.approx(0.05)
    assert opsy["items"][0] == penp


def test_penp_float_by_stop(tmp_path):
    conv = _converter(_write(tmp_path, "FLOA", SINGLET), stop=3)
    assert _without_media(conv.build_dict_stop()) == _penp(z=23.0 / 0.785 / 1000, radius=10 / 0.785 / 1000)
    assert conv.pupil_size() == pytest.approx(2 * 10 / 0.785 / 1000)


def test_penp_falls_back_to_enpp_surface(tmp_path, caplog):
    path = _write(tmp_path, "OBNA 0.1 0", SINGLET)
    conv = ZMX2YAML(zmx_file_name=path, wanted_surf_list=[3], enpp=3)
    with caplog.at_level(logging.WARNING):
        penp = conv.build_dict_stop()
    assert penp["name"] == "PENP"
    stop = next(conv.build_dict_optc(3))
    assert penp["obscuration"] == stop["obscuration"]
    assert penp["coordSys"] == stop["coordSys"]
    assert "Using surface 3 as the entrance pupil" in caplog.text


def test_penp_without_entrance_pupil_or_enpp(tmp_path):
    conv = ZMX2YAML(zmx_file_name=_write(tmp_path, "OBNA 0.1 0", SINGLET), wanted_surf_list=[3])
    with pytest.raises(ValueError, match="pass enpp="):
        conv.build_dict_stop()
