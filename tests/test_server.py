"""The server version with the per-visitor limit raised, for the HTTP test suites.

Every test request comes from one address, so the normal limit (20 rooms a
minute) would stop the suites part way. Nothing else changes.

    Q21_DB_PATH=/tmp/q21-test.db gunicorn --chdir tests test_server:app --workers 2 --threads 4 -b 127.0.0.1:5055
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app as game  # noqa: E402

game.MAX_TRIES_PER_MINUTE = 100000
app = game.app
