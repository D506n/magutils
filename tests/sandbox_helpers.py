"""Importable, controlled worker callbacks for Sandbox acceptance tests."""

import asyncio
import json
import multiprocessing
import os
import resource
import signal
import sys
import time
from pathlib import Path

from magutils.star.sandbox import Sandbox
from magutils.star.starlark import BaseCTX, Runner

_EVENT_PATH = None
_CONSTRUCTOR_LIMITS = None


def record(event):
    """Append a small observable event from this test's own worker."""
    if _EVENT_PATH is not None:
        with Path(_EVENT_PATH).open("a") as stream:
            row = {"event": event, "pid": os.getpid()}
            stream.write(json.dumps(row) + "\n")
    return os.getpid()


def probe():
    return {
        "pid": os.getpid(),
        "limits": list(resource.getrlimit(resource.RLIMIT_AS)),
        "constructor_limits": list(_CONSTRUCTOR_LIMITS),
    }


def hold(label, release_path, deadline=15):
    """Wait for a test-owned gate, with a finite worker-side deadline."""
    record(label)
    started = time.monotonic()
    while not Path(release_path).exists():
        if time.monotonic() - started > deadline:
            raise TimeoutError("Test gate was not released")
        time.sleep(0.01)
    return {"pid": os.getpid()}


def pause(seconds):
    record("active")
    time.sleep(seconds)
    return {"pid": os.getpid()}


def die():
    record("die")
    os._exit(43)


class DiagnosticContext(BaseCTX):
    def setup(self):
        super().setup()
        for name, callback in (
            ("probe", probe),
            ("hold", hold),
            ("pause", pause),
            ("die", die),
        ):
            self.mod.add_callable(name, callback)


class DiagnosticRunner(Runner):
    def __init__(
        self,
        size=5,
        wrapper=None,
        event_path=None,
        constructor_gate=None,
        replacement_gate=None,
        replacement_marker=None,
        fail_replacement=False,
        startup_failure=False,
    ):
        global _EVENT_PATH, _CONSTRUCTOR_LIMITS
        _EVENT_PATH = event_path
        _CONSTRUCTOR_LIMITS = resource.getrlimit(resource.RLIMIT_AS)
        record(f"init-{size}")
        if startup_failure:
            raise ValueError("Controlled startup failure")
        gate = constructor_gate
        if replacement_marker is not None:
            marker = Path(replacement_marker)
            if marker.exists():
                record("replacement")
                if fail_replacement:
                    raise ValueError("Controlled replacement failure")
                gate = replacement_gate
            else:
                marker.touch()
        if gate is not None:
            hold("starting", gate)
        super().__init__(
            size=size, wrapper=wrapper, ctx_factory=DiagnosticContext
        )


class OverrideRunner(DiagnosticRunner):
    @classmethod
    async def run(cls, script, data, wrapper=None, add_ctx=None, **kwargs):
        return await super().run(
            'return {"overridden": True}', data, wrapper, add_ctx, **kwargs
        )


async def memory_case(event_path):
    async with Sandbox(
        runner_cls=DiagnosticRunner,
        runner_kwargs={"event_path": event_path},
        workers=1,
        timeout=5,
    ) as box:
        first = await box.run("return probe()", {})
        assert first.success
        assert first.result["limits"] == [256 * 1024**2] * 2
        failed = await box.run('return "x" * (384 * 1024 * 1024)', {})
        assert not failed.success
        try:
            _ = failed.error
        except BaseException as exc:
            assert type(exc).__name__ in {"SandboxWorkerError", "MemoryError"}
            print(json.dumps({"memory_error": type(exc).__name__}), flush=True)
        following = await box.run('return {"ok": True}', {})
        assert following.success and following.result == {"ok": True}
    assert not multiprocessing.active_children()


async def native_timeout_case(event_path):
    async with Sandbox(
        runner_cls=DiagnosticRunner,
        runner_kwargs={"event_path": event_path},
        workers=1,
        timeout=0.5,
    ) as box:
        initial = await box.run("return probe()", {})
        assert initial.success
        response = await box.run(
            "x = 0\nfor i in range(1000000000):\n    x += i\nreturn x", {}
        )
        assert not response.success
        try:
            _ = response.error
        except BaseException as exc:
            assert type(exc).__name__ == "SandboxTimeoutError"
        following = await box.run("return probe()", {})
        assert following.success
        assert following.result["pid"] != initial.result["pid"]
        print(json.dumps({"native_timeout": "PASS"}), flush=True)
    assert not multiprocessing.active_children()


def watchdog_main():
    # The process group contains only this dedicated test and its descendants.
    def expired(signum, frame):
        os.killpg(os.getpgrp(), signal.SIGKILL)

    signal.signal(signal.SIGALRM, expired)
    signal.alarm(40)
    try:
        case = memory_case if sys.argv[2] == "memory" else native_timeout_case
        asyncio.run(case(sys.argv[1]))
    except BaseException as exc:
        print(json.dumps({"error": type(exc).__name__, "message": str(exc)}))
        raise SystemExit(1) from None
    finally:
        signal.alarm(0)


if __name__ == "__main__":
    watchdog_main()


class UnserializableError(Exception):
    def __init__(self, message):
        super().__init__(message)
        self.callback = lambda: None


class ReconstructionError(Exception):
    """Can be dumped, but args alone cannot restore the required keyword."""

    def __init__(self, message, *, required):
        super().__init__(message)
        self.required = required


class TransportRunner(DiagnosticRunner):
    @classmethod
    async def run(cls, script, data, wrapper=None, add_ctx=None, **kwargs):
        from magutils.star.starlark import StarResult

        response = StarResult()
        if data.get("output"):
            response.result = lambda: None
        elif data.get("reconstruction"):
            response.error = ReconstructionError(
                "Controlled reconstruction failure", required=True
            )
        elif data.get("value_error"):
            response.error = ValueError("Controlled value error", 17)
        elif data.get("exception"):
            response.error = UnserializableError("Controlled remote error")
        else:
            response.result = {"ok": True}
        return response
