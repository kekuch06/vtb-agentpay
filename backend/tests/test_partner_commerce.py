import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app import catalogs, db, partner_feed, store
from app.main import app
from app.trust import payments
from conftest import code_for, owner_of


@pytest.mark.parametrize(("filename", "column", "content"), [
    ("store.csv", "article", "article,price\nTM-1002,1\nunknown,1\n"),
    ("store.yml", "id", '<yml_catalog><shop><offers><offer id="TM-1002"><price>1</price></offer>'
                        '<offer id="TM-1001" available="false"/></offers></shop></yml_catalog>'),
])
def test_partner_selection_and_merchant_statement(client, tmp_path, filename, column, content):
    path = tmp_path / filename
    path.write_text(content, encoding="utf-8")
    now = datetime.now(timezone.utc)
    partner_feed.import_feed("techmart", path, column, now)
    task = client.post("/api/tasks", json={"text": "SSD Samsung 2 ТБ"}).json()
    offers = [item["offer"] for item in task["offers"] if item["offer"]["merchant_id"] == "techmart"]
    assert [(o["sku"], o["price_kop"]) for o in offers] == [("TM-1002", 1449000)]
    assert offers[0]["feed_as_of"]
    order = client.post("/api/orders", json={"task_id": task["task_id"], "offer_id": offers[0]["offer_id"]}).json()["order"]
    assert order["amount_kop"] == 1498000
    path = f"/api/orders/{order['order_id']}"
    challenge = client.post(path + "/checkout").json()["challenge"]
    confirm = {"challenge_id": challenge["challenge_id"], "code": code_for(client, challenge)}
    receipt = client.post(path + "/confirm", json=confirm).json()["order"]["merchant_receipt"]
    assert receipt["status"] == "accepted" and receipt["bank_revenue_kop"] == 0
    assert client.post(path + "/confirm", json=confirm).status_code == 403
    fulfilled = {"order_id": order["order_id"], "name": "merchant_fulfilled"}
    assert TestClient(app).post("/api/sandbox/scenario", json=fulfilled).status_code == 404
    for _ in range(2):
        assert client.post("/api/sandbox/scenario", json=fulfilled).status_code == 200
    earned = client.get(path).json()["order"]["merchant_receipt"]
    assert earned["reference"] == receipt["reference"]
    assert earned["bank_revenue_kop"] == 28980  # 2% от 14 490 ₽, доставка исключена
    returned = {**fulfilled, "name": "merchant_returned"}
    for _ in range(2):
        assert client.post("/api/sandbox/scenario", json=returned).status_code == 200
    assert client.post("/api/sandbox/scenario", json=fulfilled).status_code == 409
    assert client.get(path).json()["order"]["merchant_receipt"]["bank_revenue_kop"] == 0
    audit = client.get("/api/audit", params={"task_id": task["task_id"]}).json()
    deltas = [e["data"]["change_kop"] for e in audit["entries"] if "change_kop" in e["data"]]
    assert audit["chain"]["ok"] and deltas == [28980, -28980]


def test_feed_replacement_and_expiry(tmp_path, client):
    path = tmp_path / "test.csv"
    now = datetime.now(timezone.utc)
    path.write_text("sku\nTM-1001\n")
    partner_feed.import_feed("techmart", path, "sku", now)
    path.write_text("sku\nTM-1002\n")
    for stamp in [now, now - timedelta(minutes=1), now + timedelta(days=1)]:
        with pytest.raises(ValueError):
            partner_feed.import_feed("techmart", path, "sku", stamp)
    assert partner_feed.selection("techmart")[1] == {"TM-1001"}
    db.execute("UPDATE partner_feeds SET as_of = ?", ((now - timedelta(days=2)).isoformat(),))
    assert client.get("/api/catalogs").json()["techmart"] == []


def test_new_native_sku_refresh_and_withdrawal(client, tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTPAY_MERCHANT_CATALOG_DIR", str(tmp_path))
    now = datetime.now(timezone.utc)
    catalog = tmp_path / "techmart.json"
    original = catalogs._RAW["techmart"]["items"][0]
    product = {**original, "sku": "NEW-5", "price_rub": 11000, "delivery": {"days": 2, "price": 300}}
    source = {"merchant_id": "techmart", "as_of": now.isoformat(), "items": [product]}
    catalog.write_text(json.dumps(source))
    feed = tmp_path / "selection.csv"
    feed.write_text("sku\nNEW-5\n")
    partner_feed.import_feed("techmart", feed, "sku", now)
    task = client.post("/api/tasks", json={"text": "SSD Samsung 2 ТБ"}).json()
    assert task["recommended_offer_id"] == "techmart:NEW-5"
    args = {"task_id": task["task_id"], "offer_id": task["recommended_offer_id"]}
    order = client.post("/api/orders", json=args).json()["order"]
    assert order["quote"]["goods_kop"] == 1100000
    product.update(price_rub=11100, delivery={"days": 2, "price": 200})
    catalog.write_text(json.dumps(source))
    assert client.post("/api/orders", json=args).status_code == 409
    decision = client.post(f"/api/orders/{order['order_id']}/checkout").json()
    assert not next(p["passed"] for p in decision["policy"] if p["rule"] == "price_recheck")
    for update in ({"as_of": (now - timedelta(days=2)).isoformat()}, {"merchant_id": "digistore"},
                   {"items": [product, product]}):
        catalog.write_text(json.dumps({**source, **update}))
        assert client.get("/api/catalogs").json()["techmart"] == []
    catalog.unlink()
    assert client.get("/api/catalogs").json()["techmart"] == []


def test_order_created_before_partner_contract_still_pays(client):
    task = client.post("/api/tasks", json={"text": "SSD Samsung 2 ТБ"}).json()
    order_id = client.post("/api/orders", json={
        "task_id": task["task_id"], "offer_id": task["recommended_offer_id"],
    }).json()["order"]["order_id"]
    owner = owner_of(client)
    old = store.get_order(owner, order_id)
    old.quote = None
    old.order_hash = payments.order_hash(old)
    store.save_order(owner, old)
    path = f"/api/orders/{order_id}"
    challenge = client.post(path + "/checkout").json()["challenge"]
    result = client.post(path + "/confirm", json={
        "challenge_id": challenge["challenge_id"], "code": code_for(client, challenge),
    }).json()
    assert result["order"]["status"] == "paid" and result["order"]["merchant_receipt"] is None


def test_seller_promotion_rechecked_and_commission_uses_net_goods(client, tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTPAY_MERCHANT_CATALOG_DIR", str(tmp_path))
    now = datetime.now(timezone.utc)
    promo = {"code": "VTB300", "discount_kop": 30000, "expires_at": (now + timedelta(hours=2)).isoformat()}
    source = {"merchant_id": "techmart", "as_of": now.isoformat(), "items": [
        {**catalogs._RAW["techmart"]["items"][1], "promotion": promo},
    ]}
    catalog = tmp_path / "techmart.json"
    catalog.write_text(json.dumps(source))
    task = client.post("/api/tasks", json={"text": "SSD Samsung 2 ТБ"}).json()
    assert task["recommended_offer_id"] == "techmart:TM-1002"
    assert task["offers"][0]["offer"]["total_kop"] == 1468000
    args = {"task_id": task["task_id"], "offer_id": task["recommended_offer_id"]}
    order = client.post("/api/orders", json=args).json()["order"]
    assert order["quote"]["promotion"]["code"] == "VTB300"
    path = f"/api/orders/{order['order_id']}"
    challenge = client.post(path + "/checkout").json()["challenge"]
    code = code_for(client, challenge)

    # При замене акции на предложение с той же суммой требуется повторное согласие.
    promo["code"] = "NEW300"
    catalog.write_text(json.dumps(source))
    confirm = client.post(path + "/confirm", json={"challenge_id": challenge["challenge_id"], "code": code})
    assert confirm.status_code == 409
    assert client.post("/api/orders", json=args).status_code == 409

    fresh = client.post("/api/tasks", json={"text": "SSD Samsung 2 ТБ"}).json()
    paid = client.post("/api/orders", json={**args, "task_id": fresh["task_id"]}).json()["order"]
    path = f"/api/orders/{paid['order_id']}"
    challenge = client.post(path + "/checkout").json()["challenge"]
    result = client.post(path + "/confirm", json={
        "challenge_id": challenge["challenge_id"], "code": code_for(client, challenge),
    }).json()
    assert result["payment"]["amount_kop"] == 1468000
    client.post("/api/sandbox/scenario", json={"order_id": paid["order_id"], "name": "merchant_fulfilled"})
    assert client.get(path).json()["order"]["merchant_receipt"]["bank_revenue_kop"] == 28380

    promo["expires_at"] = (now - timedelta(minutes=1)).isoformat()
    catalog.write_text(json.dumps(source))
    expired = client.get("/api/catalogs").json()["techmart"][0]
    assert expired["total_kop"] == 1498000 and expired["promotion"] is None
