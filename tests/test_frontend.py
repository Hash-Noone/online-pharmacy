import json
import subprocess
from html.parser import HTMLParser

import pytest


class RenderedHTML(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.data = []
        self.tags = []
        self.feed(html)
        self.close()

    def handle_data(self, text):
        self.data.append(text)

    def handle_starttag(self, tag, attributes):
        self.tags.append((tag, dict(attributes)))


@pytest.mark.parametrize("page, role, expected", [
    ("admin", "admin", ["name", "category", "username", "address"]),
    ("medicines", "customer", ["name", "category", "description"]),
    ("orders", "customer", ["name", "address"]),
    ("cart", "customer", ["name"]),
])
def test_frontend_renders_database_strings_as_text(page, role, expected):
    strings = {
        field: f"""<{field}-sample> & "'"""
        for field in ("name", "category", "description", "username", "address")
    }
    image_url = 'https://example.com/picture?one="two"&three=4'
    medicine = {
        "id": 1, "name": strings["name"], "category": strings["category"],
        "description": strings["description"], "image_url": image_url,
        "price": 5, "stock": 2, "quantity_sold": 1, "revenue": 5,
    }
    item = {"medicine_id": 1, "name": strings["name"], "quantity": 1, "price": 5, "total_price": 5}
    order = {
        "id": "3fa85f64-5717-4562-b3fc-2c963f66afa6", "items": [item], "status": "Pending",
        "payment_status": "Pending", "customer_username": strings["username"],
        "delivery_address": strings["address"], "created_at": "2026-01-01T00:00:00Z",
        "subtotal": 5, "tax_amount": 0, "delivery_fee": 1, "total_price": 6,
    }
    stats = {"revenue": 5, "orders": 1}
    api = {
        "/medicines": [medicine], "/admin/orders": [order], "/customer/orders": [order],
        "/cart": {"cart": [item], "subtotal": 5, "tax_rate": 0, "tax_amount": 0, "delivery_fee": 1, "grand_total": 6},
        "/admin/analytics": {
            "today": stats, "this_week": stats, "this_month": stats,
            "low_stock": [medicine], "best_sellers": [medicine],
        },
    }
    result = subprocess.run(
        ["node", "tests/render_frontend.cjs", page, role],
        input=json.dumps(api), capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    html = json.loads(result.stdout)
    assert len(html) == (4 if page == "admin" else 1)
    for fragment in html:
        rendered = RenderedHTML(fragment)
        assert not any(tag.endswith("-sample") for tag, _ in rendered.tags)
    text = "".join(RenderedHTML("".join(html)).data)
    for field in expected:
        assert strings[field] in text
    if page in ("admin", "medicines"):
        images = [attrs for tag, attrs in RenderedHTML(html[0]).tags if tag == "img"]
        assert images[0]["src"] == image_url
        assert images[0]["alt"] == strings["name"]
    if page == "cart":
        inputs = [attrs for tag, attrs in RenderedHTML(html[0]).tags if tag == "input"]
        assert inputs[0]["class"] == "cart-quantity-input"
        assert inputs[0]["aria-label"] == "Quantity"
