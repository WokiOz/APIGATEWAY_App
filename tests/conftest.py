import pytest
import respx
from helpers import Env

from apigw.logs import masker


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def _clean_masker():
    yield
    masker.clear()


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


@pytest.fixture
def upstream():
    """Faux serveur amont : tout appel HTTP non déclaré est une erreur (aucun accès réseau)."""
    with respx.mock(assert_all_called=False) as router:
        yield router
