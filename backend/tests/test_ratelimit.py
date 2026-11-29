"""Ограничение частоты: поток поручений нагружает модель, поток изменяющих запросов без cookie открывает новые
сессии. Было: ограничений не было вовсе (REVIEW «Что осталось»)."""
import pytest
from fastapi.testclient import TestClient
from psycopg import OperationalError

from app import db, keys, ratelimit
from app.main import app
from conftest import TEST_DB_URL


@pytest.fixture
def limits(monkeypatch):
    monkeypatch.setattr(ratelimit, "ENABLED", True)
    monkeypatch.setattr(ratelimit, "TASKS", ratelimit.Window(3, 60, scope="task"))
    monkeypatch.setattr(ratelimit, "TASKS_IP", ratelimit.Window(5, 60, scope="task-ip"))
    monkeypatch.setattr(ratelimit, "SESSIONS_IP", ratelimit.Window(4, 60, scope="session-ip"))


def test_tasks_per_session(limits, client):
    for _ in range(3):
        assert client.post("/api/tasks", json={"text": "SSD Samsung 2 ТБ"}).status_code == 200
    r = client.post("/api/tasks", json={"text": "SSD Samsung 2 ТБ"})
    assert r.status_code == 429 and int(r.headers["retry-after"]) > 0 and "повторите" in r.json()["detail"]
    other = TestClient(app)
    assert other.post("/api/tasks", json={"text": "SSD Samsung 2 ТБ"}).status_code == 200  # другой клиент не страдает
    assert client.get("/api/settings").status_code == 200  # остальное API работает


def test_tasks_per_ip_across_sessions(limits, monkeypatch):
    # Новая сессия на каждое поручение не обходит ограничение: оно действует и на адрес клиента.
    monkeypatch.setattr(ratelimit, "SESSIONS_IP", ratelimit.Window(100, 60, scope="session-ip"))
    codes = [TestClient(app).post("/api/tasks", json={"text": "SSD Samsung 2 ТБ"}).status_code for _ in range(6)]
    assert codes == [200] * 5 + [429]


def test_new_sessions_per_ip(limits):
    # Изменяющий запрос без cookie открывает сессию: поток таких запросов с одного адреса ограничен.
    statuses = [TestClient(app).put("/api/settings", json={"per_operation_limit_rub": 10_000}).status_code for _ in range(5)]
    assert statuses[:4] == [200] * 4 and statuses[4] == 429


def test_window_slides():
    w = ratelimit.Window(2, 10)
    assert w.hit("k", now=0) is None and w.hit("k", now=1) is None
    assert w.hit("k", now=2) == pytest.approx(8)
    assert w.hit("k", now=10.5) is None  # первое попадание вышло из окна


@pytest.mark.skipif(not TEST_DB_URL, reason="только PostgreSQL: make test-pg")
def test_postgres_window_expiry_and_cleanup():
    window = ratelimit.Window(1, 60, scope="expiry")
    assert window.hit("expired-client") is None
    assert window.hit("active-client") is None
    assert window.hit("active-client") is not None
    db.execute("UPDATE rate_windows SET hits = ARRAY[clock_timestamp() - INTERVAL '2 minutes'], "
               "expires_at = clock_timestamp() - INTERVAL '1 minute' WHERE subject = ?",
               (keys.mac("rate-window", "expiry", "expired-client"),))

    ratelimit._prune_expired()
    rows = db.query("SELECT subject, cardinality(hits) FROM rate_windows WHERE scope = ?", ("expiry",))
    assert rows == [(keys.mac("rate-window", "expiry", "active-client"), 1)]
    assert window.hit("expired-client") is None


@pytest.mark.skipif(not TEST_DB_URL, reason="только PostgreSQL: make test-pg")
def test_postgres_rate_limit_failure_does_not_start_new_request(limits, client, monkeypatch):
    assert client.put("/api/settings", json={"per_operation_limit_rub": 10_000}).status_code == 200

    def disconnected(*_args):
        raise OperationalError("DB unreachable")

    monkeypatch.setattr(db, "rate_limit_statement", disconnected)
    for response in (
        client.post("/api/tasks", json={"text": "SSD Samsung 2 ТБ"}),
        TestClient(app).put("/api/settings", json={"per_operation_limit_rub": 10_000}),
    ):
        assert response.status_code == 503
        assert response.headers["Retry-After"] == "5"
        assert "set-cookie" not in response.headers
    assert db.query("SELECT task_id FROM tasks") == []
