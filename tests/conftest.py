import os
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.schema import CreateSchema, DropSchema


@pytest.fixture(scope="session")
def pharmacy():
    database_url = os.getenv("TEST_DATABASE_URL")
    if not database_url:
        pytest.fail("Set TEST_DATABASE_URL to a disposable PostgreSQL database")
    url = make_url(database_url)
    if url.get_backend_name() != "postgresql":
        pytest.fail("TEST_DATABASE_URL must be PostgreSQL")

    schema = f"pharmacy_test_{uuid4().hex}"
    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(CreateSchema(schema))
    try:
        with pytest.MonkeyPatch.context() as env:
            env.setenv("DATABASE_URL", url.update_query_dict({
                "options": f"-csearch_path={schema}",
            }).render_as_string(hide_password=False))
            env.setenv("JWT_SECRET_KEY", "test-jwt-secret")
            env.setenv("PAYSTACK_SECRET_KEY", "test-paystack-secret")
            env.setenv("ADMIN_USERNAME", "test-admin")
            env.setenv("ADMIN_PASSWORD", "test-admin-password")
            from app import main

            yield main
            main.engine.dispose()
    finally:
        with engine.begin() as connection:
            connection.execute(DropSchema(schema, cascade=True))
        engine.dispose()


@pytest.fixture
def client(pharmacy):
    with TestClient(pharmacy.app) as client:
        yield client
    pharmacy.Base.metadata.drop_all(pharmacy.engine)


def login(client, username, password):
    response = client.post("/login", data={"username": username, "password": password})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


@pytest.fixture
def admin(client):
    return login(client, "test-admin", "test-admin-password")


@pytest.fixture
def customer(client):
    def create(username="test-customer"):
        password = "test-customer-password"
        response = client.post("/register", json={
            "username": username, "email": f"{username}@example.com", "password": password,
        })
        assert response.status_code == 200, response.text
        return login(client, username, password)

    return create


@pytest.fixture
def medicine(client):
    return client.get("/medicines").json()[0]


@pytest.fixture
def order(client, customer, medicine):
    headers = customer()
    response = client.post("/cart", headers=headers, json={
        "medicine_id": medicine["id"], "quantity": 1,
    })
    assert response.status_code == 200, response.text
    response = client.post("/checkout", headers=headers, json={"delivery_address": "123 Test Street"})
    assert response.status_code == 200, response.text
    return headers, response.json()["order"]
