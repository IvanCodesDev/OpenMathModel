"""Run the API's database-backed workflow scheduler in its own process."""

import logging
import os
import signal
import threading

from . import code_identity, engine_glue, model_catalog
from .blobstore import LocalContentStore
from .config import get_settings
from .db import Database
from .db_ready import ensure_database_ready
from .runner import RunnerThread


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    mode = os.environ.setdefault("OMM_AGENT_NODES", "real").strip().lower()
    if mode not in {"sim", "mixed", "real"}:
        raise SystemExit("OMM_AGENT_NODES must be sim, mixed or real")
    settings = get_settings()
    db = Database(settings.database_url, pool_size=settings.database_pool_size,
                  max_overflow=settings.database_max_overflow)
    stopped = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stopped.set())
    try:
        ensure_database_ready(db, settings)
        code_identity.snapshot_workflow_worker()
        model_catalog.set_current(model_catalog.ModelCatalog(settings))
        engine_glue.set_settings(settings)
        engine_glue.set_blobstore(LocalContentStore(settings.artifacts_dir))
        runner = RunnerThread(db, settings)
        runner.start()
        try:
            logging.getLogger(__name__).info("Workflow worker ready (nodes=%s)", mode)
            stopped.wait()
        finally:
            runner.stop(drain=True)
    finally:
        db.dispose()


if __name__ == "__main__":
    main()
