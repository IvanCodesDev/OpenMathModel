"""Exercise the local licensed interpreter, independent cold replay and MATLAB trials."""

import argparse
import hashlib
import json
import os
import tempfile
import zipfile
from pathlib import Path

from omm_agent_tools.registry import ToolCallContext
from omm_agent_tools.runners import MATLAB_SPEC, SubprocessRunner, probe_language
from omm_agent_tools.workspace import TaskWorkspace
from omm_api.device_script import execute_local_task, prepare_local_task, replay_local_result

SAMPLE = r"""assert(~exist('previous_trial','var'));
previous_trial = true;
total = sum(readmatrix('values.csv'));
fid = fopen('answer.txt','wb'); assert(fid >= 0);
fprintf(fid,'%d',total); fclose(fid);
fprintf('OMM_METRICS_JSON: %s\n',jsonencode(struct('total',total)));
"""


def verify(directory: Path) -> dict:
    probe = probe_language(MATLAB_SPEC, use_cache=False)
    if not probe.available:
        raise ValueError(probe.detail)
    manifest = directory / "task.json"
    result = directory / "result.zip"
    (directory / "sample.m").write_text(SAMPLE, encoding="utf-8")
    (directory / "values.csv").write_bytes(b"17\n25\n")
    prepare_local_task(manifest, "sample.m", ["values.csv"], ["answer.txt"], timeout_seconds=180)
    execute_local_task(manifest, result)
    first, repeated = replay_local_result(manifest, result)
    with zipfile.ZipFile(result) as archive:
        if archive.read("answer.txt") != b"42":
            raise ValueError("MATLAB returned an unexpected sum")

    workspace = TaskWorkspace(directory, "warm")
    workspace.write_bytes("values.csv", b"17\n25\n")
    runner = SubprocessRunner(MATLAB_SPEC, workspace, timeout_s=180)
    context = ToolCallContext(workspace.run_id, "experiment", "code_run")
    first_session = None
    try:
        for warm in (True, True, False):
            trial = runner.run(SAMPLE, context, warm=warm)
            if not trial.ok or workspace.read_bytes("answer.txt") != b"42":
                raise ValueError(trial.error or "MATLAB trial returned an unexpected sum")
            session = runner._warm_session
            if warm:
                if session is None or session.done.is_set():
                    raise ValueError("MATLAB did not keep a live trial session")
                if first_session is not None and session is not first_session:
                    raise ValueError("The two MATLAB trials used different batch sessions")
                first_session = session
            elif session is not None or not first_session.done.is_set():
                raise ValueError("Independent replay did not close the trial session")
    finally:
        runner.close()
    return {
        "runtime": probe.version,
        "cold_output_sha256": first.outputs[0].sha256,
        "replay_output_sha256": repeated.outputs[0].sha256,
        "expected_sha256": hashlib.sha256(b"42").hexdigest(),
        "warm_trials": 2,
        "independent_cold_trial": True,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--executable", help="Path to the locally activated MATLAB executable")
    args = parser.parse_args()
    os.environ["OMM_LOCAL_MATLAB"] = "1"
    if args.executable:
        os.environ["OMM_MATLAB_EXECUTABLE"] = args.executable
    try:
        with tempfile.TemporaryDirectory(prefix="omm-matlab-acceptance-") as scratch:
            print(json.dumps(verify(Path(scratch)), ensure_ascii=False))
    except (ValueError, OSError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
