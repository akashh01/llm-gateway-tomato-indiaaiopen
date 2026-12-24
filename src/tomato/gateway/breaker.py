"""Circuit breaker, one circuit per model, kept in this process's memory.

closed     normal; opens after `failures` failures in a row
open       the model is skipped for `open_s` seconds
half-open  one trial request is let through: success closes it, failure reopens it
"""

import logging
import time
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass
class _Circuit:
    failures: int = 0
    opened_at: float | None = None
    trial_running: bool = False


class CircuitBreaker:
    def __init__(self, failures: int, open_s: float, clock: Callable[[], float] = time.monotonic):
        self._limit = failures
        self._open_s = open_s
        self._clock = clock
        self._circuits: defaultdict[str, _Circuit] = defaultdict(_Circuit)

    def allow(self, model: str) -> bool:
        """May this model be called now? If so, the caller must report how it went."""
        circuit = self._circuits[model]
        if circuit.opened_at is None:
            return True
        if circuit.trial_running or self._clock() - circuit.opened_at < self._open_s:
            return False
        circuit.trial_running = True
        logger.info("circuit half-open model=%s", model)
        return True

    def is_open(self, model: str) -> bool:
        return self._circuits[model].opened_at is not None

    def success(self, model: str) -> None:
        if self.is_open(model):
            logger.info("circuit closed model=%s", model)
        self._circuits[model] = _Circuit()

    def failure(self, model: str) -> None:
        circuit = self._circuits[model]
        circuit.failures += 1
        if circuit.trial_running or (
            circuit.opened_at is None and circuit.failures >= self._limit
        ):
            circuit.opened_at = self._clock()
            circuit.trial_running = False
            logger.warning("circuit opened model=%s failures=%d", model, circuit.failures)

    def abandon(self, model: str) -> None:
        """The call was cancelled, so it says nothing about the model."""
        self._circuits[model].trial_running = False
