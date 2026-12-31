"""
Patch the QR print server so S2 stops showing as "offline" (run on the VPS).

    python patch_server_v3.py C:\\agents\\services\\qr-print\\server.py

What it changes in server.py:
  1. A helper counts as online for 60 seconds without a poll (was 15).
  2. /jobs/next supports long polling: ?wait=20 holds the request until a job arrives.
  3. The server logs a "helper_gap" event whenever a helper was silent for more than 45 seconds.
  4. The "Cannot reach S2" message says when S2 was last seen.
  5. s2_helper.py and s2_watchdog.py can be downloaded from /files/ (same token as everything else).

It checks every place first, keeps a .bak copy, compiles the result, and only then replaces the file.
Running it twice does nothing the second time.
"""
import py_compile
import re
import shutil
import sys
import tempfile
import os

path = sys.argv[1]
src = open(path, encoding="utf-8").read()

if "helper_gap" in src:
    print("Already patched. Nothing to do.")
    sys.exit(0)

# ---- 1. online window
src, n = re.subn(r"ONLINE_WITHIN = 15\b", "ONLINE_WITHIN = 60", src, count=1)
assert n == 1, "ONLINE_WITHIN line not found"

# ---- 2. last_seen_text() after worker_online()
anchor = "def worker_online():\n    now = time.time()\n    return any(now - t <= ONLINE_WITHIN for t in WORKER_SEEN.values())\n"
assert src.count(anchor) == 1, "worker_online() not found"
src = src.replace(anchor, anchor + '''

def last_seen_text():
    if not WORKER_SEEN:
        return "S2 has not connected since the server started."
    ago = int(time.time() - max(WORKER_SEEN.values()))
    if ago < 120:
        return "S2 was last seen %d seconds ago." % ago
    return "S2 was last seen %d minutes ago." % (ago // 60)
''')

# ---- 3. the offline message
old_msg = '"Cannot reach S2. Check that the S2 PC is on, its internet works and the helper is running."'
assert src.count(old_msg) >= 1, "offline message not found"
src = src.replace(old_msg, '"Cannot reach S2. " + last_seen_text() + " Check that the S2 PC is on, its internet works and the helper is running."')

# ---- 4. long polling + gap log in /jobs/next
a = src.index('            kind = (q.get("kind") or ["qr"])[0]\n')
b = src.index("            return self._send(200, j)\n", a) + len("            return self._send(200, j)\n")
block = src[a:b]
for key in ("S1_SEEN", "WORKER_SEEN", "claimed_at", "queued"):
    assert key in block, "unexpected /jobs/next code (missing %s)" % key
new_block = '''            kind = (q.get("kind") or ["qr"])[0]
            try:
                wait_s = max(0.0, min(25.0, float((q.get("wait") or ["0"])[0])))
            except ValueError:
                wait_s = 0.0
            deadline = time.time() + wait_s
            if kind == "sticker":
                worker = (q.get("worker") or ["S1"])[0][:40]
            else:
                worker = (q.get("worker") or ["S2"])[0][:40]
            problem_text = (q.get("problem") or [""])[0][:150]
            while True:
                now_seen = time.time()
                if kind == "sticker":
                    S1_SEEN[0] = now_seen
                    S1_PROBLEM[0] = problem_text
                else:
                    prev_seen = WORKER_SEEN.get(worker)
                    if prev_seen is not None and now_seen - prev_seen > 45:
                        log_history({"event": "helper_gap", "worker": worker,
                                     "gap_seconds": int(now_seen - prev_seen)})
                    WORKER_SEEN[worker] = now_seen
                    WORKER_PROBLEM[worker] = problem_text
                claimed = None
                with LOCK:
                    jobs = load(JOBS_F, {})
                    expire_jobs(jobs)
                    queued = sorted((j for j in jobs.values()
                                     if j["status"] == "queued" and j.get("kind", "qr") == kind),
                                    key=lambda j: j["created_at"])
                    if queued:
                        claimed = queued[0]
                        claimed["status"] = "printing"
                        claimed["claimed_at"] = time.time()
                        claimed["worker"] = worker
                    save(JOBS_F, jobs)
                if claimed is not None:
                    try:
                        return self._send(200, claimed)
                    except OSError:
                        # the helper hung up before it got the job: put the job back in the queue
                        with LOCK:
                            jobs = load(JOBS_F, {})
                            if claimed["id"] in jobs and jobs[claimed["id"]]["status"] == "printing":
                                jobs[claimed["id"]]["status"] = "queued"
                                save(JOBS_F, jobs)
                        return
                if time.time() >= deadline:
                    return self._send(204)
                time.sleep(0.5)
'''
src = src[:a] + new_block + src[b:]

# ---- 5. helper files that can be downloaded
m = re.search(r"HELPER_FILES = \(([^)]*)\)", src)
assert m, "HELPER_FILES not found"
names = [x.strip().strip('"').strip("'") for x in m.group(1).split(",") if x.strip()]
for extra in ("s2_helper.py", "s2_watchdog.py"):
    if extra not in names:
        names.append(extra)
src = src[:m.start()] + "HELPER_FILES = (" + ", ".join('"%s"' % x for x in names) + ",)" + src[m.end():]

# ---- compile before replacing
tmp = os.path.join(tempfile.gettempdir(), "server_patched_check.py")
open(tmp, "w", encoding="utf-8").write(src)
py_compile.compile(tmp, doraise=True)
shutil.copyfile(path, path + ".bak")
open(path, "w", encoding="utf-8").write(src)
print("Patched OK. Backup saved as", path + ".bak")
