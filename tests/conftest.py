import pathlib

import pytest

TEST_DATA_DIR = pathlib.Path(__file__).parent / "test_data"


@pytest.fixture
def simple_zmx() -> pathlib.Path:
    """Path to a small synthetic ZMX design (mm units, lens + fold mirror + detector)."""
    return TEST_DATA_DIR / "simple_system.zmx"
