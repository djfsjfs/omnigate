from __future__ import annotations

import os
import tempfile

# Ensure consistent isolated test DB and default auth flag regardless of pytest module collection order
if "OMNIGATE_DATABASE_URL" not in os.environ:
    _tmp_db = os.path.join(tempfile.gettempdir(), "omnigate_test_suite.db")
    if os.path.exists(_tmp_db):
        os.remove(_tmp_db)
    os.environ["OMNIGATE_DATABASE_URL"] = f"sqlite+aiosqlite:///{_tmp_db.replace(os.sep, '/')}"

os.environ.setdefault("OMNIGATE_ADMIN_AUTH_ENABLED", "false")
