#!/usr/bin/env python
"""Command-line wrapper that converts a Zemax .zmx lens file into a Batoid YAML description."""

import argparse
import logging
import sys
from pathlib import Path

from zmx2yaml import ZMX2YAML

logger = logging.getLogger(__name__)
formatter = logging.Formatter("%(asctime)s - %(name)s - L%(lineno)s - %(levelname)s - %(message)s")
console_handler = logging.StreamHandler(sys.stdout)
console_handler.setFormatter(formatter)
logger.addHandler(console_handler)
logger.setLevel("INFO")

SUPPORTED_TYPES = ["zmx"]


def build_parser() -> argparse.ArgumentParser:
    """Return the argument parser for this script."""
    description = """
    Create a Batoid-compatible YAML file from a Zemax OpticStudio lens file (.zmx).

    Examples
    --------
    python scripts/YAML_from_ZMX.py design.zmx 7 8 9 11 design.yaml
    """
    parser = argparse.ArgumentParser(
        description=description, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("zmx_file_name", type=str, help="Path of the input .zmx file.")
    parser.add_argument(
        "wanted_surf_list",
        nargs="+",
        help="Surface numbers to model (without the image surface), space-separated.",
    )
    parser.add_argument("yaml_file_name", type=str, help="Path of the output YAML file.")
    parser.add_argument(
        "--enpp",
        type=int,
        default=None,
        help="Fallback surface used as the entrance pupil when the paraxial one cannot be computed.",
    )
    return parser


def main(argv=None):
    """Parse the command line and write the YAML file."""
    args = build_parser().parse_args(argv)
    logger.info(f"{args = }")

    file_ext = Path(args.zmx_file_name).suffix.lower().lstrip(".")
    if file_ext not in SUPPORTED_TYPES:
        raise OSError(f"File type of {file_ext} is not supported. Must be one of: {SUPPORTED_TYPES}.")

    wanted_surf_list = parse_intable_list(args.wanted_surf_list)

    ZMX2YAML(zmx_file_name=args.zmx_file_name, wanted_surf_list=wanted_surf_list, enpp=args.enpp).write_yaml(
        args.yaml_file_name
    )

    logger.info(f"File created: {args.yaml_file_name}")


def parse_intable_list(values):
    """
    Convert a list of values to a list of integers.

    Parameters
    ----------
    values : list of str or int
        List of values to be converted to integers.

    Returns
    -------
    list of int
        List of integers converted from the input values.

    Raises
    ------
    ValueError
        If any value in the list cannot be converted to an integer.
    """
    result = []
    for v in values:
        try:
            result.append(int(v))
        except ValueError as err:
            raise ValueError(f"Value '{v}' is not an integer or a string representing an integer.") from err
    return result


if __name__ == "__main__":
    main()
