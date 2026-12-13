import pytest
from httpx import ASGITransport, AsyncClient

from paysplit_api.main import app


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
async def test_swagger_ui_and_openapi_schema_are_served() -> None:
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        docs = await client.get("/docs")
        openapi = await client.get("/openapi.json")
    assert docs.status_code == 200
    assert "swagger-ui" in docs.text
    assert openapi.status_code == 200
    assert openapi.json()["info"]["title"] == "PaySplit API"


def test_swagger_metadata_groups_and_authorizes_protected_endpoints() -> None:
    schema = app.openapi()
    tag_descriptions = {
        tag["name"]: tag["description"]
        for tag in schema["tags"]
    }

    assert app.docs_url == "/docs"
    assert app.redoc_url == "/redoc"
    assert app.openapi_url == "/openapi.json"
    assert tag_descriptions["authentication"]
    assert tag_descriptions["administrator"]
    assert schema["components"]["securitySchemes"]["HTTPBearer"] == {
        "type": "http",
        "scheme": "bearer",
    }
    assert "/api/v1/auth/register" in schema["paths"]
    assert "/auth/register" not in schema["paths"]
    assert "/health" in schema["paths"]
    assert "/health/ready" in schema["paths"]
    assert schema["paths"]["/api/v1/wallets"]["get"]["security"] == [{"HTTPBearer": []}]
    assert "security" not in schema["paths"]["/api/v1/webhooks/paystack"]["post"]


def test_swagger_request_examples_are_available_for_core_workflows() -> None:
    schemas = app.openapi()["components"]["schemas"]

    assert schemas["LoginRequest"]["examples"][0]["email"] == "ari@example.com"
    assert schemas["WalletCreateRequest"]["examples"][0]["target_amount_minor"] == 5_000_000
    assert schemas["BeneficiaryCreateRequest"]["examples"][0]["bank_code"] == "058"
    assert schemas["SplitRuleCreateRequest"]["examples"][0]["allocation"]["method"] == (
        "fixed_amount"
    )
    assert schemas["SandboxPayinCreateRequest"]["examples"][0]["amount_minor"] == 100_000
