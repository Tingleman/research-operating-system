"""Supabase Storage helpers for ROS PDFs. Bucket must remain private."""
from __future__ import annotations
import os
from pathlib import Path
import streamlit as st

BUCKET = "ros-files"


def _client():
    url = os.getenv("SUPABASE_URL", "").strip()
    key = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    try:
        url = url or str(st.secrets.get("SUPABASE_URL", "")).strip()
        key = key or str(st.secrets.get("SUPABASE_SERVICE_ROLE_KEY", "")).strip()
    except Exception:
        pass
    if not url or not key:
        raise RuntimeError("SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY must be set in Streamlit secrets.")
    from supabase import create_client
    return create_client(url, key)


def upload_pdf(path: str, data: bytes, content_type: str = "application/pdf"):
    if not data.startswith(b"%PDF-"):
        raise ValueError("The uploaded file is not a valid PDF.")
    client = _client()
    client.storage.from_(BUCKET).upload(path, data, {"content-type": content_type, "upsert": "true"})
    return path


def download_pdf(path: str) -> bytes:
    return _client().storage.from_(BUCKET).download(path)


def list_pdfs(prefix: str = "papers"):
    return _client().storage.from_(BUCKET).list(prefix)


def cache_papers(cache_dir: Path) -> Path:
    """Download bucket papers to an ephemeral cache for existing PDF/AI readers."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    client = _client()
    items = client.storage.from_(BUCKET).list("papers")
    for item in items:
        name = item.get("name", "") if isinstance(item, dict) else ""
        if not name.lower().endswith(".pdf"):
            continue
        target = cache_dir / Path(name).name
        if not target.exists():
            target.write_bytes(client.storage.from_(BUCKET).download(f"papers/{name}"))
    return cache_dir
