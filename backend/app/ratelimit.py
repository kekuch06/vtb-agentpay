"""Ограничение частоты запросов: общее скользящее окно в PostgreSQL, локальное окно в режиме SQLite.

Поручения нагружают модель — их число ограничено на сессию и на адрес клиента, чтобы новая сессия на каждое
поручение не обходила лимит. Изменяющий запрос без cookie открывает сессию — их число ограничено на адрес.
Адрес берётся из соединения или от доверенного прокси. PostgreSQL хранит HMAC идентификатора и время попаданий.
Лимиты: AGENTPAY_RATE_TASKS, AGENTPAY_RATE_TASKS_IP, AGENTPAY_RATE_SESSIONS_IP в виде «число/секунд»;
AGENTPAY_RATE_LIMITS=off выключает (тесты, прогон метрик).
"""
from __future__ import annotations

import logging
import math
import os
import threading
import time
from collections import deque

from psycopg import Error as PostgresError

from . import db, keys

_log = logging.getLogger(__name__)
_prune_lock = threading.Lock()
_next_prune = 0.0

# UPSERT блокирует строку текущего ключа. При конфликте время берётся после захвата строки,
# поэтому ожидание параллельного запроса не укорачивает окно. Отклонение не добавляет попадание.
_HIT = """
WITH policy AS (SELECT ?::integer AS quota, make_interval(secs => ?::double precision) AS span)
INSERT INTO rate_windows AS saved (scope, subject, hits, expires_at, retry_at)
SELECT ?, ?, ARRAY[t.instant], t.instant + policy.span, NULL
FROM policy CROSS JOIN (SELECT clock_timestamp() AS instant) AS t
ON CONFLICT (scope, subject) DO UPDATE SET (hits, expires_at, retry_at) = (
    SELECT
        CASE WHEN cardinality(active.hits) < policy.quota THEN array_append(active.hits, t.instant) ELSE active.hits END,
        CASE WHEN cardinality(active.hits) < policy.quota THEN t.instant + policy.span ELSE saved.expires_at END,
        CASE WHEN cardinality(active.hits) >= policy.quota THEN active.hits[1] + policy.span ELSE NULL END
    FROM policy
    CROSS JOIN LATERAL (SELECT GREATEST(clock_timestamp(), saved.hits[cardinality(saved.hits)]) AS instant) AS t
    CROSS JOIN LATERAL (
        SELECT ARRAY(SELECT hit FROM unnest(saved.hits) AS hit WHERE hit > t.instant - policy.span ORDER BY hit) AS hits
    ) AS active
)
RETURNING EXTRACT(EPOCH FROM retry_at - clock_timestamp())::double precision
"""


class Unavailable(RuntimeError):
    """Хранилище общего лимита недоступно."""


def _prune_expired() -> None:
    """Небольшая порция истёкших ключей. Активные строки, занятые другими процессами, пропускаются."""
    db.rate_limit_statement("""
        DELETE FROM rate_windows AS target WHERE target.ctid IN (
            SELECT ctid FROM rate_windows WHERE expires_at <= statement_timestamp()
            ORDER BY expires_at LIMIT 512 FOR UPDATE SKIP LOCKED
        ) RETURNING 1
    """)


def _maybe_prune() -> None:
    global _next_prune
    with _prune_lock:
        now = time.monotonic()
        if now < _next_prune:
            return
        _next_prune = now + 5
    try:
        _prune_expired()
    except PostgresError as exc:
        # Результат уже принятого решения не меняется из-за сбоя очистки.
        _log.warning("Очистка ограничителя отложена (%s)", type(exc).__name__)


def _shared_hit(scope: str, subject: str, limit: int, period: float) -> float | None:
    try:
        (wait,) = db.rate_limit_statement(_HIT, (limit, period, scope, keys.mac("rate-window", scope, subject)))
    except PostgresError as exc:
        _log.warning("Общий ограничитель недоступен (%s)", type(exc).__name__)
        raise Unavailable from exc
    _maybe_prune()
    return max(0.001, wait) if wait is not None else None


class Window:
    """Не больше limit попаданий за period секунд на ключ."""

    def __init__(self, limit: int, period: float, *, scope: str | None = None):
        if limit < 1 or not math.isfinite(period) or period <= 0:
            raise ValueError("ограничение частоты требует положительного числа запросов и конечного периода")
        self.limit, self.period = limit, period
        self.scope = scope
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def hit(self, key: str, now: float | None = None) -> float | None:
        """Засчитывает попадание. Если лимит исчерпан — не засчитывает и возвращает, через сколько секунд повторить."""
        if self.scope is not None and db.is_pg():
            return _shared_hit(self.scope, key, self.limit, self.period)
        now = time.monotonic() if now is None else now
        with self._lock:
            q = self._hits.setdefault(key, deque())
            while q and q[0] <= now - self.period:
                q.popleft()
            if len(q) >= self.limit:
                return q[0] + self.period - now
            q.append(now)
            if len(self._hits) > 50_000:  # ключи без попаданий в окне не копятся
                self._hits = {k: v for k, v in self._hits.items() if v and v[-1] > now - self.period}
            return None


def _window(env: str, default: str) -> Window:
    limit, period = (os.getenv(env) or default).split("/")
    return Window(int(limit), float(period), scope=env)


ENABLED = os.getenv("AGENTPAY_RATE_LIMITS", "on") != "off"
TASKS = _window("AGENTPAY_RATE_TASKS", "20/60")  # поручений на сессию
TASKS_IP = _window("AGENTPAY_RATE_TASKS_IP", "120/60")  # поручений с одного адреса
SESSIONS_IP = _window("AGENTPAY_RATE_SESSIONS_IP", "60/60")  # новых сессий с одного адреса


def check(*limits: tuple[Window, str]) -> float | None:
    """Через сколько секунд повторить, если хоть один лимит исчерпан; иначе None."""
    if not ENABLED:
        return None
    for window, key in limits:
        wait = window.hit(key)
        if wait is not None:
            return wait
    return None
