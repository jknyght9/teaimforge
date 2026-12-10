# SPDX-License-Identifier: Apache-2.0
"""Allow ``python -m __TEAM__``."""

import sys

from __TEAM__.cli import main

sys.exit(main())
