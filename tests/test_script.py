"""Tests for the scripts/YAML_from_ZMX.py command-line wrapper."""

import importlib.util
import pathlib

import pytest
import yaml

SCRIPT = pathlib.Path(__file__).parents[1] / "scripts" / "YAML_from_ZMX.py"


@pytest.fixture(scope="module")
def script():
    spec = importlib.util.spec_from_file_location("yaml_from_zmx", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_parse_intable_list(script):
    assert script.parse_intable_list(["1", 2, "03"]) == [1, 2, 3]
    with pytest.raises(ValueError, match="not an integer"):
        script.parse_intable_list(["1", "a"])


def test_rejects_unsupported_extension(script, tmp_path):
    with pytest.raises(OSError, match="not supported"):
        script.main([str(tmp_path / "design.txt"), "3", str(tmp_path / "out.yaml"), "--enpp", "2"])


def test_main_writes_yaml(script, simple_zmx, tmp_path):
    out = tmp_path / "out.yaml"
    script.main([str(simple_zmx), "3", "4", "6", str(out), "--enpp", "2"])
    data = yaml.safe_load(out.read_text(encoding="utf-8"))
    assert [i["name"] for i in data["opticalSystem"]["items"]][-1] == "420 x 180mm Detector"
