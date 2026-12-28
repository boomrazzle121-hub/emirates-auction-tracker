#!/usr/bin/env python3
"""Run the tracker CLI from any working directory.

Scheduled automations often start outside the repository, where
`python -m ea_tracker` cannot find the package. This wrapper adds the
repository root to sys.path and forwards all arguments to the normal CLI:

    python C:\\path\\to\\emirates-auction-tracker\\scripts\\ea.py doctor --repo owner/repo
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ea_tracker.cli import main  # noqa: E402

raise SystemExit(main())
