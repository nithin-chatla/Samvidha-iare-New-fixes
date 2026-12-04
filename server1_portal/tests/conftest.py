import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import pytest
import fake_iare

_server = fake_iare.Server()
_base = _server.start()

os.environ["IARE_BASE"] = _base
os.environ["DISABLE_BACKGROUND"] = "1"
os.environ["IARE_MAX_CONCURRENT"] = "6"
os.environ["IARE_QUEUE_WAIT"] = "1"

import guard  # noqa: E402
import app as portal  # noqa: E402


@pytest.fixture(autouse=True)
def clean():
    fake_iare.reset()
    guard.CACHE._data.clear()
    guard.LOGIN_GATE._memory.clear()
    guard.RATE._hits.clear()
    for k in guard.STATS:
        guard.STATS[k] = 0
    portal._HINTS.clear()
    yield
    fake_iare.reset()


@pytest.fixture
def client():
    return portal.app.test_client()


@pytest.fixture
def iare():
    return fake_iare


def login(client, user="21A01", pw="good-pass", ip="1.1.1.1"):
    r = client.post("/login", json={"username": user, "password": pw}, headers={"X-Forwarded-For": ip})
    return r


def auth(token):
    return {"Authorization": "Bearer " + token}
