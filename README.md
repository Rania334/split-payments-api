# Split payments API

One order, paid in several parts: some by card, some in cash. It is built with FastAPI and SQLAlchemy.

The hard part of payments is what happens when requests repeat, arrive together or go missing, so that is what this project handles and tests. The card provider is a pretend one, so no account or real money is involved.

## What can go wrong, and what happens

| Problem | What the API does |
|---|---|
| Two people pay the last of the balance at once | One database update claims the money and checks the limit, so only one succeeds |
| The app sends the same payment twice | The idempotency key returns the first payment, and the card is charged once |
| The provider sends the same webhook twice | Each event is stored, so the repeat does nothing |
| A "failed" event arrives after "paid" | A payment can leave "pending" only once, so it stays paid |
| Someone forges or edits a webhook | The HMAC signature fails and it is rejected |
| Someone resends an old webhook | Anything older than five minutes is rejected |
| A webhook never arrives | Reconciliation compares both sides and fixes pending payments |
| Both sides are final but disagree | It is listed for a person to review, never changed automatically |
| A card is declined | Its share of the balance becomes free again |

Amounts are whole cents, so there are no rounding errors.

## Run it

```bash
pip install -r requirements.txt
python -m pytest -q

export WEBHOOK_SECRET=change-me STAFF_KEY=change-me-too
uvicorn --factory payments.api:from_env
```

Then open http://localhost:8000/docs.

| Route | Use |
|---|---|
| `POST /orders` | Create an order |
| `GET /orders/{id}` | See what is paid, pending and left |
| `POST /orders/{id}/payments` | Pay part of it. Needs an `Idempotency-Key` header |
| `POST /orders/{id}/payments/{id}/confirm-cash` | Staff confirm the cash arrived |
| `POST /orders/{id}/payments/{id}/cancel-cash` | Staff cancel a cash payment |
| `POST /webhooks/provider` | Card results from the provider |
| `POST /admin/reconcile` | Compare our records with the provider's |

## Where the code is

- `payments/service.py`: the payment rules
- `payments/provider.py`: the pretend provider and webhook signatures
- `payments/models.py`: the tables
- `payments/api.py`: the routes

The tests include 12 payments sent at the same moment. Removing the balance check or the "only once" check makes them fail.

## Limits

It is a demo. Customer accounts and refunds are not included, so anyone who can reach the API can create and read orders. The tests run on SQLite. The pretend provider keeps charges in memory, so they are lost on restart.

MIT licence.

---

More of my work: [rania334.github.io/portfolio](https://rania334.github.io/portfolio/)
