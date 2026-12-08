"""Пофазный таймер одного запроса волны.

Зачем: «волна тормозит» раньше видели только как `SLOW ... 120s` без разбивки,
и оптимизировать приходилось вслепую. Таймер меряет фазы (настройки, события,
сиды, пул, загрузка фич, скоринг, отбор, запись метрик) через perf_counter и
пишет ОДНУ строку `WAVE_TIMING` на запрос, только если суммарно дольше
порога. Логирует API-эндпоинт в finally, поэтому строка появляется и при
исключении — с последней успевшей фазой.
"""
from __future__ import annotations

import os
import time

LOG_THRESHOLD_SEC = 2.0


class PhaseTimer:
    def __init__(self, user_id: str = "", count: int | None = None) -> None:
        self.started = time.perf_counter()
        self.last = self.started
        self.marks: list[tuple[str, float]] = []
        self.user_id = str(user_id or "")
        self.count = count

    def mark(self, name: str) -> None:
        now = time.perf_counter()
        self.marks.append((name, now - self.last))
        self.last = now

    def log(self) -> None:
        total = time.perf_counter() - self.started
        if total < LOG_THRESHOLD_SEC:
            return
        try:
            from app.core.logging import get_logger

            parts = " ".join(f"{n}={ms * 1000:.0f}ms" for n, ms in self.marks)
            get_logger("wave.timing").warning(
                "WAVE_TIMING pid={} user={} count={} total={:.1f}s {}",
                os.getpid(), self.user_id, self.count, total, parts)
        except Exception:
            pass
