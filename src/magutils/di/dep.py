import asyncio as aio
from dataclasses import dataclass, field
from functools import wraps
from inspect import (
    isasyncgenfunction,
    iscoroutinefunction,
    isgeneratorfunction,
    signature,
)
from logging import getLogger
from typing import Any, AsyncGenerator, Awaitable, Callable, Generator

logger = getLogger(__name__)


@dataclass()
class _Flags:
    generator: bool = field(default=False)
    asyncgen: bool = field(default=False)
    call: bool = field(default=False)
    asyncfunc: bool = field(default=False)


class Depend:
    def __init__(self, func: Callable, **kwargs):
        self._func = func
        self._deps, self.sync_ctx, self.async_ctx = self.find_deps(func)
        self.flags = self.define_flags()
        self.kwargs = kwargs

    def define_flags(self):
        flags = _Flags()
        if isasyncgenfunction(self._func):
            flags.asyncgen = True
        elif isgeneratorfunction(self._func):
            flags.generator = True
        elif iscoroutinefunction(self._func):
            flags.asyncfunc = True
        elif callable(self._func):
            flags.call = True
        else:
            raise ValueError('Invalid dependency')
        return flags

    async def __call__(
            self, 
            gens: list[Generator], 
            agens: list[AsyncGenerator]
    ):
        simple = await aio.gather(
            *[d(gens, agens) for d in self._deps.values()]
        )
        deps = {k: v for k, v in zip(self._deps.keys(), simple)}
        deps.update(self.kwargs)
        for k, v in self.sync_ctx.items():
            deps[k] = await v(gens, agens)
        for k, v in self.async_ctx.items():
            deps[k] = await v(gens, agens)
        if self.flags.asyncfunc:
            return await self._func(**deps)
        elif self.flags.asyncgen:
            gen = self._func(**deps)
            agens.append(gen)
            return await anext(gen)
        elif self.flags.generator:
            gen = self._func(**deps)
            gens.append(gen)
            return next(gen)
        elif self.flags.call:
            return self._func(**deps)
        else:
            raise ValueError('Invalid dependency')

    def find_deps(self, func: Callable):
        sig = signature(func)
        par = sig.parameters
        deps: dict[str, Depend] = {}
        sgen: dict[str, Depend] = {}
        agen: dict[str, Depend] = {}
        for k, v in par.items():
            if v.default and isinstance(v.default, self.__class__):
                f = v.default._func
                if isgeneratorfunction(f):
                    sgen[k] = v.default
                elif isasyncgenfunction(f):
                    agen[k] = v.default
                else:
                    deps[k] = v.default
        return deps, sgen, agen


def __normalyze_kwargs(keys, func, *args, **kw):
    for i, arg in enumerate(args):
        k = keys[i]
        if k not in kw:
            kw[k] = arg
        else:
            raise TypeError(
                f'{func.__name__}() got multiple values for argument \'{k}\''
            )
    return kw


async def __close_gens(func, gens, agens):
    err_msg = 'Error occurred while close %s ctx, %s'
    for gen in gens:
        try:
            for _ in gen:
                pass
        except Exception as e:
            logger.error(err_msg, func.__name__, e)
    for agen in agens:
        try:
            async for _ in agen:
                pass
        except Exception as e:
            logger.error(err_msg, func.__name__, e)


def inject(func: Callable[..., Awaitable[Any]]):
    @wraps(func)
    async def async_inject_deps(*args, **kw):
        gens = []
        agens = []
        sig = signature(func)
        keys = list(sig.parameters.keys())
        err = None
        kw = __normalyze_kwargs(keys, func, *args, **kw)
        try:
            for k, v in sig.parameters.items():
                if isinstance(v.default, Depend) and k not in kw:
                    kw[k] = await v.default(gens, agens)
            result = await func(**kw)
        except Exception as e:
            err = e
        await __close_gens(func, gens, agens)
        if err:
            raise err
        return result
    return async_inject_deps