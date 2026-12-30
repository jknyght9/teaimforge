# SPDX-License-Identifier: Apache-2.0
"""Allow ``python -m pressroom``."""

import sys

from pressroom.cli import main

sys.exit(main())
