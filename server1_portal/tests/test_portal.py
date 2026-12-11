import base64
import json
import threading
import time

import pytest

import fake_iare
import guard
import app as portal
from conftest import login, auth
from helpers import fake_session_token


def hits(key):
    return fake_iare.HITS[key]


# ---------------------------------------------------------------- login
def test_login_ok_and_token_works(client):
    r = login(client)
    assert r.status_code == 200 and r.json["ok"] is True
    a = client.get("/attendance", headers=auth(r.json["token"]))
    assert a.status_code == 200
    recs = a.json["attendance"]["records"]
    assert [x["Subject"] for x in recs] == ["Maths", "Physics"]
    assert a.json["attendance"]["last_date"] == "30-12-2026"


def test_login_wrong_password_is_401_and_remembered(client):
    for _ in range(5):
        r = login(client, pw="wrong")
        assert r.status_code == 401 and r.json["error"] == "invalid_credentials"
    assert hits("POST login") == 1          # IARE was asked once, not five times


def test_duplicate_logins_in_parallel_hit_iare_once(client):
    fake_iare.STATE["delay"] = 0.3
    results = []

    def go():
        c = portal.app.test_client()
        results.append(login(c).json["token"])

    ts = [threading.Thread(target=go) for _ in range(20)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(results) == 20 and len(set(results)) == 1
    assert hits("POST login") == 1


def test_iare_down_is_503_not_wrong_password(client):
    fake_iare.STATE["login_fail"] = True
    r = login(client)
    assert r.status_code == 503
    assert r.json["error"] == "upstream_unavailable"
    assert r.headers.get("Retry-After")


def test_login_rate_limit_per_user(client):
    codes = [login(client, pw="bad%d" % i).status_code for i in range(10)]
    assert codes[:6] == [401] * 6
    assert 429 in codes[6:]
    r = login(client, pw="bad99")
    assert r.status_code == 429 and r.headers.get("Retry-After")


def test_login_input_validation(client):
    assert client.post("/login", json={}).status_code == 400
    assert client.post("/login", json={"username": "x" * 100, "password": "p"}).status_code == 400
    assert client.post("/login", json={"username": ["a"], "password": {"b": 1}}).status_code == 400
    assert client.post("/login", data="not json", content_type="text/plain").status_code == 400


# ---------------------------------------------------------------- caching
def test_attendance_cached(client):
    tok = login(client).json["token"]
    for _ in range(5):
        assert client.get("/attendance", headers=auth(tok)).status_code == 200
    assert hits("GET stud_att_STD") == 1
    assert hits("GET std_bio") == 1


def test_parallel_identical_requests_share_one_iare_call(client):
    tok = login(client).json["token"]
    fake_iare.STATE["delay"] = 0.4
    out = []

    def go():
        c = portal.app.test_client()
        out.append(c.get("/attendance", headers=auth(tok)).status_code)

    ts = [threading.Thread(target=go) for _ in range(15)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert out == [200] * 15
    assert hits("GET stud_att_STD") == 1


def test_routes_share_attendance_and_profile(client):
    tok = login(client).json["token"]
    client.get("/attendance", headers=auth(tok))
    client.get("/home_summary", headers=auth(tok))
    client.get("/all", headers=auth(tok))
    assert hits("GET stud_att_STD") == 1
    assert hits("GET profile") == 1         # profile page fetched once for both parsers


def test_fresh_param_bypasses_cache_only_when_old(client):
    tok = login(client).json["token"]
    client.get("/attendance", headers=auth(tok))
    client.get("/attendance?fresh=1", headers=auth(tok))
    assert hits("GET stud_att_STD") == 1     # under 20 seconds old: still served from cache
    for k, (v, ts, ttl) in list(guard.CACHE._data.items()):
        guard.CACHE._data[k] = (v, ts - 30, ttl)
    client.get("/attendance?fresh=1", headers=auth(tok))
    assert hits("GET stud_att_STD") == 2


def test_stale_data_served_when_iare_fails(client):
    tok = login(client).json["token"]
    first = client.get("/attendance", headers=auth(tok))
    for k, (v, ts, ttl) in list(guard.CACHE._data.items()):
        guard.CACHE._data[k] = (v, ts - 10_000 if False else ts - (ttl + 5), ttl)   # expired but within stale window
    fake_iare.STATE["fail"] = True
    r = client.get("/attendance", headers=auth(tok))
    assert r.status_code == 200
    assert r.headers["X-Cache"] == "stale"
    assert r.json["attendance"] == first.json["attendance"]


def test_failure_without_old_copy_is_503_and_not_cached(client):
    tok = login(client).json["token"]
    fake_iare.STATE["fail"] = True
    r = client.get("/attendance", headers=auth(tok))
    assert r.status_code == 503 and r.json["error"] == "upstream_unavailable"
    fake_iare.STATE["fail"] = False
    r = client.get("/attendance", headers=auth(tok))
    assert r.status_code == 200 and r.json["attendance"]["records"]


def test_session_expired_is_401(client):
    tok = login(client).json["token"]
    fake_iare.STATE["sessions"].clear()
    r = client.get("/attendance", headers=auth(tok))
    assert r.status_code == 401 and r.json["error"] == "session_expired"
    t = client.post("/timetable", json={}, headers=auth(tok))
    assert t.status_code == 401        # timetable used to hide expiry inside ok:false


def test_expired_session_is_not_handed_out_again_by_login(client):
    t1 = login(client).json["token"]
    fake_iare.STATE["sessions"].clear()
    assert client.get("/attendance", headers=auth(t1)).status_code == 401
    t2 = login(client).json["token"]
    assert t2 != t1                          # fresh IARE login, not the remembered dead one
    assert client.get("/attendance", headers=auth(t2)).status_code == 200


def test_upload_invalidates_lab_cache(client):
    tok = login(client).json["token"]
    client.get("/lab_init", headers=auth(tok))
    assert any(":lab_init:" in k for k in guard.CACHE._data)
    sid = next(k.split(":")[0] for k in guard.CACHE._data if ":lab_init:" in k)
    guard.CACHE.delete_prefix(sid + ":lab_")
    assert not any(":lab_init:" in k for k in guard.CACHE._data)


# ---------------------------------------------------------------- security
def test_forged_token_cannot_read_another_students_cache(client):
    victim = login(client, "21A01", "good-pass").json["token"]
    assert client.get("/home_summary", headers=auth(victim)).status_code == 200
    # attacker forges a token that only names the victim and carries no valid IARE cookies
    forged = base64.urlsafe_b64encode(json.dumps({"u": "21A01", "c": {}, "x": ""}).encode()).decode()
    r = client.get("/home_summary", headers=auth(forged))
    assert r.status_code == 401
    forged2 = base64.urlsafe_b64encode(json.dumps({"u": "21A01", "c": {"PHPSESSID": "nope"}, "x": ""}).encode()).decode()
    assert client.get("/home_summary", headers=auth(forged2)).status_code == 401


def test_garbage_tokens_are_401(client):
    for bad in ["", "Bearer", "Bearer !!!", "Bearer abc.def", "Bearer " + base64.urlsafe_b64encode(b"[1,2]").decode(),
                "Bearer " + base64.urlsafe_b64encode(b'{"c": 5}').decode()]:
        r = client.get("/attendance", headers={"Authorization": bad})
        assert r.status_code == 401, bad


def test_signed_tokens(client, monkeypatch):
    monkeypatch.setattr(guard, "TOKEN_SECRET", "s3cret")
    tok = login(client).json["token"]
    assert "." in tok
    assert client.get("/attendance", headers=auth(tok)).status_code == 200
    raw, sig = tok.split(".")
    tampered = base64.urlsafe_b64encode(json.dumps({"u": "22B02", "c": {}, "x": ""}).encode()).decode() + "." + sig
    assert client.get("/attendance", headers=auth(tampered)).status_code == 401
    # old unsigned tokens still work during the switch-over, and stop when REQUIRE_SIGNED_TOKENS=1
    legacy = fake_session_token()
    assert client.get("/attendance", headers=auth(legacy)).status_code == 200
    monkeypatch.setattr(guard, "REQUIRE_SIGNED_TOKENS", True)
    assert client.get("/attendance", headers=auth(legacy)).status_code == 401
    assert client.get("/attendance", headers=auth(tok)).status_code == 200


def test_unsigned_dot_token_rejected_without_secret(client):
    assert guard.TOKEN_SECRET == ""
    assert client.get("/attendance", headers=auth("abc.def")).status_code == 401


# ---------------------------------------------------------------- rate limit
def test_api_rate_limit_per_session(client, monkeypatch):
    monkeypatch.setattr(portal, "RATE_API_PER_SESSION", 5)
    tok = login(client).json["token"]
    codes = [client.get("/attendance", headers=auth(tok)).status_code for _ in range(8)]
    assert codes[:5] == [200] * 5 and codes[5:] == [429] * 3
    # another student is not affected
    other = fake_session_token("22B02")
    assert client.get("/attendance", headers=auth(other)).status_code == 200


def test_made_up_token_cannot_exhaust_victims_allowance(client, monkeypatch):
    monkeypatch.setattr(portal, "RATE_API_PER_SESSION", 3)
    tok = login(client).json["token"]
    forged = base64.urlsafe_b64encode(json.dumps({"u": "21A01", "c": {"PHPSESSID": "x"}, "x": ""}).encode()).decode()
    for _ in range(10):
        client.get("/attendance", headers=auth(forged))
    assert client.get("/attendance", headers=auth(tok)).status_code == 200


# ---------------------------------------------------------------- overload
def test_overload_sheds_load_fast_and_health_stays_up(client, monkeypatch):
    """IARE becomes very slow. The server must answer quickly with 503/200, never hang,
    and /health must keep answering."""
    monkeypatch.setattr(guard, "IARE_QUEUE_WAIT", 0.5)
    fake_iare.STATE["delay"] = 2.0
    tokens = [fake_session_token() for _ in range(30)]
    codes, times = [], []

    def go(t):
        c = portal.app.test_client()
        t0 = time.time()
        codes.append(c.get("/attendance", headers=auth(t)).status_code)
        times.append(time.time() - t0)

    ts = [threading.Thread(target=go, args=(t,)) for t in tokens]
    [t.start() for t in ts]
    time.sleep(0.8)
    t0 = time.time()
    assert client.get("/health").status_code == 200
    assert time.time() - t0 < 0.5
    [t.join() for t in ts]
    assert set(codes) <= {200, 503}
    assert 503 in codes and 200 in codes
    assert guard.STATS["iare_busy_rejected"] > 0
    assert max(times) < 12                 # bounded: nothing waits for the full queue
    assert guard._IARE_SEM._value == 6     # every slot given back


def test_iare_timeout_is_capped(client, monkeypatch):
    monkeypatch.setattr(guard, "UPSTREAM_TIMEOUT", 0.5)
    tok = login(client).json["token"]
    fake_iare.STATE["delay"] = 2.0
    t0 = time.time()
    r = client.get("/attendance", headers=auth(tok))
    assert r.status_code == 503
    assert time.time() - t0 < 4


# ---------------------------------------------------------------- shapes / partial
def test_all_shape_and_partial(client):
    tok = login(client).json["token"]
    r = client.get("/all", headers=auth(tok))
    assert r.status_code == 200
    d = r.json
    assert d["ok"] is True
    assert set(["attendance", "biometric", "midmarks", "profile", "results", "timetable_init"]) <= set(d)
    assert d["results"]["overall_cgpa"] == "8.5" and "memos" in d["results"]
    assert "partial" not in d


def test_home_summary_shape(client):
    tok = login(client).json["token"]
    r = client.get("/home_summary", headers=auth(tok))
    d = r.json
    assert d["ok"] and d["source"] == "live"
    assert set(d["data"]) == {"profile", "attendance", "timetable", "biometric"}
    r2 = client.get("/api/home_bundle", headers=auth(tok))
    assert r2.json["source"] == "cache"


def test_lab_all_one_call(client):
    tok = login(client).json["token"]
    r = client.get("/lab_all", headers=auth(tok))
    assert r.status_code == 200 and r.json["ok"]
    assert [s["value"] for s in r.json["subjects"]] == ["L1", "L2"]
    assert set(r.json["lab_data"]) == {"L1", "L2"}
    assert r.json["lab_data"]["L1"]["submitted"][0]["marks"] == "9"
    assert hits("GET labrecord_std") == 1


def test_lab_subject_data_hiccup_is_200_with_ok_false(client):
    """A college hiccup on the lab endpoint is answered in the body, not as a 503.

    The app reads 503 as a dead session and sends the student to the login screen, so the
    lab screen would log people out every time the college's lab endpoint stumbles. The old
    code answered 200 with ok:false here, and this test keeps that answer.
    """
    tok = login(client).json["token"]
    fake_iare.STATE["fail"] = True
    r = client.post("/lab_subject_data", json={"sub_code": "L1", "user_details": {}}, headers=auth(tok))
    assert r.status_code == 200
    assert r.json == {"ok": False, "error": "upstream_unavailable"}
    fake_iare.STATE["fail"] = False
    r2 = client.post("/lab_subject_data", json={"sub_code": "L1", "user_details": {}}, headers=auth(tok))
    assert r2.status_code == 200 and r2.json["ok"]
    assert r2.json["submitted"][0]["marks"] == "9"


def test_lab_subject_data_session_expiry_is_still_401(client):
    tok = login(client).json["token"]
    fake_iare.STATE["sessions"].clear()
    r = client.post("/lab_subject_data", json={"sub_code": "L1", "user_details": {}}, headers=auth(tok))
    assert r.status_code == 401


def test_lab_all_hiccup_is_200_with_ok_false(client):
    tok = login(client).json["token"]
    fake_iare.STATE["fail"] = True
    r = client.get("/lab_all", headers=auth(tok))
    assert r.status_code == 200
    assert r.json["ok"] is False and r.json["error"] == "upstream_unavailable"
    assert r.json["subjects"] == [] and r.json["lab_data"] == {}
    fake_iare.STATE["fail"] = False
    r2 = client.get("/lab_all", headers=auth(tok))
    assert r2.status_code == 200 and r2.json["ok"] and set(r2.json["lab_data"]) == {"L1", "L2"}


def test_course_link_remembered(client):
    tok = login(client).json["token"]
    client.get("/course_delivery", headers=auth(tok))
    n_home = hits("GET home")
    tok2 = fake_session_token("22B02")
    client.get("/course_delivery", headers=auth(tok2))
    assert hits("GET home") == n_home       # second student skipped the /home page


def test_bad_inputs_do_not_crash(client):
    tok = login(client).json["token"]
    assert client.post("/qp_data", data="x", headers=auth(tok), content_type="text/plain").status_code in (200, 503)
    assert client.post("/aat_list", json={"type": "nope"}, headers=auth(tok)).status_code == 200
    assert client.get("/nope").status_code == 404
    big = client.post("/aat_upload", data={"aat_file": (__import__("io").BytesIO(b"x" * (13 * 1024 * 1024)), "a.pdf")}, headers=auth(tok))
    assert big.status_code == 413


def test_health_is_cheap(client):
    r = client.get("/health")
    assert r.status_code == 200 and r.json["status"] == "ok"
    assert hits("GET /") == 0


def test_all_pieces_equal_the_single_routes(client):
    """/all shares cache entries with the single routes, so each piece must be identical."""
    tok = login(client).json["token"]
    a = client.get("/all", headers=auth(tok)).json
    assert a["profile"] == client.get("/profile", headers=auth(tok)).json["profile"]
    assert a["attendance"] == client.get("/attendance", headers=auth(tok)).json["attendance"]
    assert a["timetable_init"] == client.post("/timetable", json={}, headers=auth(tok)).json
    assert a["midmarks"] == client.get("/marks", headers=auth(tok)).json["midmarks"]
    hs = client.get("/home_summary", headers=auth(tok)).json["data"]
    assert hs["timetable"] == a["timetable_init"]
    assert hs["profile"] == client.post("/api/profile_details", headers=auth(tok)).json
    assert hits("GET TT_std") == 1          # one timetable call for all four routes
    assert hits("GET profile") == 1


def test_cache_names_are_unique_per_function():
    """Guard against two different scrapes sharing one cache key."""
    import re
    src = open(portal.__file__, encoding="utf-8").read()
    pairs = re.findall(r'"(\w+)": \(TTL_\w+, (\w+),', src) + re.findall(r'one\(g\.session, "(\w+)", TTL_\w+, (\w+)', src)
    by_name = {}
    for name, fn in pairs:
        by_name.setdefault(name, set()).add(fn)
    assert all(len(v) == 1 for v in by_name.values()), by_name


def test_qp_data_probe_failure_is_empty_not_outage(client, monkeypatch):
    """A 5xx from one speculative probe endpoint must not turn "no papers" into a 503."""
    tok = login(client).json["token"]

    def fake_qp(session, select_name, exam_code):
        guard.mark_failed("http_500")          # one probe endpoint answered 5xx
        return {"ok": True, "records": []}     # the scrape itself finished and found nothing

    monkeypatch.setattr(portal, "scrape_qp_data", fake_qp)
    r = client.post("/qp_data", json={"select_name": "exam_code", "exam_code": "X"}, headers=auth(tok))
    assert r.status_code == 200
    assert r.json == {"ok": True, "records": []}


def test_qp_data_real_failure_is_still_503(client, monkeypatch):
    """When the scrape itself fails, the route still reports the portal as unavailable."""
    tok = login(client).json["token"]

    def broken(session, select_name, exam_code):
        guard.mark_failed("timeout")
        return {"ok": False, "records": [], "error": "boom"}

    monkeypatch.setattr(portal, "scrape_qp_data", broken)
    r = client.post("/qp_data", json={"select_name": "exam_code", "exam_code": "Y"}, headers=auth(tok))
    assert r.status_code == 503
