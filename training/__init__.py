"""Training package for the 2-D compressor cascade scaling-law study.

Design goals
------------
* One shared data interface for the three candidate model families
  (PCA+MLP / U-Net / FNO).
* Raw ``.dat`` files are read-only.  Every derived artifact carries a
  version/snapshot identifier and is reproducible from the raw data.
* No implicit physics: the file schema is detected (or explicitly
  configured) and every assumption is recorded in the data audit and in the
  run directory.

This package is importable as ``python -m training.cli ...`` once the
repository root is on ``sys.path`` (it is, when running from the repo root).
"""

from __future__ import annotations

__version__ = "0.1.0"
TRAINING_PACKAGE_VERSION = __version__

__all__ = ["__version__", "TRAINING_PACKAGE_VERSION"]
