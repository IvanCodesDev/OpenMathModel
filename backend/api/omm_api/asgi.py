"""Single-process debugging entry point for uvicorn omm_api.asgi:app."""

from .main import create_app

# Preserve the single-process entry point used by existing installs and hot reload.
app = create_app(default_execution_mode="inline")
