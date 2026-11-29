"""Два процесса uvicorn, один PostgreSQL: лимиты не размножаются при добавлении процессов."""
import os
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import httpx2
import pytest

from app import migrate
from conftest import TEST_DB_URL

pytestmark = pytest.mark.skipif(not TEST_DB_URL, reason="только PostgreSQL: make test-pg")
TASK = {"text": "SSD Samsung 2 ТБ"}
SETTINGS = {"per_operation_limit_rub": 10_000}


@contextmanager
def _server(env: dict[str, str]):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        fd = listener.fileno()
        process = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--fd", str(fd), "--log-level", "warning"],
            env=env, pass_fds=(fd,),
        )
        try:
            with httpx2.Client(base_url=url, timeout=5) as client:
                for _ in range(100):
                    assert process.poll() is None, "процесс uvicorn завершился при запуске"
                    try:
                        if client.get("/api/health", timeout=0.2).status_code == 200:
                            break
                    except httpx2.TransportError:
                        pass
                    time.sleep(0.05)
                else:
                    pytest.fail("процесс uvicorn не отвечает")
            yield url
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


@pytest.fixture
def two_servers():
    migrate.apply(TEST_DB_URL)
    env = {
        **os.environ, "AGENTPAY_DATABASE_URL": TEST_DB_URL, "AGENTPAY_DB_MIGRATE": "0", "AGENTPAY_RATE_LIMITS": "on",
        "AGENTPAY_RATE_TASKS": "2/60", "AGENTPAY_RATE_TASKS_IP": "5/60", "AGENTPAY_RATE_SESSIONS_IP": "4/60",
    }
    with _server(env) as first, _server(env) as second:
        yield first, second


def _open_session(client, server):
    assert client.put(f"{server}/api/settings", json=SETTINGS).status_code == 200


def _assert_limited(response):
    assert response.status_code == 429
    assert 1 <= int(response.headers["Retry-After"]) <= 60


def test_limits_shared_by_two_processes(two_servers):
    first, second = two_servers
    with httpx2.Client() as a, httpx2.Client() as b, httpx2.Client() as c, httpx2.Client() as d:
        for client, server in [(a, first), (b, second), (c, first), (d, second)]:
            _open_session(client, server)
        _assert_limited(httpx2.put(f"{first}/api/settings", json=SETTINGS))

        assert a.post(f"{first}/api/tasks", json=TASK).status_code == 200
        assert a.post(f"{second}/api/tasks", json=TASK).status_code == 200
        _assert_limited(a.post(f"{first}/api/tasks", json=TASK))
        assert b.post(f"{second}/api/tasks", json=TASK).status_code == 200
        assert b.post(f"{first}/api/tasks", json=TASK).status_code == 200
        assert c.post(f"{second}/api/tasks", json=TASK).status_code == 200
        _assert_limited(d.post(f"{first}/api/tasks", json=TASK))
        assert d.get(f"{second}/api/settings").status_code == 200


def test_parallel_requests_reserve_only_available_slots(two_servers):
    first, second = two_servers
    with httpx2.Client() as client:
        _open_session(client, first)
        cookie = client.cookies.get("agentpay_session")

    def task(index):
        server = two_servers[index % 2]
        return httpx2.post(f"{server}/api/tasks", json=TASK, cookies={"agentpay_session": cookie})

    with ThreadPoolExecutor(max_workers=8) as pool:
        responses = list(pool.map(task, range(8)))
    assert sorted(r.status_code for r in responses) == [200, 200, 429, 429, 429, 429, 429, 429]
    for response in responses:
        if response.status_code == 429:
            _assert_limited(response)
