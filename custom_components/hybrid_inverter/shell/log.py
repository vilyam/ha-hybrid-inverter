"""Logging as a decoration of the shell's functions (DEVELOPING §7.7): what a call did, said once it returns, and
what it failed with, without a log statement inside the function.

The core logs nothing: it returns `Log` effects, which the shell turns into records. At the I/O edge, `@logged`
names an event in the function's own module logger, formatted from the call's arguments (`{self.port}` reaches an
attribute) and its `result`, or its `error`. A message is formatted only when its record would be emitted, and a
message that cannot be formatted never breaks the call.
"""
from __future__ import annotations

import functools
import inspect
import logging
from collections.abc import Callable
from typing import Any


def _emit(logger: logging.Logger, level: int, text: str, signature: inspect.Signature, args: tuple[Any, ...],
          kwargs: dict[str, Any], **extra: Any) -> None:
    if not logger.isEnabledFor(level):
        return
    try:
        bound = signature.bind(*args, **kwargs)
        bound.apply_defaults()
        logger.log(level, "%s", text.format_map({**bound.arguments, **extra}))
    except Exception:                                     # a message must never break the call it describes
        logger.log(level, "%s (unformatted)", text)


def logged[F: Callable[..., Any]](message: str, *, level: int = logging.DEBUG,
                                  failure: str | None = None) -> Callable[[F], F]:
    """Log each call of the decorated function or coroutine function: `message` once it returns (with `result`),
    `failure`, when given, once it raises (with `error`; the error still propagates). A cancellation is no failure."""

    def decorate(func: F) -> F:
        logger, signature = logging.getLogger(func.__module__), inspect.signature(func)
        if inspect.iscoroutinefunction(func):
            @functools.wraps(func)
            async def run_async(*args: Any, **kwargs: Any) -> Any:
                try:
                    result = await func(*args, **kwargs)
                except Exception as err:
                    if failure is not None:
                        _emit(logger, level, failure, signature, args, kwargs, error=err)
                    raise
                _emit(logger, level, message, signature, args, kwargs, result=result)
                return result
            return run_async                              # type: ignore[return-value]

        @functools.wraps(func)
        def run(*args: Any, **kwargs: Any) -> Any:
            try:
                result = func(*args, **kwargs)
            except Exception as err:
                if failure is not None:
                    _emit(logger, level, failure, signature, args, kwargs, error=err)
                raise
            _emit(logger, level, message, signature, args, kwargs, result=result)
            return result
        return run                                        # type: ignore[return-value]

    return decorate
