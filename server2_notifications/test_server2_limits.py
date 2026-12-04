import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["NOTIFY_PER_IP_PER_MIN"] = "3"
os.environ["DISABLE_BACKGROUND"] = "1"
import app as notify


def test_notify_routes_are_rate_limited_per_ip():
    c = notify.app.test_client()
    h = {"X-Forwarded-For": "7.7.7.7"}
    codes = [c.post("/api/notify_anon_chat", json={"sender": "a", "message": "m"}, headers=h).status_code for _ in range(5)]
    assert codes[:3] == [200] * 3 and codes[3:] == [429] * 2
    assert c.get("/health").status_code == 200


def test_admin_key_when_configured(monkeypatch):
    monkeypatch.setenv("NOTIFY_ADMIN_KEY", "k")
    c = notify.app.test_client()
    assert c.post("/api/notify_admin_alert", json={}, headers={"X-Forwarded-For": "6.6.6.6"}).status_code == 403
    ok = c.post("/api/notify_admin_alert", json={}, headers={"X-Admin-Key": "k", "X-Forwarded-For": "6.6.6.5"})
    assert ok.status_code != 403
