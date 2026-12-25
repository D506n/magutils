import asyncio

import pytest

from magutils.di import Depend, inject

pytestmark = pytest.mark.asyncio


async def test_depend_resolves_nested_providers_and_passes_kwargs():
    def base():
        return 3

    async def scaled(value=Depend(base), *, factor):
        return value * factor

    def total(value=Depend(scaled, factor=4), offset=1):
        return value + offset

    assert await Depend(total, offset=5)([], []) == 17


async def test_depend_registers_generators_in_their_respective_lists():
    def sync_resource():
        yield 'sync'

    async def async_resource():
        yield 'async'

    gens, agens = [], []
    assert await Depend(sync_resource)(gens, agens) == 'sync'
    assert await Depend(async_resource)(gens, agens) == 'async'
    gen, = gens
    agen, = agens
    gen.close()
    await agen.aclose()


async def test_independent_async_dependencies_can_run_concurrently():
    first_started = asyncio.Event()
    second_started = asyncio.Event()

    async def first():
        first_started.set()
        await second_started.wait()
        return 1

    async def second():
        second_started.set()
        await first_started.wait()
        return 2

    def pair(left=Depend(first), right=Depend(second)):
        return left, right

    assert await asyncio.wait_for(Depend(pair)([], []), timeout=5) == (1, 2)


async def test_inject_respects_explicit_arguments_and_defaults():
    calls = []

    def provider():
        calls.append('provider')
        return 'injected'

    @inject
    async def target(
        left=Depend(provider), right=Depend(provider), label='default'
    ):
        return left, right, label

    assert await target('left', right='right') == ('left', 'right', 'default')
    assert calls == []
    assert await target(right='right') == ('injected', 'right', 'default')
    assert calls == ['provider']

    with pytest.raises(TypeError):
        await target('left', left='duplicate')


@pytest.mark.parametrize('failure_at', [None, 'dependency', 'target'])
async def test_inject_finishes_acquired_resources(failure_at):
    events = []
    error = ValueError('failure')

    def sync_resource():
        yield 'sync'
        events.append('sync finished')

    async def async_resource():
        yield 'async'
        events.append('async finished')

    def combine(left=Depend(sync_resource), right=Depend(async_resource)):
        events.append('combine')
        if failure_at == 'dependency':
            raise error
        return left, right

    @inject
    async def target(values=Depend(combine)):
        events.append('target')
        if failure_at == 'target':
            raise error
        return values

    if failure_at is None:
        assert await target() == ('sync', 'async')
    else:
        with pytest.raises(ValueError) as caught:
            await target()
        assert caught.value is error

    expected = (
        ['combine'] if failure_at == 'dependency' else ['combine', 'target']
    )
    assert events[:-2] == expected
    assert sorted(events[-2:]) == ['async finished', 'sync finished']
