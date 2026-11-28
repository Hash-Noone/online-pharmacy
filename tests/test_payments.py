import asyncio
import hmac
import json
from uuid import UUID

import httpx
import pytest


@pytest.fixture
def paystack(monkeypatch, pharmacy):
    initializations = []
    transactions = {}

    def initialize(url, *, headers, json):
        assert url == "https://api.paystack.co/transaction/initialize"
        assert headers["Authorization"] == f"Bearer {pharmacy.PAYSTACK_SECRET_KEY}"
        initializations.append(json)
        return httpx.Response(200, request=httpx.Request("POST", url), json={"data": {
            "reference": json["reference"],
            "authorization_url": "https://checkout.paystack.com/example",
        }})

    def verify(url, *, headers):
        assert url.startswith("https://api.paystack.co/transaction/verify/")
        assert headers["Authorization"] == f"Bearer {pharmacy.PAYSTACK_SECRET_KEY}"
        reference = url.rsplit("/", 1)[-1]
        if reference not in transactions:
            return httpx.Response(404, json={"code": "transaction_not_found"})
        return httpx.Response(200, json={"data": transactions[reference]})

    monkeypatch.setattr(pharmacy.httpx, "post", initialize)
    monkeypatch.setattr(pharmacy.httpx, "get", verify)
    return initializations, transactions


@pytest.fixture
def payment(client, order, paystack):
    buyer, order = order
    path = f"/orders/{order['id']}/payment"
    response = client.post(path, headers=buyer)
    assert response.status_code == 200, response.text
    initializations, _ = paystack
    return buyer, path, initializations[0]


def status(client, buyer):
    return client.get("/customer/orders", headers=buyer).json()[0]


def webhook(client, pharmacy, reference, amount, *, signed=True, event="charge.success"):
    return send_paystack_event(client, pharmacy, event, {"reference": reference, "amount": amount}, signed=signed)


def send_paystack_event(client, pharmacy, event, data, *, signed=True):
    body = json.dumps({"event": event, "data": data}).encode()
    signature = hmac.digest(pharmacy.PAYSTACK_SECRET_KEY.encode(), body, "sha512").hex() if signed else "invalid"
    return client.post("/payments/paystack/webhook", content=body, headers={"x-paystack-signature": signature})


def test_webhook_rejects_oversized_declared_body_without_reading_it(pharmacy):
    async def body():
        pytest.fail("The body was read despite its oversized Content-Length")
        yield b""

    async def send():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=pharmacy.app), base_url="http://test") as client:
            return await client.post("/payments/paystack/webhook", content=body(), headers={
                "Content-Length": str(pharmacy.PAYSTACK_WEBHOOK_MAX_BYTES + 1),
            })

    assert asyncio.run(send()).status_code == 413


@pytest.mark.parametrize("headers", [{}, {"Content-Length": "1"}])
def test_webhook_caps_streamed_body_even_without_an_accurate_length(pharmacy, headers):
    async def body():
        yield b"x" * pharmacy.PAYSTACK_WEBHOOK_MAX_BYTES
        yield b"x"
        pytest.fail("The stream was not stopped when the body exceeded the cap")

    async def send():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=pharmacy.app), base_url="http://test") as client:
            return await client.post("/payments/paystack/webhook", content=body(), headers=headers)

    assert asyncio.run(send()).status_code == 413


def test_webhook_authenticates_and_reconciles_payment(client, pharmacy, admin, payment, order):
    buyer, _, attempt = payment
    reference, amount = attempt["reference"], attempt["amount"]
    assert webhook(client, pharmacy, reference, amount, signed=False).status_code == 401
    assert webhook(client, pharmacy, reference, amount + 1).status_code == 400
    assert webhook(client, pharmacy, "unknown", amount).status_code == 200
    assert webhook(client, pharmacy, reference, amount, event="another.event").status_code == 200
    assert status(client, buyer)["payment_status"] == "Pending"

    for _ in range(2):
        assert webhook(client, pharmacy, reference, amount).status_code == 200
        assert status(client, buyer)["payment_status"] == "Paid"

    path = f"/admin/orders/{order[1]['id']}/status"
    for new_status in ("Processing", "Shipped", "Delivered"):
        response = client.put(path, headers=admin, json={"status": new_status})
        assert response.status_code == 200
        assert response.json()["status"] == new_status


@pytest.mark.parametrize("legacy", [False, True])
def test_reinitialization_reconciles_existing_success(client, payment, paystack, pharmacy, order, legacy):
    buyer, path, attempt = payment
    initializations, transactions = paystack
    reference = attempt["reference"]
    amount = attempt["amount"]
    if legacy:
        reference = "order_legacy_reference"
        order_id = UUID(order[1]["id"])
        with pharmacy.Session(bind=pharmacy.engine) as db:
            stored = db.get(pharmacy.models.Order, order_id)
            stored.payment_reference = reference
            stored.total_price = 2000.019
            db.commit()
        amount = 200001
    transactions[reference] = {"reference": reference, "amount": amount, "status": "success"}

    response = client.post(path, headers=buyer)
    assert response.status_code == 400
    assert len(initializations) == 1
    order = status(client, buyer)
    assert order["payment_reference"] == reference
    assert order["payment_status"] == "Paid"


def test_reinitialization_replaces_only_failed_attempts(client, payment, paystack):
    buyer, path, attempt = payment
    initializations, transactions = paystack
    reference = attempt["reference"]
    transactions[reference] = {"reference": reference, "amount": attempt["amount"], "status": "ongoing"}

    assert client.post(path, headers=buyer).status_code == 409
    assert len(initializations) == 1
    assert status(client, buyer)["payment_reference"] == reference

    transactions[reference]["status"] = "failed"
    response = client.post(path, headers=buyer)
    assert response.status_code == 200
    assert len(initializations) == 2
    assert response.json()["reference"] != reference
    assert status(client, buyer)["payment_reference"] == response.json()["reference"]


def test_verify_checks_customer_and_reference_before_recording_failure(client, customer, payment, paystack):
    buyer, path, attempt = payment
    _, transactions = paystack
    reference = attempt["reference"]
    transactions[reference] = {"reference": reference, "amount": attempt["amount"], "status": "failed"}
    verify = f"{path}/verify"

    assert client.post(verify, headers=customer("somebody-else"), params={"reference": reference}).status_code == 403
    assert client.post(verify, headers=buyer, params={"reference": "other-reference"}).status_code == 400
    assert status(client, buyer)["payment_status"] == "Pending"

    transactions[reference]["reference"] = "other-reference"
    assert client.post(verify, headers=buyer, params={"reference": reference}).status_code == 400
    assert status(client, buyer)["payment_status"] == "Pending"

    transactions[reference]["reference"] = reference
    assert client.post(verify, headers=buyer, params={"reference": reference}).status_code == 200
    assert status(client, buyer)["payment_status"] == "Failed"


@pytest.mark.parametrize("source", ["webhook", "verify"])
@pytest.mark.parametrize("refund_status", ["processed", "pending", "error"])
def test_late_charge_on_cancelled_order(
    source, refund_status, client, admin, payment, paystack, pharmacy, medicine, monkeypatch, caplog,
):
    buyer, path, attempt = payment
    reference, amount = attempt["reference"], attempt["amount"]
    _, transactions = paystack
    transactions[reference] = {"status": "success", "reference": reference, "amount": amount}
    refunds = []
    refund_succeeds = refund_status != "error"

    def refund(url, *, headers, json):
        assert url == "https://api.paystack.co/refund"
        assert headers["Authorization"] == f"Bearer {pharmacy.PAYSTACK_SECRET_KEY}"
        refunds.append(json)
        return httpx.Response(
            200 if refund_succeeds else 502,
            request=httpx.Request("POST", url),
            json={"status": refund_succeeds, "data": {"status": refund_status}},
        )

    monkeypatch.setattr(pharmacy.httpx, "post", refund)
    order_id = status(client, buyer)["id"]
    status_path = f"/admin/orders/{order_id}/status"
    assert client.put(status_path, headers=admin, json={"status": "Cancelled"}).status_code == 200

    if source == "webhook":
        response = webhook(client, pharmacy, reference, amount)
    else:
        response = client.post(f"{path}/verify", headers=buyer, params={"reference": reference})
    expected_response = 502 if refund_status == "error" and source == "webhook" else 200
    assert response.status_code == expected_response, response.text
    expected_refund = {"transaction": reference}
    assert refunds == [expected_refund]

    order = client.get(f"/orders/{order_id}", headers=admin).json()
    assert order["status"] == "Cancelled"
    assert order["payment_status"] == ("Refunded" if refund_status == "processed" else "Paid")
    assert client.get(f"/medicines/{medicine['id']}").json()["stock"] == medicine["stock"]
    assert client.put(status_path, headers=admin, json={"status": "Processing"}).status_code == 400

    if refund_status == "processed":
        assert webhook(client, pharmacy, reference, amount).status_code == 200
        assert refunds == [expected_refund]
    elif refund_status == "error":
        assert f"Could not refund late Paystack payment for cancelled order {order_id}" in caplog.text


def test_signed_refund_events_reconcile_cancelled_order(
    client, admin, payment, pharmacy, monkeypatch, caplog,
):
    buyer, _, attempt = payment
    reference, amount = attempt["reference"], attempt["amount"]
    order_id = status(client, buyer)["id"]
    assert client.put(
        f"/admin/orders/{order_id}/status", headers=admin, json={"status": "Cancelled"},
    ).status_code == 200

    def queue_refund(url, **kwargs):
        return httpx.Response(200, request=httpx.Request("POST", url), json={
            "status": True, "data": {"status": "pending"},
        })

    monkeypatch.setattr(pharmacy.httpx, "post", queue_refund)
    assert webhook(client, pharmacy, reference, amount).status_code == 200

    def refund_event(event, data, **kwargs):
        return send_paystack_event(client, pharmacy, event, {"amount": amount, **data}, **kwargs)

    details = {"transaction_reference": reference}
    assert refund_event("refund.processed", details, signed=False).status_code == 401
    assert refund_event("refund.processed", {"transaction_reference": "unknown"}).status_code == 200
    assert refund_event("refund.processed", {**details, "amount": amount - 1}).status_code == 200
    assert refund_event("refund.processed", {**details, "amount": "invalid"}).status_code == 200
    assert refund_event("refund.failed", details).status_code == 200
    assert f"Paystack reported a failed refund for cancelled order {order_id}" in caplog.text
    assert status(client, buyer)["payment_status"] == "Paid"

    assert refund_event(
        "refund.processed", {"transaction": {"reference": reference}, "amount": str(amount)},
    ).status_code == 200
    assert refund_event("refund.failed", details).status_code == 200
    assert status(client, buyer)["status"] == "Cancelled"
    assert status(client, buyer)["payment_status"] == "Refunded"


@pytest.mark.parametrize("refund_status, related", [
    ("pending", True), ("processing", True), ("processed", True),
    ("failed", True), ("reversed", True), ("processed", False), (None, False),
])
def test_webhook_retries_after_refund_timeout_without_creating_a_second_refund(
    client, admin, payment, pharmacy, monkeypatch, refund_status, related,
):
    buyer, _, attempt = payment
    reference, amount = attempt["reference"], attempt["amount"]
    order_id = status(client, buyer)["id"]
    transaction_id = 123456789
    assert client.put(
        f"/admin/orders/{order_id}/status", headers=admin, json={"status": "Cancelled"},
    ).status_code == 200

    requests = []

    def refund(url, *, headers, json):
        assert url == "https://api.paystack.co/refund"
        assert json == {"transaction": reference}
        requests.append("POST")
        if len(requests) == 1:
            raise httpx.ReadTimeout("Response lost when submitting refund")
        return httpx.Response(200, request=httpx.Request("POST", url), json={
            "status": True, "data": {"status": "pending"},
        })

    def find_refund(url, *, headers, params):
        assert url == "https://api.paystack.co/refund"
        assert params == {"reference": reference}
        requests.append("GET")
        transaction = str(transaction_id) if refund_status == "pending" else {
            "reference": reference if related else "unrelated-payment",
            "id": transaction_id if related else transaction_id + 1,
        }
        refunds = [] if refund_status is None else [{
            "transaction": transaction, "amount": str(amount), "status": refund_status,
        }]
        return httpx.Response(200, request=httpx.Request("GET", url), json={
            "status": True, "data": refunds,
        })

    monkeypatch.setattr(pharmacy.httpx, "post", refund)
    monkeypatch.setattr(pharmacy.httpx, "get", find_refund)
    charge = {"id": transaction_id, "reference": reference, "amount": amount}
    assert send_paystack_event(client, pharmacy, "charge.success", charge).status_code == 502
    assert status(client, buyer)["payment_status"] == "Paid"
    assert send_paystack_event(client, pharmacy, "charge.success", charge).status_code == 200
    blocks_retry = related and refund_status in ("pending", "processing", "processed")
    assert requests == (["POST", "GET"] if blocks_retry else ["POST", "GET", "POST"])
    expected_status = "Refunded" if related and refund_status == "processed" else "Paid"
    assert status(client, buyer)["payment_status"] == expected_status


@pytest.mark.parametrize("include_reference", [False, True])
def test_cancelled_order_verify_matches_existing_refund_by_transaction_id(
    client, admin, payment, paystack, pharmacy, monkeypatch, include_reference,
):
    buyer, path, attempt = payment
    reference, amount = attempt["reference"], attempt["amount"]
    transaction_id = 123456789
    _, transactions = paystack
    transactions[reference] = {
        "id": transaction_id, "reference": reference, "amount": amount, "status": "success",
    }
    order_id = status(client, buyer)["id"]
    assert client.put(
        f"/admin/orders/{order_id}/status", headers=admin, json={"status": "Cancelled"},
    ).status_code == 200

    requests = []
    verify_transaction = pharmacy.httpx.get

    def get(url, *, headers, params=None):
        if url != "https://api.paystack.co/refund":
            requests.append("VERIFY")
            return verify_transaction(url, headers=headers)
        assert params == {"reference": reference}
        requests.append("LOOKUP")
        refund = {"transaction": transaction_id, "amount": amount, "status": "pending"}
        if include_reference:
            refund["transaction_reference"] = "different-reference"
        return httpx.Response(200, request=httpx.Request("GET", url), json={
            "status": True, "data": [refund],
        })

    def refund(url, *, headers, json):
        assert json == {"transaction": reference}
        requests.append("POST")
        return httpx.Response(200, request=httpx.Request("POST", url), json={
            "status": True, "data": {"status": "pending"},
        })

    monkeypatch.setattr(pharmacy.httpx, "get", get)
    monkeypatch.setattr(pharmacy.httpx, "post", refund)
    for _ in range(2):
        response = client.post(f"{path}/verify", headers=buyer, params={"reference": reference})
        assert response.status_code == 200
        assert response.json()["order"]["payment_status"] == "Paid"
    assert requests == ["VERIFY", "POST", "VERIFY", "LOOKUP"]
