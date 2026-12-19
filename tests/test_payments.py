from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from payments.api import create_app
from payments.provider import FakeProvider, sign

STAFF = {"X-Staff-Key": "staff-test-key"}


@pytest.fixture
def provider():
    return FakeProvider("test-secret")


@pytest.fixture
def client(tmp_path, provider):
    app = create_app(f"sqlite:///{tmp_path / 'test.db'}", provider, "staff-test-key")
    with TestClient(app) as c:
        yield c
    app.state.sessions.kw["bind"].dispose()


def order(client, total=10_000):
    return client.post("/orders", json={"total_cents": total}).json()["id"]


def pay(client, oid, method, amount, key="key-00001"):
    return client.post(f"/orders/{oid}/payments", json={"method": method, "amount_cents": amount},
                       headers={"Idempotency-Key": key})


def send(client, event):
    body, headers = event
    return client.post("/webhooks/provider", content=body, headers=headers)


def read(client, oid):
    return client.get(f"/orders/{oid}").json()


def test_card_and_cash_together_pay_an_order(client, provider):
    oid = order(client)
    card = pay(client, oid, "card", 7_000, "card-0001").json()
    cash = pay(client, oid, "cash", 3_000, "cash-0001").json()
    assert (read(client, oid)["left_cents"], read(client, oid)["status"]) == (0, "unpaid")

    assert send(client, provider.finish(card["provider_ref"])).json() == {"result": "applied"}
    assert read(client, oid)["status"] == "partly_paid"
    client.post(f"/orders/{oid}/payments/{cash['id']}/confirm-cash", headers=STAFF)
    assert read(client, oid)["status"] == "paid"


def test_cannot_pay_more_than_the_total(client):
    oid = order(client)
    assert pay(client, oid, "cash", 6_000, "first-001").status_code == 201
    assert pay(client, oid, "cash", 6_000, "second-01").status_code == 409
    assert read(client, oid)["pending_cents"] == 6_000


def test_failed_card_frees_the_balance(client, provider):
    oid = order(client)
    ref = pay(client, oid, "card", 10_000).json()["provider_ref"]
    send(client, provider.finish(ref, success=False))
    assert read(client, oid)["left_cents"] == 10_000
    assert pay(client, oid, "card", 10_000, "another-1").status_code == 201


def test_retrying_a_request_charges_once(client, provider):
    oid = order(client)
    first, again = (pay(client, oid, "card", 4_000).json() for _ in range(2))
    assert first == again and len(provider.charges) == 1
    assert pay(client, oid, "card", 5_000).status_code == 422   # same key, different payment


def test_same_webhook_twice_counts_once(client, provider):
    oid = order(client)
    event = provider.finish(pay(client, oid, "card", 4_000).json()["provider_ref"])
    assert [send(client, event).json()["result"] for _ in range(2)] == ["applied", "duplicate"]
    assert read(client, oid)["paid_cents"] == 4_000


def test_late_failure_cannot_undo_a_paid_charge(client, provider):
    oid = order(client)
    ref = pay(client, oid, "card", 4_000).json()["provider_ref"]
    late = provider.finish(ref, success=False)
    send(client, provider.finish(ref, success=True))
    assert send(client, late).json()["result"] == "ignored"
    assert read(client, oid)["paid_cents"] == 4_000


def test_forged_changed_or_old_webhooks_are_rejected(client, provider):
    oid = order(client)
    body, headers = provider.finish(pay(client, oid, "card", 4_000).json()["provider_ref"])
    assert send(client, (body, {**headers, "X-Signature": "0" * 64})).status_code == 401
    assert send(client, (body, {**headers, "X-Signature": "x"})).status_code == 401
    assert send(client, (body.replace(b"4000", b"9000"), headers)).status_code == 401
    old = int(headers["X-Timestamp"]) - 3_600
    stale = {"X-Timestamp": str(old), "X-Signature": sign("test-secret", body, old)}
    assert send(client, (body, stale)).status_code == 401
    assert read(client, oid)["paid_cents"] == 0


def test_signed_webhook_with_the_wrong_amount_is_rejected(client, provider):
    oid = order(client)
    ref = pay(client, oid, "card", 4_000).json()["provider_ref"]
    provider.charges[ref]["amount_cents"] = 1
    assert send(client, provider.finish(ref)).status_code == 422
    assert read(client, oid)["paid_cents"] == 0


def test_cash_needs_staff_and_settles_once(client):
    oid = order(client)
    url = f"/orders/{oid}/payments/{pay(client, oid, 'cash', 4_000).json()['id']}"
    assert client.post(f"{url}/confirm-cash").status_code == 401
    assert client.post(f"{url}/confirm-cash", headers=STAFF).status_code == 200
    assert client.post(f"{url}/confirm-cash", headers=STAFF).status_code == 200   # a double click is harmless
    assert client.post(f"{url}/cancel-cash", headers=STAFF).status_code == 409


def test_staff_cannot_mark_a_card_as_paid(client):
    oid = order(client)
    pid = pay(client, oid, "card", 4_000).json()["id"]
    assert client.post(f"/orders/{oid}/payments/{pid}/confirm-cash", headers=STAFF).status_code == 409


def test_simultaneous_payments_never_exceed_the_total(client):
    oid = order(client)
    with ThreadPoolExecutor(12) as pool:
        codes = list(pool.map(lambda i: pay(client, oid, "cash", 3_000, f"racer-{i:03}").status_code, range(12)))
    assert codes.count(201) == 3 and codes.count(409) == 9
    assert read(client, oid)["pending_cents"] == 9_000


@pytest.mark.parametrize("amount", [10_000, 2_000])   # twins lose at the balance check, or at the unique key
def test_simultaneous_retries_charge_once(client, provider, amount):
    oid = order(client)
    with ThreadPoolExecutor(8) as pool:
        ids = {r.json()["id"] for r in pool.map(lambda _: pay(client, oid, "card", amount), range(8))}
    assert len(ids) == 1 and len(provider.charges) == 1
    assert read(client, oid)["pending_cents"] == amount


def test_same_webhook_delivered_at_the_same_time_counts_once(client, provider):
    oid = order(client)
    event = provider.finish(pay(client, oid, "card", 4_000).json()["provider_ref"], success=False)
    with ThreadPoolExecutor(6) as pool:
        results = [r.json()["result"] for r in pool.map(lambda _: send(client, event), range(6))]
    assert results.count("applied") == 1
    assert read(client, oid)["left_cents"] == 10_000


def test_provider_crash_is_finished_by_a_retry(client, provider, monkeypatch):
    oid = order(client)
    with monkeypatch.context() as m:
        m.setattr(provider, "create_charge", lambda *a, **k: (_ for _ in ()).throw(ConnectionError()))
        with pytest.raises(ConnectionError):
            pay(client, oid, "card", 4_000)
    assert len(client.post("/admin/reconcile", headers=STAFF).json()["needs_review"]) == 1
    assert pay(client, oid, "card", 4_000).json()["provider_ref"]
    assert read(client, oid)["pending_cents"] == 4_000


def test_reconcile_fixes_a_lost_webhook(client, provider):
    oid = order(client)
    part = pay(client, oid, "card", 4_000).json()
    provider.finish(part["provider_ref"])   # the webhook never arrives
    assert read(client, oid)["paid_cents"] == 0
    report = client.post("/admin/reconcile", headers=STAFF).json()
    assert report == {"fixed": [part["id"]], "needs_review": [], "balance_errors": []}
    assert read(client, oid)["paid_cents"] == 4_000


def test_reconcile_asks_a_person_when_both_sides_are_final(client, provider):
    oid = order(client)
    part = pay(client, oid, "card", 4_000).json()
    send(client, provider.finish(part["provider_ref"]))
    provider.charges[part["provider_ref"]]["status"] = "failed"
    report = client.post("/admin/reconcile", headers=STAFF).json()
    assert report["needs_review"] == [part["id"]] and report["fixed"] == []
    assert read(client, oid)["paid_cents"] == 4_000


@pytest.mark.parametrize("amount", [0, -5, 10.5, "100"])
def test_bad_amounts_are_rejected(client, amount):
    assert pay(client, order(client), "cash", amount).status_code == 422
