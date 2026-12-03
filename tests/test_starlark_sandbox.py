"""Independent public-contract tests; no Sandbox implementation inspection."""

import asyncio
import json
import multiprocessing
import os
import pickle
import signal
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from magutils.star.sandbox import Sandbox, SandboxRemoteError
from tests.sandbox_helpers import (
    DiagnosticRunner,
    OverrideRunner,
    ReconstructionError,
    TransportRunner,
)

MIB = 1024**2


def successful(response):
    assert response.success, failure(response)
    return response.result


def failure(response):
    assert not response.success, "Expected a failed StarResult"
    with pytest.raises(Exception) as caught:
        _ = response.error
    return type(caught.value).__name__


def read_events(path):
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()]


async def event_after(path, offset, event):
    async def wait():
        while True:
            found = [
                row
                for row in read_events(path)[offset:]
                if row["event"] == event
            ]
            if found:
                return found[0]
            await asyncio.sleep(0.01)

    return await asyncio.wait_for(wait(), 8)


@pytest.fixture
def box_factory(tmp_path):
    """Use independent paths and verify each context reaps its own workers."""
    paths = []

    @asynccontextmanager
    async def create(runner_cls=DiagnosticRunner, runner_kwargs=None, **kwargs):
        event_path = tmp_path / f"events-{len(paths)}.jsonl"
        paths.append(event_path)
        config = {"size": 1, "event_path": str(event_path)}
        config.update(runner_kwargs or {})
        box = Sandbox(runner_cls=runner_cls, runner_kwargs=config, **kwargs)
        try:
            await box.__aenter__()
            yield box, event_path
        finally:
            await asyncio.wait_for(box.aclose(), 8)

    yield create
    # active_children only exposes children of this test process. Compare them
    # with PIDs written by our callbacks, never act on an unrelated process.
    owned = {row["pid"] for path in paths for row in read_events(path)}
    left = [
        child
        for child in multiprocessing.active_children()
        if child.pid in owned
    ]
    for child in left:
        child.terminate()
        child.join(3)
    assert not left, "Sandbox left live worker processes after aclose"


def test_default_runner_real_starlark():
    async def case():
        async with Sandbox() as box:
            response = await box.run('print("hello")\nreturn input', {"x": 42})
            assert successful(response) == {"x": 42}
            assert response.prints == ["hello"]
            assert successful(await box.run("return 42", {})) == {"result": 42}
            assert successful(await box.run("return [1, 2]", {})) == [1, 2]

    asyncio.run(case())


@pytest.mark.parametrize("script", ["return 1 / 0", "return ["])
def test_script_error_is_failed_result(box_factory, script):
    async def case():
        async with box_factory(workers=1) as (box, _):
            response = await box.run(script, {})
            assert not response.success
            with pytest.raises(Exception):
                _ = response.result
            assert failure(response)
            assert successful(await box.run('return {"ok": True}', {})) == {
                "ok": True
            }

    asyncio.run(case())


def test_context_setup_wrapper_and_constructor_defaults(box_factory):
    async def case():
        wrapper = (
            "{setup}\ndef process(input):\n{script}\nresults = process(input)"
        )
        constructor_wrapper = (
            'def process(input):\n{script}\nresults = {{"constructor": True}}'
        )
        async with box_factory(
            workers=1, runner_kwargs={"wrapper": constructor_wrapper}
        ) as (box, _):
            assert successful(
                await box.run('return {"foo": foo}', {}, add_ctx={"foo": 123})
            ) == {"foo": 123}
            response = await box.run(
                'return {"x": inc(input["x"])}',
                {"x": 2},
                setup="def inc(x):\n    return x + 1",
                wrapper=wrapper,
            )
            assert successful(response) == {"x": 3}

    asyncio.run(case())


def test_importable_runner_override(box_factory):
    async def case():
        async with box_factory(runner_cls=OverrideRunner, workers=1) as (
            box,
            _,
        ):
            assert successful(await box.run("return 0", {})) == {
                "overridden": True
            }

    asyncio.run(case())


def test_lazy_concurrent_start_reuse_and_constructor_limits(box_factory):
    async def case():
        async with box_factory(workers=2) as (box, path):
            assert read_events(path) == []
            values = await asyncio.gather(
                *(box.run("return probe()", {}) for _ in range(8))
            )
            pids = {successful(value)["pid"] for value in values}
            assert 1 <= len(pids) <= 2
            initializations = [
                row for row in read_events(path) if row["event"] == "init-1"
            ]
            assert len(initializations) == 2
            for value in values:
                assert successful(value)["limits"] == [256 * MIB] * 2
                assert (
                    successful(value)["constructor_limits"] == [256 * MIB] * 2
                )
            assert (
                successful(await box.run("return probe()", {}))["pid"] in pids
            )

    asyncio.run(case())


def test_concurrency_bound_and_event_loop_liveness(box_factory, tmp_path):
    async def case():
        gate = tmp_path / "release"
        async with box_factory(workers=2, timeout=10) as (box, path):
            tasks = [
                asyncio.create_task(
                    box.run(
                        'return hold(input["label"], input["gate"])',
                        {"label": f"job-{i}", "gate": str(gate)},
                    )
                )
                for i in range(4)
            ]

            async def two_started():
                while (
                    sum(
                        row["event"].startswith("job-")
                        for row in read_events(path)
                    )
                    < 2
                ):
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(two_started(), 8)
            # This coroutine runs while both callbacks are still blocked.
            assert not any(task.done() for task in tasks)
            assert (
                sum(
                    row["event"].startswith("job-") for row in read_events(path)
                )
                == 2
            )
            gate.touch()
            values = await asyncio.wait_for(asyncio.gather(*tasks), 8)
            assert len({successful(value)["pid"] for value in values}) == 2

    asyncio.run(case())


def test_queue_time_excluded_from_timeout(box_factory):
    async def case():
        async with box_factory(workers=1, timeout=1.5) as (box, _):
            successful(await box.run("return probe()", {}))
            started = time.monotonic()
            values = await asyncio.gather(
                *(box.run("return pause(0.65)", {}) for _ in range(4))
            )
            assert time.monotonic() - started > 2.4
            assert len({successful(value)["pid"] for value in values}) == 1

    asyncio.run(case())


def test_startup_time_excluded_from_timeout(box_factory, tmp_path):
    async def case():
        gate = tmp_path / "constructor-release"
        async with box_factory(
            workers=1,
            timeout=0.5,
            runner_kwargs={"constructor_gate": str(gate)},
        ) as (box, path):
            task = asyncio.create_task(box.run('return {"ok": True}', {}))
            await event_after(path, 0, "starting")
            await asyncio.sleep(0.8)
            assert not task.done()
            gate.touch()
            assert successful(await task) == {"ok": True}

    asyncio.run(case())


@pytest.mark.parametrize("cause", ["timeout", "death", "cancel"])
def test_active_failure_replaces_only_affected_worker(
    box_factory, tmp_path, cause
):
    async def case():
        gate = tmp_path / "survivor-release"
        async with box_factory(workers=2, timeout=3) as (box, path):
            # Assign the affected worker first, then hold the other worker.
            script = (
                "return pause(8)"
                if cause != "death"
                else ('hold("victim", input["gate"])\nreturn die()')
            )
            victim_gate = tmp_path / "victim-release"
            bad = asyncio.create_task(
                box.run(script, {"gate": str(victim_gate)})
            )
            victim = await event_after(
                path, 0, "victim" if cause == "death" else "active"
            )
            good = asyncio.create_task(
                box.run(
                    'return hold("survivor", input["gate"])',
                    {"gate": str(gate)},
                )
            )
            survivor = await event_after(path, 0, "survivor")
            # Release survivor promptly to keep it clear of its own deadline.
            gate.touch()
            assert successful(await good)["pid"] == survivor["pid"]
            if cause == "cancel":
                bad.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await bad
            else:
                victim_gate.touch()
                assert failure(await bad) == (
                    "SandboxTimeoutError"
                    if cause == "timeout"
                    else "SandboxWorkerError"
                )
            next_gate = tmp_path / "replacement-pair-release"
            next_jobs = [
                asyncio.create_task(
                    box.run(
                        'return hold(input["label"], input["gate"])',
                        {"label": f"next-{i}", "gate": str(next_gate)},
                    )
                )
                for i in range(2)
            ]
            await event_after(path, 0, "next-0")
            await event_after(path, 0, "next-1")
            next_gate.touch()
            results = await asyncio.gather(*next_jobs)
            pids = {successful(value)["pid"] for value in results}
            assert survivor["pid"] in pids
            assert victim["pid"] not in pids
            assert len(pids) == 2
            if cause == "death":
                assert (
                    sum(row["event"] == "die" for row in read_events(path)) == 1
                )

    asyncio.run(case())


def test_cancel_queued_does_not_execute_and_preserves_capacity(
    box_factory, tmp_path
):
    async def case():
        gate = tmp_path / "release"
        async with box_factory(workers=1) as (box, path):
            active = asyncio.create_task(
                box.run(
                    'return hold("active", input["gate"])', {"gate": str(gate)}
                )
            )
            await event_after(path, 0, "active")
            queued = asyncio.create_task(box.run("return die()", {}))
            await asyncio.sleep(0.05)
            queued.cancel()
            with pytest.raises(asyncio.CancelledError):
                await queued
            gate.touch()
            pid = successful(await active)["pid"]
            assert successful(await box.run("return probe()", {}))["pid"] == pid
            assert not any(row["event"] == "die" for row in read_events(path))

    asyncio.run(case())


def test_idle_worker_death_recovers(box_factory):
    async def case():
        async with box_factory(workers=1) as (box, _):
            pid = successful(await box.run("return probe()", {}))["pid"]
            # PID is observed from our own live worker, never from a stale file.
            os.kill(pid, signal.SIGKILL)
            await asyncio.sleep(0.1)
            assert successful(await box.run("return probe()", {}))["pid"] != pid

    asyncio.run(case())


@pytest.mark.parametrize(
    "state", ["unused", "active", "startup", "replacement"]
)
def test_close_settles_pending_calls_and_is_idempotent(
    box_factory, tmp_path, state
):
    async def case():
        options = {}
        if state == "startup":
            options["constructor_gate"] = str(tmp_path / "never-released")
        if state == "replacement":
            options.update(
                replacement_gate=str(tmp_path / "replacement-gate"),
                replacement_marker=str(tmp_path / "replacement-marker"),
            )
        async with box_factory(workers=1, timeout=2, runner_kwargs=options) as (
            box,
            path,
        ):
            pending = []
            if state == "replacement":
                successful(await box.run("return probe()", {}))
                pending.append(asyncio.create_task(box.run("return die()", {})))
                await event_after(path, 0, "replacement")
                pending.append(asyncio.create_task(box.run("return 2", {})))
                await asyncio.sleep(0)
                assert not pending[-1].done()
            elif state != "unused":
                pending.append(
                    asyncio.create_task(box.run("return pause(8)", {}))
                )
                await event_after(
                    path, 0, "starting" if state == "startup" else "active"
                )
                pending.append(asyncio.create_task(box.run("return 2", {})))
                await asyncio.sleep(0)
            await asyncio.wait_for(box.aclose(), 8)
            if pending:
                values = await asyncio.wait_for(asyncio.gather(*pending), 8)
                assert all(not value.success for value in values)
            await box.aclose()
            assert (
                failure(await box.run("return 1", {})) == "SandboxClosedError"
            )

    asyncio.run(case())


def test_startup_failure_is_bounded_and_distinct(box_factory):
    async def case():
        async with box_factory(
            workers=1, runner_kwargs={"startup_failure": True}
        ) as (box, _):
            for _ in range(2):
                response = await asyncio.wait_for(box.run("return 1", {}), 8)
                assert failure(response) == "SandboxStartupError"

    asyncio.run(case())


def test_replacement_failure_is_bounded_and_distinct(box_factory, tmp_path):
    async def case():
        async with box_factory(
            workers=1,
            runner_kwargs={
                "replacement_marker": str(tmp_path / "marker"),
                "fail_replacement": True,
            },
        ) as (box, _):
            successful(await box.run("return probe()", {}))
            assert (
                failure(await box.run("return die()", {}))
                == "SandboxWorkerError"
            )
            response = await asyncio.wait_for(box.run("return 1", {}), 12)
            assert failure(response) == "SandboxStartupError"

    asyncio.run(case())


def test_input_serialization_failure_does_not_poison_pool(box_factory):
    async def case():
        async with box_factory(workers=1) as (box, _):
            response = await box.run("return input", {"bad": lambda: None})
            assert failure(response) == "SandboxTransportError"
            assert successful(await box.run('return {"ok": True}', {})) == {
                "ok": True
            }

    asyncio.run(case())


@pytest.mark.parametrize(
    "payload, expected",
    [
        ({"output": True}, "SandboxTransportError"),
        ({"exception": True}, "SandboxRemoteError"),
    ],
)
def test_output_and_exception_transport_fallback(
    box_factory, payload, expected
):
    async def case():
        async with box_factory(runner_cls=TransportRunner, workers=1) as (
            box,
            _,
        ):
            assert failure(await box.run("", payload)) == expected
            assert successful(await box.run("", {})) == {"ok": True}

    asyncio.run(case())


def test_forkserver_and_per_instance_limits(box_factory):
    async def case():
        async with box_factory(workers=1, memory_limit=192 * MIB) as (one, _):
            async with box_factory(
                workers=1, memory_limit=256 * MIB, start_method="forkserver"
            ) as (two, _):
                values = await asyncio.gather(
                    one.run("return probe()", {}), two.run("return probe()", {})
                )
                first, second = map(successful, values)
                assert first["pid"] != second["pid"]
                assert (
                    first["limits"]
                    == first["constructor_limits"]
                    == [192 * MIB] * 2
                )
                assert (
                    second["limits"]
                    == second["constructor_limits"]
                    == [256 * MIB] * 2
                )

    asyncio.run(case())


@pytest.mark.parametrize("scenario", ["memory", "native_timeout"])
def test_native_resource_failure_has_outer_watchdog(tmp_path, scenario):
    from tests import sandbox_helpers

    command = [
        sys.executable,
        str(Path(sandbox_helpers.__file__)),
        str(tmp_path / "resource-events.jsonl"),
        scenario,
    ]
    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        stdout, stderr = process.communicate(timeout=45)
    except subprocess.TimeoutExpired:
        # Only the process group created specifically above is terminated.
        os.killpg(process.pid, signal.SIGKILL)
        process.communicate()
        pytest.fail("Bounded memory scenario exceeded its outer watchdog")
    assert process.returncode == 0, (stdout, stderr)
    assert (
        '"memory_error":' if scenario == "memory" else '"native_timeout":'
    ) in stdout


@pytest.mark.parametrize(
    "options",
    [
        {"workers": 0},
        {"workers": -1},
        {"timeout": 0},
        {"memory_limit": 0},
        {"start_method": "invalid"},
    ],
)
def test_invalid_configuration(options):
    with pytest.raises(ValueError):
        Sandbox(**options)


def test_exception_reconstruction_failure_has_remote_fallback(box_factory):
    original = ReconstructionError(
        "Controlled reconstruction failure", required=True
    )
    serialized = pickle.dumps(original)
    with pytest.raises(TypeError):
        pickle.loads(serialized)

    async def case():
        async with box_factory(runner_cls=TransportRunner, workers=1) as (
            box,
            _,
        ):
            response = await box.run("", {"reconstruction": True})
            assert not response.success
            with pytest.raises(SandboxRemoteError) as caught:
                _ = response.error
            assert caught.value.remote_type == (
                f"{ReconstructionError.__module__}."
                f"{ReconstructionError.__qualname__}"
            )
            assert caught.value.message == str(original)
            assert successful(await box.run("", {})) == {"ok": True}

    asyncio.run(case())


def test_regular_exception_preserves_type_and_args(box_factory):
    async def case():
        async with box_factory(runner_cls=TransportRunner, workers=1) as (
            box,
            _,
        ):
            response = await box.run("", {"value_error": True})
            assert not response.success
            with pytest.raises(ValueError) as caught:
                _ = response.error
            assert type(caught.value) is ValueError
            assert caught.value.args == ("Controlled value error", 17)
            assert successful(await box.run("", {})) == {"ok": True}

    asyncio.run(case())


def test_large_starlark_payload_round_trip_keeps_default_limits(box_factory):
    payload = {"text": "0123456789abcdef" * (192 * 1024) + "end"}
    assert len(payload["text"].encode()) > 2 * MIB

    async def case():
        async with box_factory(workers=1) as (box, _):
            before = successful(await box.run("return probe()", {}))
            assert before["limits"] == [256 * MIB] * 2
            response = await box.run("return input", payload)
            assert successful(response) == payload
            after = successful(await box.run("return probe()", {}))
            assert after["limits"] == [256 * MIB] * 2
            assert after["pid"] == before["pid"]

    asyncio.run(case())


def test_same_script_uses_each_requested_wrapper(box_factory):
    wrapper_a = (
        'def process(input):\n{script}\nresults = {{"a": process(input)}}'
    )
    wrapper_b = (
        'def process(input):\n{script}\nresults = {{"b": process(input) + 10}}'
    )

    async def case():
        async with box_factory(workers=1) as (box, _):
            for wrapper, expected in (
                (wrapper_a, {"a": 7}),
                (wrapper_b, {"b": 17}),
                (wrapper_b, {"b": 17}),
                (wrapper_a, {"a": 7}),
            ):
                response = await box.run(
                    'return input["value"]', {"value": 7}, wrapper=wrapper
                )
                assert successful(response) == expected

    asyncio.run(case())
