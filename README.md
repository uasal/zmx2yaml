# zmx2yaml
Methods for parsing Zemax OpticStudio lens files (`.zmx`) and creating generalized optical descriptions as YAML files.
The YAML files are formatted to be compatible with the [Batoid Package](https://github.com/jmeyers314/batoid).

## Installation

From PyPI:

```bash
pip install zmx2yaml
```

From a clone of this repository (editable, with development tools):

```bash
pip install -e '.[dev]'
```

Batoid is optional. When it is installed (`pip install 'zmx2yaml[batoid]'`), media are created as Batoid
objects; otherwise lightweight local stand-ins with the same YAML output are used.

## Usage

```python
from zmx2yaml import ZMX2YAML

# Model surfaces 7, 8, 9 and 11.
ZMX2YAML("design.zmx", wanted_surf_list=[7, 8, 9, 11]).write_yaml("design.yaml")
```

The entrance pupil is computed paraxially (as Zemax does, ignoring coordinate breaks) and written as a
plane named `PENP`, in air, with a clear circular aperture of the entrance pupil diameter, at the entrance
pupil position measured from surface 1. It is both the `stopSurface` and the first of the `items`, and
`pupilSize` is its diameter. When it cannot be computed (object-space NA or cone angle aperture types,
telecentric object space), pass `enpp=<surface>` to use that surface, renamed `PENP`, instead.

The same conversion is available from the command line:

```bash
python scripts/YAML_from_ZMX.py design.zmx 7 8 9 11 design.yaml
```

The parser can also be used on its own:

```python
from zmx2yaml import parse_zmx

osys = parse_zmx("design.zmx")
print(osys.stop_index, osys.get_surface(7).global_coords().translation)
```

## Development

Run the tests with `python -m pytest`. Build and check the distributions with:

```bash
python -m build
twine check dist/*
```

The package version comes from git tags through `setuptools_scm`, so tag a release (for example `v0.2.0`)
before building a distribution for PyPI.

Glass catalogs in `src/zmx2yaml/AGF_files` are derived from [zemaxglass](https://github.com/nzhagen/zemaxglass)
(MIT License, see `src/zmx2yaml/AGF_files/NOTICE`). `scripts/make_glass_database.py` regenerates
`src/zmx2yaml/glass_database.py` from them.
