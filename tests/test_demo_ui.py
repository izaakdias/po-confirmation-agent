from __future__ import annotations

from fastapi.testclient import TestClient

from poagent.demo_ui import DemoSession, create_ui_app


def test_demo_inbox_end_to_end() -> None:
    session = DemoSession()
    try:
        client = TestClient(create_ui_app(session))
        assert "PO confirmations" in client.get("/").text
        run = {i: client.post(f"/ui/items/{i}/process", json={}).json() for i in ("clean", "variance", "remark", "sender")}
        assert run["clean"]["run"]["decision"] == "auto_confirm" and len(run["clean"]["confirmations"]) == 1
        assert set(run["variance"]["approval"]["reasons"]) == {"price_variance", "qty_variance"}
        assert run["remark"]["approval"]["primary_reason"] == "unreconciled_remark"
        assert run["sender"]["approval"]["primary_reason"] == "supplier_mismatch"
        assert all(not run[i]["confirmations"] and not run[i]["shipments"] for i in ("variance", "remark", "sender"))

        first = client.post("/ui/items/variance/decision", json={"decision": "approve"}).json()
        second = client.post("/ui/items/variance/decision", json={"decision": "approve"}).json()
        assert (first["http_status"], second["http_status"]) == (200, 409)
        assert len(second["item"]["confirmations"]) == 1 and len(second["item"]["shipments"]) == 1
        assert second["item"]["confirmations"][0]["lines"][0]["unit_price"] == 4.10

        client.post("/ui/reset")
        assert all(i["run"] is None and not i["confirmations"] for i in client.get("/ui/items").json()["items"])
    finally:
        session.close()
