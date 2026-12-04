"""A tiny fake of the IARE Samvidha site, used only by the tests.

It serves just enough HTML for the portal's parsers, counts every call, and can be told
to be slow or to fail so the protection code can be tested without touching the real site.
"""
import secrets
import threading
import time
from collections import Counter

from flask import Flask, request, make_response, jsonify
from werkzeug.serving import make_server

USERS = {"21A01": "good-pass", "22B02": "other-pass"}

app = Flask(__name__)
STATE = {"sessions": {}, "delay": 0.0, "fail": False, "login_fail": False}
HITS = Counter()
LOCK = threading.Lock()

LOGIN_PAGE = '<html><head><meta name="csrf-token" content="csrf123"></head><body><form><input type="password" name="password"></form></body></html>'


def reset():
    with LOCK:
        STATE.update({"sessions": {}, "delay": 0.0, "fail": False, "login_fail": False})
        HITS.clear()


def _hit(key):
    with LOCK:
        HITS[key] += 1


def _user():
    sid = request.cookies.get("PHPSESSID")
    return STATE["sessions"].get(sid)


def _gate(key):
    _hit(key)
    if STATE["delay"]:
        time.sleep(STATE["delay"])
    if STATE["fail"]:
        return make_response("boom", 500)
    if not _user():
        return make_response(LOGIN_PAGE)
    return None


@app.route("/")
def index():
    _hit("GET /")
    if STATE["delay"]:
        time.sleep(STATE["delay"])
    if STATE["login_fail"]:
        return make_response("boom", 500)
    return make_response(LOGIN_PAGE)


@app.route("/pages/login/checkUser.php", methods=["POST"])
def check_user():
    _hit("POST login")
    if STATE["delay"]:
        time.sleep(STATE["delay"])
    if STATE["login_fail"]:
        return make_response("boom", 500)
    u, p = request.form.get("username"), request.form.get("password")
    if USERS.get(u) == p:
        sid = secrets.token_hex(8)
        STATE["sessions"][sid] = u
        resp = jsonify({"status": "1"})
        resp.set_cookie("PHPSESSID", sid)
        return resp
    return jsonify({"status": "0"})


def _table(headers, rows):
    h = "".join("<th>%s</th>" % x for x in headers)
    r = "".join("<tr>" + "".join("<td>%s</td>" % c for c in row) + "</tr>" for row in rows)
    return "<table><tr>%s</tr>%s</table>" % (h, r)


@app.route("/home", methods=["GET"])
def home():
    action = request.args.get("action", "")
    bad = _gate("GET " + (action or "home"))
    if bad is not None:
        return bad
    if action == "stud_att_STD":
        return "<html><body><table><tr><td>Last date of semester</td><td>30-12-2026</td></tr></table>" + _table(
            ["S.No", "Course Code", "Course Name", "x", "Conducted", "Attended", "Attendance %", "Status"],
            [["1", "AAI01", "Maths", "", "40", "36", "90", "Ok"], ["2", "AAI02", "Physics", "", "30", "20", "66.6", "Low"]]) + "</body></html>"
    if action == "std_bio":
        return "<html><body>" + _table(["S.No", "Roll", "Name", "Date", "In Time", "Out Time", "Status"],
                                       [["1", "21A01", "N", "01-12-2026", "09:00", "16:00", "P"]]) + "</body></html>"
    if action == "cie_marks_ug":
        return ("<html><body><table><tr><th>Semester - V</th></tr>"
                "<tr><td>Continuous Internal Assessment Marks (Theory)</td></tr>"
                "<tr><td>1</td><td>AAI01</td><td>Maths</td><td>10</td><td>5</td><td>5</td><td>11</td><td>4</td><td>4</td><td>39</td></tr>"
                "</table></body></html>")
    if action == "credit_register":
        return ("<html><body><table><tr><td>SEMESTER I</td></tr>"
                "<tr><td>1</td><td>AAI01</td><td>Maths</td><td>A</td><td>9</td><td>P</td><td>4</td><td>x</td></tr>"
                "<tr><td>SEMESTER GRADE POINT AVERAGE SGPA 8.5</td></tr>"
                "<tr><td>CUMULATIVE GRADE POINT AVERAGE CGPA 8.5</td></tr></table></body></html>")
    if action == "mybox":
        return "<html><body><table><tr><td>No memos</td></tr></table></body></html>"
    if action == "profile":
        return ('<html><body><img class="profile-user-img" src="img/p.png"><h3 class="profile-username">Test Student</h3>'
                '<p class="text-muted">CSE</p><div class="card"><h3>General</h3><dl><dt>Roll</dt><dd>21A01</dd></dl></div></body></html>')
    if action == "labrecord_std":
        return ('<html><body><input id="ay" value="2026"><input id="rollno" value="21A01"><input id="current_sem" value="5">'
                '<select id="ddlsub_code"><option value="">Select Lab</option><option value="L1">L1 - Physics Lab</option>'
                '<option value="L2">L2 - Chem Lab</option></select></body></html>')
    if action in ("course_content_delivery", None, ""):
        return ('<html><body><a href="home?action=course_content_delivery">Course Content Delivery</a>' + _table(
            ["Date", "Period", "Topic", "Status"], [["01-12-2026", "1", "Intro", "Done"]]) + "</body></html>")
    if action == "TT_std":
        return ("<html><body><table><tr><th>Day</th><th>Period - I</th></tr>"
                "<tr><td>Monday</td><td>Maths</td></tr></table></body></html>")
    if action == "fee_payment":
        return "<html><body><table></table></body></html>"
    return "<html><body>ok</body></html>"


@app.route("/pages/student/lab_records/ajax/day2day.php", methods=["POST"])
def lab_ajax():
    bad = _gate("POST lab")
    if bad is not None:
        return bad
    if request.form.get("action") == "get_exp_list":
        return "<table><tr><th>h</th></tr><tr><td>Week-1</td><td></td><td></td><td>Exp one</td><td></td><td>01-01-2026</td></tr></table>"
    return jsonify({"data": [{"week_no": 1, "mark": "9", "action": "", "remarks": ""}]})


class Server:
    def __init__(self):
        self.srv = make_server("127.0.0.1", 0, app, threaded=True)
        self.port = self.srv.server_port
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)

    def start(self):
        self.thread.start()
        return "http://127.0.0.1:%d" % self.port

    def stop(self):
        self.srv.shutdown()
