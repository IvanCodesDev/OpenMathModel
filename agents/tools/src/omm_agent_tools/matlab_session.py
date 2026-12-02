"""A local MATLAB batch process shared only by trials in one workspace and step."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from pathlib import Path

from .runners import CompletedRun, clip_output, run_process_tree

_WARM_SEAT = threading.BoundedSemaphore(1)
# The control directory is private to this process. Publish request and response
# atomically so neither interpreter reads a partially written Unicode script.
_DRIVER = """
function omm_trial_loop
control = fileparts(mfilename('fullpath'));
original_path = path;
original_warning = warning;
idle = tic;
request = fullfile(control,'request.json');
while toc(idle) < 30
    if ~isfile(request), pause(0.05); continue; end
    data = jsondecode(fileread(request)); delete(request);
    try
        cd(control); path(original_path); warning(original_warning);
        close all force; fclose('all'); rng('default');
        evalin('base','clearvars; clear global; clear functions');
        out = evalc('evalin(''base'',data.statement)');
        result = struct('code',0,'stdout',out,'stderr','');
    catch problem
        detail = getReport(problem,'extended','hyperlinks','off');
        result = struct('code',1,'stdout','','stderr',detail);
    end
    cd(control);
    if data.limit >= 0
        result.stdout = result.stdout(1:min(end,data.limit));
        result.stderr = result.stderr(1:min(end,data.limit));
    end
    pending = fullfile(control,'response.tmp');
    fid = fopen(pending,'w','n','UTF-8');
    fprintf(fid,'%s',jsonencode(result)); fclose(fid);
    movefile(pending,fullfile(control,'response.json'));
    idle = tic;
end
end
"""


def run_cold(command, cwd, env, timeout, should_stop, output_limit, process_limits):
    # A license seat is shared by all local lanes in this worker. An idle warm
    # session releases it automatically; cancellation remains effective in the queue.
    deadline = None if timeout is None else time.monotonic() + timeout
    while True:
        if should_stop and should_stop():
            return CompletedRun(None, "", "", False, stopped=True)
        remaining = None if deadline is None else deadline - time.monotonic()
        if remaining is not None and remaining <= 0:
            return CompletedRun(None, "", "", True)
        if _WARM_SEAT.acquire(timeout=min(0.1, remaining) if remaining is not None else 0.1):
            break
    try:
        return run_process_tree(
            command,
            cwd=str(cwd),
            env=env,
            timeout_s=remaining,
            should_stop=should_stop,
            output_limit=output_limit,
            process_limits=process_limits,
        )
    finally:
        _WARM_SEAT.release()


class MatlabTrialSession:
    def __init__(self, command, env):
        self.stop = threading.Event()
        self.done = threading.Event()
        self.failure = ""
        self.files = tempfile.TemporaryDirectory(prefix="omm-matlab-")
        self.control = Path(self.files.name)
        (self.control / "omm_trial_loop.m").write_text(_DRIVER, encoding="utf-8")
        # Retain the same executable and platform flags as the licensed cold run.
        launch = [
            *command[: command.index("-sd")],
            "-sd",
            self.files.name,
            "-batch",
            "omm_trial_loop",
        ]
        self.thread = threading.Thread(target=self._serve, args=(launch, env), daemon=True)
        self.thread.start()

    @classmethod
    def open(cls, command, env):
        if not _WARM_SEAT.acquire(blocking=False):
            return None
        try:
            return cls(command, env)
        except BaseException:
            _WARM_SEAT.release()
            raise

    def _serve(self, command, env):
        try:
            result = run_process_tree(
                command,
                cwd=self.files.name,
                env=env,
                timeout_s=None,
                should_stop=self.stop.is_set,
                output_limit=2048,
            )
            self.failure = result.stderr or result.stdout
        except OSError as exc:
            self.failure = str(exc)
        finally:
            self.done.set()
            _WARM_SEAT.release()

    def close(self):
        self.stop.set()
        self.thread.join()
        self.files.cleanup()

    def execute(self, statement, timeout, should_stop, limit):
        deadline = None if timeout is None else time.monotonic() + timeout
        request = self.control / "request.tmp"
        request.write_text(
            json.dumps({"statement": statement, "limit": -1 if limit is None else limit}),
            encoding="utf-8",
        )
        os.replace(request, self.control / "request.json")
        response = self.control / "response.json"
        while not response.is_file():
            if should_stop and should_stop():
                self.close()
                return CompletedRun(None, "", "", False, stopped=True)
            if deadline is not None and time.monotonic() >= deadline:
                self.close()
                return CompletedRun(None, "", "", True)
            if self.done.wait(0.05) and not response.is_file():
                return CompletedRun(1, "", self.failure or "MATLAB 会话已退出", False)
        payload = json.loads(response.read_text("utf-8"))
        response.unlink()
        return CompletedRun(
            payload["code"],
            clip_output(payload["stdout"], limit),
            clip_output(payload["stderr"], limit),
            False,
        )
