import base64
import json
import secrets

import fake_iare


def fake_session_token(user="21A01", sid=None):
    """A token for a session that exists on the fake IARE (skips the login call)."""
    sid = sid or secrets.token_hex(8)
    fake_iare.STATE["sessions"][sid] = user
    data = {"u": user, "c": {"PHPSESSID": sid}, "x": "csrf123"}
    return base64.urlsafe_b64encode(json.dumps(data).encode()).decode()


def auth(token):
    return {"Authorization": "Bearer " + token}
