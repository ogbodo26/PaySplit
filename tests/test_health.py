import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import OperationalError

from paysplit_api import health
from paysplit_api.main import app


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
async def client(anyio_backend: str):
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
    ) as test_client:
        yield test_client


@pytest.mark.anyio
async def test_liveness_does_not_depend_on_database(client: AsyncClient) -> None:
    response = await client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


@pytest.mark.anyio
async def test_readiness_reports_database_available(
    monkeypatch,
    client: AsyncClient,
) -> None:
    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, _statement):
            return None

    class Engine:
        def connect(self):
            return Connection()

    monkeypatch.setattr(health, "engine", Engine())

    response = await client.get("/health/ready")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "database": "ok"}


@pytest.mark.anyio
async def test_readiness_reports_database_unavailable(
    monkeypatch,
    client: AsyncClient,
) -> None:
    class Engine:
        def connect(self):
            raise OperationalError("SELECT 1", {}, Exception("connection unavailable"))

    monkeypatch.setattr(health, "engine", Engine())

    response = await client.get("/health/ready")

    assert response.status_code == 503
    assert response.json() == {"status": "unavailable", "database": "unavailable"}
