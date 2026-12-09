from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import UUID


def test_unpaid_order_cannot_be_fulfilled(client, admin, order, pharmacy):
    _, order = order
    for source, target in (("Pending", "Processing"), ("Processing", "Shipped"), ("Shipped", "Delivered")):
        with pharmacy.Session(bind=pharmacy.engine) as db:
            db.get(pharmacy.models.Order, UUID(order["id"])).status = source
            db.commit()
        response = client.put(f"/admin/orders/{order['id']}/status", headers=admin, json={"status": target})
        assert response.status_code == 400
        assert "must be paid" in response.json()["detail"]
        assert client.get(f"/orders/{order['id']}", headers=admin).json()["status"] == source


def test_cancellation_restocks_once(client, admin, order, medicine):
    _, order = order
    path = f"/admin/orders/{order['id']}/status"
    item_path = f"/medicines/{medicine['id']}"
    assert client.get(item_path).json()["stock"] == medicine["stock"] - 1
    assert client.put(path, headers=admin, json={"status": "Cancelled"}).status_code == 200
    assert client.put(path, headers=admin, json={"status": "Cancelled"}).status_code == 400
    assert client.get(item_path).json()["stock"] == medicine["stock"]


def test_concurrent_checkout_cannot_oversell(client, admin, customer, medicine):
    path = f"/medicines/{medicine['id']}"
    assert client.put(path, headers=admin, json={"stock": 1}).status_code == 200
    buyers = [customer("buyer-one"), customer("buyer-two")]
    for buyer in buyers:
        response = client.post("/cart", headers=buyer, json={"medicine_id": medicine["id"], "quantity": 1})
        assert response.status_code == 200

    start = Barrier(2, timeout=10)

    def checkout(buyer):
        start.wait()
        return client.post("/checkout", headers=buyer, json={"delivery_address": "123 Test Street"})

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(checkout, buyers))

    assert sorted(response.status_code for response in responses) == [200, 400]
    assert client.get(path).json()["stock"] == 0
    assert len(client.get("/admin/orders", headers=admin).json()) == 1


def test_cannot_delete_medicine_in_order(client, admin, order, medicine):
    _, order = order
    path = f"/medicines/{medicine['id']}"
    response = client.delete(path, headers=admin)
    assert response.status_code == 409
    assert "appears in an order" in response.json()["detail"]
    assert client.get(path).status_code == 200
    assert client.get(f"/orders/{order['id']}", headers=admin).json()["items"][0]["medicine_id"] == medicine["id"]


def test_delete_medicine_only_in_cart(client, admin, customer, medicine):
    buyer = customer()
    assert client.post("/cart", headers=buyer, json={
        "medicine_id": medicine["id"], "quantity": 1,
    }).status_code == 200
    path = f"/medicines/{medicine['id']}"
    assert client.delete(path, headers=admin).status_code == 200
    assert client.get(path).status_code == 404
    assert client.get("/cart", headers=buyer).json()["cart"] == []
