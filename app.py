import os, re, sys, json, time, uuid, hmac, signal, shutil, tempfile, threading, subprocess
from datetime import timedelta
from flask import Flask, request, session, jsonify, send_file, send_from_directory, redirect, abort
from werkzeug.utils import secure_filename, safe_join

PASSWORD = os.environ.get("APP_PASSWORD", "")
if len(PASSWORD) < 8:
    raise SystemExit("Set APP_PASSWORD (minimum 8 characters) in Railway Variables")

DATA = os.path.abspath(os.environ.get("RAILWAY_VOLUME_MOUNT_PATH") or os.environ.get("DATA_DIR", "data"))
FILES, LOGS, STATE = (os.path.join(DATA, n) for n in ("files", "logs", "jobs.json"))
os.makedirs(FILES, exist_ok=True)
os.makedirs(LOGS, exist_ok=True)

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY") or "s:" + PASSWORD
app.config.update(SESSION_COOKIE_SAMESITE="Strict", SESSION_COOKIE_HTTPONLY=True,
                  SESSION_COOKIE_SECURE=bool(os.environ.get("RAILWAY_ENVIRONMENT")),
                  PERMANENT_SESSION_LIFETIME=timedelta(days=7),
                  MAX_CONTENT_LENGTH=200 * 1024 * 1024)

jobs, procs, lock = {}, {}, threading.RLock()

def save():
    with lock:
        with open(STATE + ".tmp", "w") as f:
            json.dump(jobs, f)
        os.replace(STATE + ".tmp", STATE)

def child_env():
    env = {k: v for k, v in os.environ.items() if k not in ("APP_PASSWORD", "SECRET_KEY")}
    local = os.path.join(DATA, ".local")  # pip packages survive redeploys
    env.update(PYTHONUNBUFFERED="1", PYTHONUSERBASE=local, PIP_USER="1",
               PATH=os.path.join(local, "bin") + os.pathsep + env.get("PATH", ""))
    return env

AUTORUN = os.path.join(os.path.dirname(os.path.abspath(__file__)), "autorun.py")

def with_autoinstall(cmd):  # "python x.py ..." installs missing libraries first
    return re.sub(r"^python3?\s+(?=[^-\s])", lambda m: f'"{sys.executable}" "{AUTORUN}" ', cmd)

def runner(jid):
    path = os.path.join(LOGS, jid + ".log")
    while True:
        with lock:
            job = jobs.get(jid)
            if not job or not job["running"]:
                return
            p = subprocess.Popen(with_autoinstall(job["cmd"]), shell=True, cwd=FILES, env=child_env(),
                                 stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, start_new_session=True)
            procs[jid] = p
        with open(path, "ab") as log:
            for chunk in iter(lambda: p.stdout.read1(4096), b""):
                if log.tell() > 2_000_000:
                    log.truncate(0)
                log.write(chunk)
                log.flush()
            code = p.wait()
            log.write(f"\n[exit code {code}]\n".encode())
        with lock:
            job = jobs.get(jid)
            if not job or procs.get(jid) is not p:
                return
            if not (job["restart"] and job["running"]):
                job["running"] = False
                save()
                return
        time.sleep(5)

def start(jid):
    threading.Thread(target=runner, args=(jid,), daemon=True).start()

def kill(jid):
    p = procs.pop(jid, None)
    if p and p.poll() is None:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

@app.before_request
def guard():
    if request.endpoint in ("login", "index"):
        return
    if not session.get("ok"):
        abort(401)
    if request.method != "GET" and request.headers.get("X-App") != "1":
        abort(403)

@app.get("/")
def index():
    return send_file("index.html" if session.get("ok") else "login.html")

@app.post("/login")
def login():
    time.sleep(1)
    if hmac.compare_digest(request.form.get("password", "").encode(), PASSWORD.encode()):
        session.permanent = True
        session["ok"] = True
    return redirect("/")

@app.post("/logout")
def logout():
    session.clear()
    return jsonify(ok=True)

@app.get("/api/state")
def state():
    files = []
    for root, dirs, names in os.walk(FILES):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        for n in names:
            full = os.path.join(root, n)
            try:
                files.append({"name": os.path.relpath(full, FILES), "size": os.path.getsize(full)})
            except OSError:
                pass
    with lock:
        js = [{"id": k, **v} for k, v in jobs.items()]
    return jsonify(files=sorted(files, key=lambda f: f["name"])[:500], jobs=js)

@app.post("/api/upload")
def upload():
    for f in request.files.getlist("files"):
        name = secure_filename(f.filename)
        if name:
            f.save(os.path.join(FILES, name))
    return jsonify(ok=True)

@app.get("/api/file/<path:name>")
def download(name):
    return send_from_directory(FILES, name, as_attachment=True)

@app.delete("/api/file/<path:name>")
def delete_file(name):
    full = safe_join(FILES, name)
    if not full or not os.path.isfile(full):
        abort(404)
    os.remove(full)
    return jsonify(ok=True)

@app.get("/api/zip")
def zip_all():
    tmp = tempfile.mkdtemp()
    z = shutil.make_archive(os.path.join(tmp, "files"), "zip", FILES)
    f = open(z, "rb")
    shutil.rmtree(tmp)
    return send_file(f, as_attachment=True, download_name="files.zip")

@app.post("/api/run")
def run():
    body = request.get_json()
    cmd = body.get("cmd", "").strip()
    if not cmd:
        abort(400)
    jid = uuid.uuid4().hex[:8]
    with lock:
        jobs[jid] = {"cmd": cmd, "restart": bool(body.get("restart")), "running": True}
        save()
    start(jid)
    return jsonify(id=jid)

@app.get("/api/log/<jid>")
def log(jid):
    if jid not in jobs:
        abort(404)
    try:
        with open(os.path.join(LOGS, jid + ".log"), "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 30000))
            return f.read().decode(errors="replace"), {"Content-Type": "text/plain; charset=utf-8"}
    except FileNotFoundError:
        return ""

@app.post("/api/stop/<jid>")
def stop(jid):
    with lock:
        if jid not in jobs:
            abort(404)
        jobs[jid]["running"] = False
        save()
        kill(jid)
    return jsonify(ok=True)

@app.delete("/api/job/<jid>")
def remove(jid):
    with lock:
        if jid not in jobs:
            abort(404)
        del jobs[jid]
        save()
        kill(jid)
    try:
        os.remove(os.path.join(LOGS, jid + ".log"))
    except FileNotFoundError:
        pass
    return jsonify(ok=True)

# resume jobs after a server restart or redeploy
if os.path.exists(STATE):
    with open(STATE) as f:
        jobs.update(json.load(f))
    for k, v in jobs.items():
        if v["running"]:
            start(k)

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8080)), threaded=True)
