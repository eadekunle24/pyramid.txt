import pytest

from leadhunter import db


@pytest.fixture
def conn():
    c = db.connect(":memory:")
    yield c
    c.close()


class FakeResp:
    def __init__(self, status, payload=None, text=""):
        self.status_code = status
        self._payload = payload or {}
        self.text = text

    def json(self):
        return self._payload


@pytest.fixture
def fake_resp():
    return FakeResp
