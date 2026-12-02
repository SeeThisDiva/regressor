"""Allow `python -m regressor` execution."""

import sys

from regressor.cli import main

if __name__ == "__main__":
    sys.exit(main())
