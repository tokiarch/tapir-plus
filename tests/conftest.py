import pytest
from shared_server import SharedServer


@pytest.fixture(scope="module")
def server():
    shared = SharedServer()
    yield shared
    shared.close()
