import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["AI_PER_IP_PER_MIN"] = "3"
import app as ai


def test_chatbot_is_rate_limited_and_input_capped(monkeypatch):
    seen = {}
    monkeypatch.setattr(ai, "call_ai_with_fallback", lambda sp, h, user_msg="", user_data=None: seen.setdefault("m", user_msg) and {"success": True, "reply": "hi"})
    c = ai.app.test_client()
    codes = [c.post("/chatbot", json={"message": "x" * 50000}, headers={"X-Forwarded-For": "9.9.9.9"}).status_code for _ in range(5)]
    assert codes[:3] == [200, 200, 200] and codes[3:] == [429, 429]
    assert len(seen["m"]) <= ai.MAX_MESSAGE_CHARS
    assert c.get("/health").status_code == 200         # health is never limited
    assert c.post("/chatbot", json={"message": "hi"}, headers={"X-Forwarded-For": "8.8.8.8"}).status_code == 200
