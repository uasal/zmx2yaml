"""Unit tests for the ZMX2YAML converter."""

import numpy as np
import pytest
import yaml

from zmx2yaml import ZMX2YAML
from zmx2yaml.local_types import _BATOID_AVAILABLE, ConstMedium, SellmeierMedium
from zmx2yaml.zmx2yaml import _as_list, _as_rows, _surface_name

# Schott N-BK7 Sellmeier coefficients, ordered B1, B2, B3, C1, C2, C3
N_BK7 = [1.03961212, 0.231792344, 1.01046945, 0.00600069867, 0.0200179144, 103.560653]


@pytest.fixture
def converter(simple_zmx):
    return ZMX2YAML(zmx_file_name=simple_zmx, wanted_surf_list=[3, 4, 6], enpp=2)


def test_helpers():
    assert _as_list(None) == []
    assert _as_list(3) == [3]
    assert _as_list(np.array([[1, 2], [3, 4]])) == [1, 2, 3, 4]
    assert _as_rows(None) == []
    assert _as_rows(1.5) == [[1.5]]
    assert _as_rows([1, 2]) == [[1, 2]]
    assert _as_rows([[1, 2], [3, 4]]) == [[1, 2], [3, 4]]


def test_surface_name(simple_zmx, converter):
    assert _surface_name(converter.osys.get_surface(3)) == "Lens front"
    assert _surface_name(converter.osys.get_surface(8)) == "420 x 180mm Detector"
    assert _surface_name(converter.osys.get_surface(7)) == "7"


@pytest.mark.parametrize(
    "kwargs, message",
    [
        ({"wanted_surf_list": [3], "enpp": 2}, "No Prescription data file"),
        ({"zmx_file_name": "SIMPLE", "enpp": 2}, "No surface given"),
    ],
)
def test_missing_arguments(simple_zmx, kwargs, message):
    if kwargs.get("zmx_file_name") == "SIMPLE":
        kwargs["zmx_file_name"] = simple_zmx
    with pytest.raises(Exception, match=message):
        ZMX2YAML(**kwargs)


def test_init(converter):
    assert converter.conv_coef == 1000
    assert converter.enpp == 2
    assert converter.wanted_surf_list == ["3", "4", "6"]
    assert converter._fmiu("GLASSCA") == ["SCHOTT.AGF"]


def test_medium():
    const = ZMX2YAML.medium(1.5)
    sellmeier = ZMX2YAML.medium(N_BK7)
    if _BATOID_AVAILABLE:
        import batoid

        assert isinstance(const, batoid.ConstMedium)
        assert isinstance(sellmeier, batoid.SellmeierMedium)
    else:
        assert isinstance(const, ConstMedium)
        assert isinstance(sellmeier, SellmeierMedium)
    assert const.n == 1.5
    assert sellmeier.coefs == pytest.approx(N_BK7)
    with pytest.raises(ValueError):
        SellmeierMedium([1, 2, 3])


def test_find_sellmeier_coefs():
    assert ZMX2YAML.find_sellmeier_coefs("N-BK7", ["schott.agf"]) == pytest.approx(N_BK7)
    with pytest.raises(ValueError, match="not found"):
        ZMX2YAML.find_sellmeier_coefs("NOT-A-GLASS", ["schott.agf"])


def test_asphere_coefs_are_converted_to_meters(converter):
    coefs = converter.extract_asphere_coefs(converter.osys.get_surface(3))
    # PARM n is in mm^-(2n-1); in meters it scales by 1000^(2n-1)
    assert coefs == pytest.approx([0.0, 1.0e-6 * 1e9, -2.0e-10 * 1e15])


@pytest.mark.parametrize(
    "surf_idx, expected",
    [
        (2, {"type": "Plane"}),
        (4, {"type": "Sphere", "R": -0.1}),
    ],
)
def test_build_dict_surf_standard(converter, surf_idx, expected):
    assert converter.build_dict_surf(surf_idx) == pytest.approx(expected)


def test_build_dict_surf_asphere(converter):
    d = converter.build_dict_surf(3)
    assert d["type"] == "Asphere"
    assert d["R"] == pytest.approx(0.1)
    assert d["conic"] == -0.5
    assert d["imin"] == 1


def test_build_dict_surf_conic_kinds(converter):
    surf = converter.osys.get_surface(4)
    surf.CONI = -1
    assert converter.build_dict_surf(4) == pytest.approx({"type": "Paraboloid", "R": -0.1})
    surf.CONI = -2.5
    assert converter.build_dict_surf(4) == pytest.approx({"type": "Quadric", "R": -0.1, "conic": -2.5})


def test_build_dict_surf_unsupported_type(converter):
    converter.osys.get_surface(4).TYPE = "TOROIDAL"
    with pytest.raises(ValueError, match="not handled"):
        converter.build_dict_surf(4)


def test_build_dict_obsc(converter):
    assert converter.build_dict_obsc(2) == pytest.approx(
        {"type": "ClearAnnulus", "x": 0.0, "y": 0.0, "inner": 0.0, "outer": 0.025}
    )
    assert converter.build_dict_obsc(4) == pytest.approx(
        {"type": "ClearRectangle", "x": 0.001, "y": 0.002, "width": 0.02, "height": 0.01}
    )
    assert converter.build_dict_obsc(6) == pytest.approx(
        {"type": "ClearEllipse", "x": 0.0, "y": 0.0, "semi_major": 0.015, "semi_minor": 0.01}
    )
    assert converter.build_dict_obsc(8) == pytest.approx(
        {"type": "ClearCircle", "x": 0.0, "y": 0.0, "radius": 0.005}
    )


def test_build_dict_crds(converter):
    crds = converter.build_dict_crds(8)
    assert crds == pytest.approx(
        {"x": 0.0, "y": 0.05, "z": 0.135, "rotX": np.pi / 2, "rotY": 0.0, "rotZ": 0.0}, abs=1e-9
    )


def test_build_dict_optc_mirror(converter):
    d = next(converter.build_dict_optc(6))
    assert d["type"] == "Mirror"
    assert d["name"] == "Fold mirror"
    assert "inMedium" not in d
    assert d["coordSys"]["rotX"] == pytest.approx(np.pi / 4)


def test_build_dict_optc_lens(converter):
    d = next(converter.build_dict_optc(3))
    assert d["type"] == "RefractiveInterface"
    assert d["outMedium"].anchor_name == "N-BK7"


def test_build_dict_opsy(converter):
    opsy = converter.build_dict_opsy()["opticalSystem"]
    assert opsy["type"] == "CompoundOptic"
    assert opsy["backDist"] == pytest.approx(-0.1)
    assert opsy["pupilSize"] == pytest.approx(0.05)
    assert opsy["stopSurface"]["name"] == "PENP"
    names = [item["name"] for item in opsy["items"]]
    assert names == ["PENP", "Lens front", "Lens back", "Fold mirror", "420 x 180mm Detector"]
    assert opsy["items"][0] == opsy["stopSurface"]
    front, back = opsy["items"][1], opsy["items"][2]
    # The exit face of a lens swaps media and reuses the entrance face's aperture
    assert back["inMedium"] is front["outMedium"]
    assert back["outMedium"] is front["inMedium"]
    assert back["obscuration"] == front["obscuration"]
    assert opsy["items"][-1]["type"] == "Detector"


def test_build_dict_meta(converter):
    meta = converter.build_dict_meta()["metaData"]
    assert meta["file"] == "simple_system.zmx"
    assert meta["glassCatalogs"] == ["schott.agf"]
    assert meta["wavelengths"] == [0.55, 0.65]
    assert meta["wavelengthWeights"] == [1.0, 0.5]
    assert meta["fields"] == [[0.0, 0.0], [0.0, 1.5]]
    assert meta["fieldWeights"] == [1.0, 0.5]
    assert meta["isAfocal"] is False
    assert meta["stopSurface"]["name"] == "Aperture stop"


def test_write_yaml(converter, tmp_path):
    out = tmp_path / "system.yaml"
    converter.write_yaml(str(out))
    text = out.read_text(encoding="utf-8")

    # Auto-generated anchor ids are replaced with readable medium names
    assert "&AIR" in text
    assert "&N-BK7" in text
    assert "&id" not in text and "*id" not in text

    data = yaml.safe_load(text)
    assert set(data) == {"opticalSystem", "metaData"}
    items = data["opticalSystem"]["items"]
    assert len(items) == 5
    assert items[0]["name"] == "PENP"
    glass = items[1]["outMedium"]
    assert glass["type"] == "SellmeierMedium"
    assert [glass[k] for k in ("B1", "B2", "B3", "C1", "C2", "C3")] == pytest.approx(N_BK7)
    assert items[2]["inMedium"] == glass
    assert data["opticalSystem"]["inMedium"] == {"type": "ConstMedium", "n": 1.0}
    assert items[-1]["coordSys"]["y"] == pytest.approx(0.05)


def test_wavelength_defaults_to_primary(converter):
    assert converter.wavelength == pytest.approx(0.55)
    meta = converter.build_dict_meta()["metaData"]
    assert meta["referenceWavelength"] == pytest.approx(0.55)
    assert meta["referenceWavelengthNumber"] == 1


def test_wavelength_follows_pwav(simple_zmx):
    conv = ZMX2YAML(zmx_file_name=simple_zmx, wanted_surf_list=[3], enpp=2)
    conv.osys.PWAV = 2
    assert conv.wavelength == pytest.approx(0.65)
    assert conv.wavelength_number == 2
    conv.osys.PWAV = 9
    with pytest.raises(ValueError, match="Primary wavelength 9"):
        _ = conv.wavelength


def test_wavelength_override(simple_zmx):
    conv = ZMX2YAML(zmx_file_name=simple_zmx, wanted_surf_list=[3], enpp=2, wavelength=0.8)
    assert conv.wavelength == pytest.approx(0.8)
    # An explicit wavelength has no number in the file, so it is left out of the metadata
    assert conv.wavelength_number is None
    assert "referenceWavelengthNumber" not in conv.build_dict_meta()["metaData"]


ZERNIKE_PHASE_ZMX = """UNIT MM X W X CM MR CPMM
PWAV 2
WAVM 1 0.5 1
WAVM 2 0.6328 1
SURF 0
  DISZ INFINITY
SURF 1
  TYPE SZERNPHA
  CURV 0.0 0 0 0 0 ""
  DISZ 0
  XDAT 1 3 0 0 0 0 0 0 0
  XDAT 2 10 0 0 0 0 0 0 0
  XDAT 3 0.5 0 0 0 0 0 0 0
  XDAT 4 -0.25 0 0 0 0 0 0 0
  XDAT 5 2 0 0 0 0 0 0 0
SURF 2
  TYPE STANDARD
  DISZ 0
"""


@pytest.mark.parametrize("wavelength, expected_um", [(None, 0.6328), (1.0, 1.0)])
def test_zernike_phase_uses_reference_wavelength(tmp_path, wavelength, expected_um):
    zmx = tmp_path / "phase.zmx"
    zmx.write_text(ZERNIKE_PHASE_ZMX, encoding="utf-8")
    conv = ZMX2YAML(zmx_file_name=zmx, wanted_surf_list=[1], enpp=1, wavelength=wavelength)
    d = conv.build_dict_surf(1)
    assert d["type"] == "Sum"
    plane, zernike = d["items"]
    assert plane["type"] == "Plane"
    assert zernike["R_outer"] == pytest.approx(0.01)
    # Coefficients are in waves: multiply by the wavelength in meters (Noll index 0 padded)
    lam = expected_um * 1e-6
    assert zernike["coef"] == pytest.approx([0.0, 0.5 * lam, -0.25 * lam, 2 * lam])


BINARY2_ZMX = """UNIT MM X W X CM MR CPMM
PWAV 1
WAVM 1 0.55 1
SURF 0
  DISZ INFINITY
SURF 1
  COMM Grating
  TYPE BINARY_2
  CURV 0.01 0 0 0 0 ""
  PARM 0 2
  PARM 1 0
  PARM 2 1.0E-6
  DISZ 0
  DIAM 10 1 0 0 1 ""
  XDAT 1 2 0 0 0 0 0 0 0
  XDAT 2 10 0 0 0 0 0 0 0
  XDAT 3 100 0 0 0 0 0 0 0
  XDAT 4 -5 0 0 0 0 0 0 0
SURF 2
  TYPE STANDARD
  DISZ 0
"""


def test_binary2_surface(tmp_path):
    zmx = tmp_path / "binary2.zmx"
    zmx.write_text(BINARY2_ZMX, encoding="utf-8")
    conv = ZMX2YAML(zmx_file_name=zmx, wanted_surf_list=[1], enpp=1)

    surf = conv.build_dict_surf(1)
    assert surf["type"] == "Asphere"
    assert surf["R"] == pytest.approx(0.1)
    assert surf["coefs"] == pytest.approx([0.0, 1.0e-6 * 1e9])

    # order 2, normalization radius 10 mm = 0.01 m
    assert conv.extract_diffraction_coefs(conv.osys.get_surface(1)) == pytest.approx(
        [100 * 2 / 0.01**2, -5 * 2 / 0.01**4]
    )

    items = list(conv.build_dict_optc(1))
    assert [i["type"] for i in items] == ["RefractiveInterface", "OPDScreen"]
    assert items[1]["name"] == "diffraction_Grating"
