"""`python -m micromcp secret` prints a fresh secret for `secret=`."""

import sys

from .tasks import _cli

raise SystemExit(_cli(sys.argv[1:]))
