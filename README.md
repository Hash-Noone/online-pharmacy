# PharmaHub (Online Pharmacy)

## Overview

PharmaHub is a storefront and admin dashboard for an over-the-counter pharmacy. Shoppers can browse medicines, place orders, and pay through Paystack. Pharmacy staff can manage stock and track orders from the same application.

## Problem Statement

Shoppers need to see what is in stock and check whether their order was paid for and shipped. Pharmacy staff need to keep the catalog current and distinguish orders that are ready to fulfill from those still awaiting payment.

**Key Features**

**Storefront**

- Search the medicine catalog and filter it by category.
- Create an account, manage a cart, and check out with a delivery address. Checkout includes VAT and a flat delivery fee.
- Pay through Paystack and view payment and delivery status in a sortable order history.

**Administration**

- Manage medicines and stock, and create additional admin accounts.
- Review orders and update fulfillment status. Orders must be paid before they can move into fulfillment.
- See paid-order totals, low-stock medicines, and best sellers.

## Tech Stack

- Frontend: HTML, CSS, and vanilla JavaScript
- Backend: Python, FastAPI, and Uvicorn
- Database: PostgreSQL and SQLAlchemy
- Payments: Paystack hosted checkout and webhooks
- Tests: pytest and Node.js for frontend regression checks

**Run locally**

From the repository root, with Python 3.12 and Docker Compose:

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
docker compose up -d db
cp .env.example .env
```

The example `DATABASE_URL` matches the Compose database. Generate a value for `JWT_SECRET_KEY` with `python -c "import secrets; print(secrets.token_hex(32))"` and set `PAYSTACK_SECRET_KEY` to your Paystack test secret key. To seed the first admin, set both `ADMIN_USERNAME` and `ADMIN_PASSWORD` before starting the app. Keep `.env` out of version control.

```sh
uvicorn app.main:app --port 8000
```

Open [the storefront](http://localhost:8000/) or [the interactive API docs](http://localhost:8000/docs). For a smoke check, run `curl --fail http://localhost:8000/medicines`.

**Run tests**

With Node.js available and the Compose database running:

```sh
python -m pip install -r requirements-dev.txt
TEST_DATABASE_URL=postgresql+psycopg2://pharmahub:pharmahub@localhost:5432/pharmahub python -m pytest
```

Use a disposable PostgreSQL database. The tests create and drop a dedicated schema and mock Paystack calls.

## Deployment

The repo supports a single web service backed by PostgreSQL. The included `Procfile` starts Uvicorn; the [deployment guide](README_DEPLOY.md) explains how to deploy on a host such as Render or Railway. No live instance is documented in this repo.

Set `PUBLIC_BASE_URL` to the deployed origin and configure Paystack to send webhooks to `/payments/paystack/webhook` on that origin. See [.env.example](.env.example) for configuration and the deployment guide for setup and existing database upgrade notes.

## Architecture & Design Decisions

- FastAPI serves the static frontend under `/frontend` and exposes the API on the same origin. The frontend uses relative API paths, so the default setup does not need CORS.
- The API also provides `GET /medicines/search` for filtering by name, category, price range, and stock availability.
- Customers and admins share a login endpoint but use role-scoped bearer tokens. Customer order history is scoped to the signed-in customer.
- Checkout saves item names and prices with the order so past purchases do not change when the catalog is edited. It updates stock in the same database transaction.
- Order fulfillment and payment status are tracked separately. The browser return flow verifies the Paystack transaction, and webhooks let the app record payment even if the shopper does not return.

## Current Status

The storefront, admin dashboard, and API are implemented. Automated tests cover order flows, payment reconciliation with mocked Paystack calls, and frontend rendering.

The catalog is limited to over-the-counter medicines. There is no prescription workflow.

## Future Improvements

- Add Alembic migrations for database upgrades instead of relying on startup table creation.

## Why This Project Exists

PharmaHub brings catalog browsing, inventory, payments, and fulfillment into one small application. It shows how a shopper’s checkout and payment become an order pharmacy staff can act on.

## Author

Originally built by Moikpe, with subsequent contributions from [Hash-Noone](https://github.com/Hash-Noone).
