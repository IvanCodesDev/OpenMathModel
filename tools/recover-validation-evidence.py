"""Preview/register a traceable checks snapshot; no experiment or model execution."""

import argparse
import json

from omm_api.blobstore import LocalContentStore
from omm_api.config import Settings
from omm_api.db import Database
from omm_api.evidence_recovery import recover_validation_evidence


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", required=True)
    parser.add_argument("--source-output", required=True)
    parser.add_argument("--actor", default="local-maintenance")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    cfg = Settings()
    db = Database(cfg.database_url)
    try:
        with db.session_factory() as session:
            result = recover_validation_evidence(
                session,
                LocalContentStore(cfg.artifacts_dir),
                args.run,
                args.source_output,
                actor=args.actor,
                apply=args.apply,
            )
            if args.apply:
                session.commit()
            print(json.dumps(result, ensure_ascii=False, indent=2))
    finally:
        db.dispose()


if __name__ == "__main__":
    main()
