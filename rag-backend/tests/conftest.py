"""Shared test setup.

Loaded before any test module is imported. The app creates its settings and its ChromaDB
folder at import time, so this points them at a throwaway directory. Without it, running
the tests would create a real ./chroma_db folder in your project.
"""
import os
import tempfile

_TMP = tempfile.mkdtemp(prefix="rag-tests-")
os.environ["CHROMA_DIR"] = os.path.join(_TMP, "chroma_db")
os.environ["GEMINI_API_KEY"] = "test-key-not-real"
os.environ["GATEWAY_URL"] = ""
os.environ["GATEWAY_API_KEY"] = ""
os.environ["ANONYMIZED_TELEMETRY"] = "False"
