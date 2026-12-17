"""Shared test settings, loaded by pytest before any test module.

All test modules share one SQLAlchemy engine (database.py reads DATABASE_URL
at import), and test_finance reloads database.py once. Setting the URL here,
before anything imports it, keeps every module on the same throwaway SQLite
file whatever order the files are collected in.
"""
import os
import tempfile

_TMP = tempfile.mkdtemp(prefix="site-tests-")
os.environ.setdefault("DATABASE_URL", f"sqlite:///{os.path.join(_TMP, 'test.db')}")
os.environ.setdefault("STATEMENTS_DIR", os.path.join(_TMP, "statements"))
