"""Small DB-API compatibility layer for ROS: SQLite locally, Supabase Postgres in cloud."""
from __future__ import annotations
import os
import re
from contextlib import AbstractContextManager

try:
    import streamlit as st
except ImportError:
    st = None

try:
    import psycopg2
    from psycopg2 import IntegrityError as PostgresIntegrityError
except ImportError:  # Local SQLite use does not require psycopg2 at import time.
    psycopg2 = None
    PostgresIntegrityError = Exception

import sqlite3 as _sqlite3
IntegrityError = (_sqlite3.IntegrityError, PostgresIntegrityError)


def database_url() -> str:
    value = os.getenv("SUPABASE_DB_URL", "").strip()
    if not value:
        try:
            value = str(st.secrets.get("SUPABASE_DB_URL", "")).strip()
        except Exception:
            value = ""
    return value


def cloud_enabled() -> bool:
    mode = os.getenv("ROS_STORAGE_BACKEND", "").strip().lower()
    if not mode and st is not None:
        try:
            mode = str(st.secrets.get("ROS_STORAGE_BACKEND", "")).strip().lower()
        except Exception:
            pass
    return mode == "supabase" or bool(database_url())


def _sql(sql: str) -> str:
    statement = sql.strip()
    if statement.upper().startswith("PRAGMA "):
        return "SELECT 1 WHERE FALSE"
    ignore_insert = bool(re.search(r"\bINSERT\s+OR\s+IGNORE\s+INTO\b", statement, flags=re.I))
    statement = re.sub(r"\bINSERT\s+OR\s+IGNORE\s+INTO\b", "INSERT INTO", statement, flags=re.I)
    if ignore_insert and "ON CONFLICT" not in statement.upper():
        statement += " ON CONFLICT DO NOTHING"
    # SQLite conveniences used by the original UI, translated to PostgreSQL.
    statement = re.sub(r"\bGROUP_CONCAT\(([^,()]+),\s*'([^']*)'\)", r"string_agg(\1, '\2')", statement, flags=re.I)
    statement = re.sub(r"\bAS\s+'([^']+)'", r'AS "\1"', statement, flags=re.I)
    return statement.replace("?", "%s")


class Cursor:
    def __init__(self, raw):
        self.raw = raw
        self._lastrowid = None

    def execute(self, sql, params=None):
        statement = _sql(sql)
        if re.match(r"\s*INSERT\s+INTO\s+questions\b", statement, flags=re.I) and "RETURNING" not in statement.upper():
            statement += " RETURNING id"
            self.raw.execute(statement, params or ())
            row = self.raw.fetchone()
            self._lastrowid = row[0] if row else None
        else:
            self.raw.execute(statement, params or ())
            self._lastrowid = None
        return self

    def executemany(self, sql, seq):
        self.raw.executemany(_sql(sql), seq)
        return self

    @property
    def lastrowid(self):
        return self._lastrowid

    @property
    def description(self): return self.raw.description
    @property
    def rowcount(self): return self.raw.rowcount
    def fetchone(self): return self.raw.fetchone()
    def fetchall(self): return self.raw.fetchall()
    def fetchmany(self, size=None): return self.raw.fetchmany(size) if size else self.raw.fetchmany()
    def close(self): return self.raw.close()


def read_df(connection, sql: str, params=()):
    """Execute a parameterized query and return a pandas DataFrame.

    Avoids pandas' SQLite-only DB-API fallback for the PostgreSQL compatibility
    connection while retaining the same call pattern used by the local app.
    """
    import pandas as pd
    cursor = connection.cursor()
    cursor.execute(sql, params)
    rows = cursor.fetchall()
    columns = [item[0] for item in (cursor.description or [])]
    return pd.DataFrame.from_records(rows, columns=columns)


class Connection(AbstractContextManager):
    def __init__(self, raw): self.raw = raw
    def cursor(self): return Cursor(self.raw.cursor())
    def execute(self, sql, params=None): return self.cursor().execute(sql, params)
    def executemany(self, sql, rows): return self.cursor().executemany(sql, rows)
    def executescript(self, script):
        # Cloud schema is provisioned explicitly in Supabase; don't replay SQLite DDL.
        return None
    def commit(self): return self.raw.commit()
    def rollback(self): return self.raw.rollback()
    def close(self): return self.raw.close()
    def __enter__(self): return self
    def __exit__(self, exc_type, exc, tb):
        try:
            self.raw.rollback() if exc_type else self.raw.commit()
        finally:
            self.raw.close()
        return False


def connect():
    url = database_url()
    if not url:
        raise RuntimeError("SUPABASE_DB_URL is not configured. Add it to Streamlit secrets.")
    if psycopg2 is None:
        raise RuntimeError("psycopg2 is missing. Install requirements.txt.")
    if "sslmode=" not in url:
        url += ("&" if "?" in url else "?") + "sslmode=require"
    return Connection(psycopg2.connect(url, connect_timeout=15))
