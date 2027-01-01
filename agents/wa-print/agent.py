"""wa-print :: agent -- WhatsApp Print Agent main loop (runs on the VPS).

Reads:  data/inbox.jsonl                       (written by wa-capture/wa-print-capture.js)
        services/wa-capture/poll_votes.jsonl   (written by wa-capture/wa-poll-ops.js)
        agents/wa-community/data/wa_results.jsonl  (shared command results)
Writes: agents/wa-community/data/wa_commands.jsonl (send-poll / send-group commands, shared queue)
        data/jobs.json   (the job queue)        data/audit.jsonl (one line per event)

It never talks to WhatsApp directly; the shared wa-capture service does that.
Run:  python agent.py          (loop)      python agent.py --status   (print the queue)
"""
import json
import os
import secrets
import sys
import threading
import time
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import jobs as J  # noqa: E402

ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
P = {
    "cfg": os.path.join(HERE, "config.json"),
    "cfg_local": os.path.join(HERE, "data", "config.local.json"),   # this PC's own overrides (not in git)
    "inbox": os.path.join(HERE, "data", "inbox.jsonl"),
    "jobs": os.path.join(HERE, "data", "jobs.json"),
    "state": os.path.join(HERE, "data", "state.json"),
    "audit": os.path.join(HERE, "data", "audit.jsonl"),
    "learn": os.path.join(HERE, "data", "learning.json"),
    "files": os.path.join(HERE, "data", "inbox"),
    "out": os.path.join(HERE, "data", "out"),
    "votes": os.environ.get("WA_POLL_VOTES_FILE", os.path.join(ROOT, "services", "wa-capture", "poll_votes.jsonl")),
    "cmd": os.environ.get("WA_CMD_FILE", os.path.join(ROOT, "agents", "wa-community", "data", "wa_commands.jsonl")),
    "res": os.environ.get("WA_RESULT_FILE", os.path.join(ROOT, "agents", "wa-community", "data", "wa_results.jsonl")),
}
TICK = 1.0


def acquire_single_instance(path):
    """Hold an exclusive lock on a file for the life of the process. Returns the open file,
    or None when another copy of the agent already holds it."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    f = open(path, "a+")
    try:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    f.seek(0)
    f.truncate()
    f.write(str(os.getpid()))
    f.flush()
    return f


def load_cfg(paths):
    """config.json, with any keys in data/config.local.json laid over it (e.g. {"dry_run": false})."""
    cfg = dict(load_json(paths["cfg"], {}))
    cfg.update(load_json(paths.get("cfg_local", ""), {}) if paths.get("cfg_local") else {})
    return cfg


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def read_new_lines(path, offset):
    """Lines added since byte offset. Returns (list of dicts, new offset)."""
    if not os.path.exists(path):
        return [], offset
    size = os.path.getsize(path)
    if size < offset:          # file was replaced: start again from the top
        offset = 0
    out = []
    with open(path, "rb") as f:
        f.seek(offset)
        data = f.read()
    end = data.rfind(b"\n")
    if end < 0:
        return [], offset
    for line in data[: end + 1].splitlines():
        try:
            out.append(json.loads(line.decode("utf-8")))
        except Exception:
            pass
    return out, offset + end + 1


CLAIM_TIMEOUT = 600   # S1 got a job but never answered for 10 minutes: offer it again


class Agent:
    def __init__(self, paths=None, clock=time.time):
        self.lock = threading.RLock()   # the S1 web service and the main loop share the queue
        self.printer_problem = ""
        self.p = dict(P, **(paths or {}))
        self.now = clock
        self.cfg = load_cfg(self.p)
        self.jobs = load_json(self.p["jobs"], [])
        st = load_json(self.p["state"], {})
        # First start: skip history that existed before the agent ran.
        self.state = {
            "inbox": st.get("inbox", 0),
            "votes": st.get("votes", os.path.getsize(self.p["votes"]) if os.path.exists(self.p["votes"]) else 0),
            "res": st.get("res", os.path.getsize(self.p["res"]) if os.path.exists(self.p["res"]) else 0),
        }
        # What people usually choose: {"all": {field: {choice: n}}, "sender:<id>": {...}}
        self.learned = load_json(self.p["learn"], {})
        # Every WhatsApp message id ever put in a job. A message is never handled twice.
        self.seen = {m.get("msg_id") for j in self.jobs for m in j["messages"] if m.get("msg_id")}
        self.pending_cmds = {}  # cmd id -> (job_id, poll index) or ("notice", job_id)
        for j in self.jobs:
            for i, p in enumerate(j["polls"]):
                if p.get("cmd_id") and not p.get("poll_id") and not p.get("send_error"):
                    self.pending_cmds[p["cmd_id"]] = (j["job_id"], i)

    # ---------- output ----------
    def audit(self, event, **data):
        os.makedirs(os.path.dirname(self.p["audit"]), exist_ok=True)
        rec = {"t": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.now())), "event": event, **data}
        with open(self.p["audit"], "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def enqueue(self, cmd):
        cmd["id"] = "wa-print-" + uuid.uuid4().hex[:10]
        os.makedirs(os.path.dirname(self.p["cmd"]), exist_ok=True)
        with open(self.p["cmd"], "a", encoding="utf-8") as f:
            f.write(json.dumps(cmd, ensure_ascii=False) + "\n")
        return cmd["id"]

    def notice(self, job, text):
        self.audit("notice", job_id=job["job_id"], text=text)
        if self.cfg.get("post_notices_to_group", True):
            cid = self.enqueue({"op": "send-group", "group_jid": self.cfg["group_jid"], "text": text})
            self.pending_cmds[cid] = ("notice", job["job_id"])

    def job(self, job_id):
        return next((j for j in self.jobs if j["job_id"] == job_id), None)

    # ---------- steps ----------
    def take_inbox(self):
        recs, self.state["inbox"] = read_new_lines(self.p["inbox"], self.state["inbox"])
        for rec in recs:
            if rec.get("msg_id") and rec["msg_id"] in self.seen:
                self.audit("duplicate_ignored", msg_id=rec["msg_id"])
                continue
            if rec.get("msg_id"):
                self.seen.add(rec["msg_id"])
            if rec.get("kind") == "error":
                self.audit("download_failed", msg_id=rec.get("msg_id"), sender=rec.get("sender"), error=rec.get("error"))
                continue
            if rec.get("kind") == "text":
                kind, items = J.classify_text(rec.get("text", ""))
                if kind != "models":
                    self.audit("text_ignored", msg_id=rec.get("msg_id"), reason="not a model list",
                               text=rec.get("text", "")[:200])
                    continue
                rec["items"] = items
            job, created, events = J.add_message(self.jobs, rec, self.now(), self.cfg.get("group_window_sec", 12))
            for ev, data in events:
                self.audit(ev, **data)

    # ---------- S1 print station (called by s1_server) ----------
    def usual_orientation(self, kind):
        """The sheet orientation chosen most often in the last 7 jobs of this kind (ties: the latest)."""
        recent = self.learned.get("orientation_recent", {}).get(kind, [])[-7:]
        if not recent:
            return "portrait"
        counts = {o: recent.count(o) for o in set(recent)}
        best = max(counts.values())
        for o in reversed(recent):
            if counts[o] == best:
                return o

    def s1_next(self, worker, problem):
        if problem != self.printer_problem:
            self.printer_problem = problem
            self.audit("printer_problem" if problem else "printer_ok", worker=worker, problem=problem)
        now = self.now()
        waiting = [j for j in self.jobs if j["status"] == J.AWAITING_CONFIRM
                   and (not j.get("claimed_at") or now - j["claimed_at"] > CLAIM_TIMEOUT)]
        if not waiting:
            return None
        j = min(waiting, key=lambda x: x["received_at"])
        j["claimed_at"] = now
        self.audit("offered_to_s1", job_id=j["job_id"], worker=worker)
        can_turn = bool(j.get("print_file_landscape"))       # photo / PDF jobs have both versions
        return {"job_id": j["job_id"], "paper": j["options"].get("paper", "A4"), "pages": j.get("pages", 1),
                "what": J.describe(j), "dry_run": bool(self.cfg.get("dry_run", True)),
                "orientations": ["portrait", "landscape"] if can_turn else ["portrait"],
                "suggested": self.usual_orientation(j["kind"]) if can_turn else "portrait"}

    def s1_file(self, job_id, orientation="portrait"):
        j = self.job(job_id)
        if not j or j["status"] not in (J.AWAITING_CONFIRM, J.PRINTING):
            return None
        path = j.get("print_file_landscape") if orientation == "landscape" else j.get("print_file")
        if not path:
            return None
        try:
            with open(path, "rb") as f:
                return f.read()
        except OSError:
            return None

    def s1_status(self, job_id, status, body=None):
        j = self.job(job_id)
        if not j or status != "printing" or j["status"] not in (J.AWAITING_CONFIRM, J.PRINTING):
            return False
        chosen = (body or {}).get("orientation")
        if chosen in ("portrait", "landscape"):
            suggested = self.usual_orientation(j["kind"])
            j["options"]["orientation"] = chosen
            if j.get("print_file_landscape"):
                recent = self.learned.setdefault("orientation_recent", {}).setdefault(j["kind"], [])
                recent.append(chosen)
                del recent[:-10]
            self.audit("orientation_chosen", job_id=job_id, chosen=chosen, suggested=suggested,
                       changed=chosen != suggested)
        j["status"] = J.PRINTING
        self.audit("confirmed_on_s1", job_id=job_id)
        return True

    def s1_result(self, job_id, body):
        j = self.job(job_id)
        if not j or j["status"] not in (J.AWAITING_CONFIRM, J.PRINTING):
            return False
        what = f"{j['job_id']} ({J.describe(j)})"
        if body.get("ok"):
            j["status"], j["printed_at"] = J.COMPLETED, self.now()
            if body.get("dry_run"):
                j["error"] = "dry run: nothing was printed"
                self.audit("completed_dry_run", job_id=job_id)
            else:
                self.audit("printed", job_id=job_id, pages=j.get("pages"))
                self.notice(j, f"{what} printed on {j['options'].get('paper', 'A4')}.")
        elif body.get("cancelled"):
            j["status"], j["error"] = J.CANCELLED, "Cancelled on S1"
            self.audit("cancelled_on_s1", job_id=job_id)
            self.notice(j, f"{what} was cancelled on S1.")
        else:
            j["status"], j["error"] = J.FAILED, str(body.get("error") or "Print failed")[:300]
            self.audit("print_failed", job_id=job_id, error=j["error"])
            self.notice(j, f"{what} could not be printed: {j['error']}")
        return True

    def habits_for(self, job):
        """Per field: the sender's own counts once there are enough votes, else everybody's."""
        mine = self.learned.get("sender:" + job["sender"], {})
        everyone = self.learned.get("all", {})
        out = {}
        for field in set(mine) | set(everyone):
            own = mine.get(field, {})
            out[field] = own if sum(own.values()) >= J.MIN_LEARN_VOTES else everyone.get(field, {})
        return out

    def learn(self, job, field, choice):
        for key in ("all", "sender:" + job["sender"]):
            slot = self.learned.setdefault(key, {}).setdefault(field, {})
            slot[choice] = slot.get(choice, 0) + 1

    def ask_next(self, job):
        J.apply_defaults(job, self.cfg)
        poll = J.next_poll(job, self.cfg, self.habits_for(job))
        if poll:
            poll.update({"cmd_id": None, "poll_id": None, "sent_at": None, "answer": None})
            poll["cmd_id"] = self.enqueue({"op": "send-poll", "group_jid": self.cfg["group_jid"],
                                           "question": poll["question"], "options": poll["options"]})
            job["polls"].append(poll)
            self.pending_cmds[poll["cmd_id"]] = (job["job_id"], len(job["polls"]) - 1)
            job["status"] = J.AWAITING_POLL
            self.audit("poll_requested", job_id=job["job_id"], field=poll["field"], options=poll["options"],
                       usual=poll.get("usual"))
        else:
            if job["kind"] in ("image", "pdf") and not self.prepare(job):
                return
            if job["kind"] == "text" and not self.prepare_text(job):
                return
            job["status"] = J.AWAITING_CONFIRM
            self.audit("ready_for_s1", job_id=job["job_id"], options=job["options"],
                       print_file=job.get("print_file"), dry_run=bool(self.cfg.get("dry_run", True)))

    def process(self, files, paper, out_path, out_landscape=None):
        import processing  # loaded only when needed, so the queue still runs if a library is missing
        return processing.build_print_pdf(files, paper, out_path, out_landscape)

    def _unlocked(self, fn, *args):
        """Run slow work (photo processing, layout) without holding the queue lock, so the S1
        station is never kept waiting. The job is in 'Processing', which S1 never touches."""
        self.lock.release()
        try:
            return fn(*args)
        finally:
            self.lock.acquire()

    def layout(self, items, paper, mode, out_path):
        import layouts
        return layouts.build_layout_pdf(items, paper, mode, out_path)

    def prepare_text(self, job):
        """Make the Order List / Normal Print PDF from the model numbers. False = job Failed."""
        job["status"] = J.PROCESSING
        items = [i for m in job["messages"] for i in m.get("items", [])]
        mode = "order" if job["options"].get("print_type") == "Order List" else "normal"
        os.makedirs(self.p["out"], exist_ok=True)
        out_path = os.path.join(self.p["out"], job["job_id"] + ".pdf")
        try:
            rep = self._unlocked(self.layout, items, job["options"].get("paper", "A4"), mode, out_path)
        except Exception as e:
            job["status"] = J.FAILED
            job["error"] = f"Layout failed: {type(e).__name__}: {e}"
            self.audit("layout_failed", job_id=job["job_id"], error=job["error"])
            self.notice(job, f"{job['job_id']} failed: the list could not be laid out. Please send it again.")
            return False
        self.audit("laid_out", job_id=job["job_id"], mode=mode, **rep)
        job["print_file"], job["pages"] = out_path, rep["pages"]
        return True

    def prepare(self, job):
        """Make the print-ready PDF. Returns False (job Failed) when nothing printable came out."""
        job["status"] = J.PROCESSING
        files = [(m["kind"], os.path.join(self.p["files"], m["file"])) for m in job["messages"] if m.get("file")]
        os.makedirs(self.p["out"], exist_ok=True)
        out_path = os.path.join(self.p["out"], job["job_id"] + ".pdf")
        out_land = os.path.join(self.p["out"], job["job_id"] + "_landscape.pdf")
        try:
            rep = self._unlocked(self.process, files, job["options"].get("paper", "A4"), out_path, out_land)
        except Exception as e:
            rep = {"files": [], "pages": 0, "fatal": f"{type(e).__name__}: {e}"}
        bad = [f for f in rep.get("files", []) if f.get("error")]
        self.audit("processed", job_id=job["job_id"], pages=rep.get("pages"), files=rep.get("files"),
                   original_pdf=bool(rep.get("original_pdf")), fatal=rep.get("fatal"))
        if not rep.get("pages"):
            job["status"] = J.FAILED
            job["error"] = rep.get("fatal") or "Could not read any of the files"
            self.notice(job, f"{job['job_id']} ({J.describe(job)}) failed: the file could not be opened. "
                             f"Please send it again.")
            return False
        job["print_file"] = rep.get("original_pdf") or out_path
        job["print_file_landscape"] = rep.get("landscape_file")
        job["pages"] = rep["pages"]
        if bad:
            job["warning"] = f"{len(bad)} file(s) could not be read and were skipped"
            self.notice(job, f"{job['job_id']}: {len(bad)} file(s) could not be opened and will not print. "
                             f"The rest is ready.")
        return True

    def close_windows(self):
        win = self.cfg.get("group_window_sec", 12)
        for j in self.jobs:
            if j["status"] == J.WAITING and self.now() - j["last_msg_at"] > win:
                self.audit("job_grouped", job_id=j["job_id"], what=J.describe(j),
                           msg_ids=[m.get("msg_id") for m in j["messages"]])
                self.ask_next(j)

    def take_results(self):
        recs, self.state["res"] = read_new_lines(self.p["res"], self.state["res"])
        for r in recs:
            ref = self.pending_cmds.pop(r.get("id"), None)
            if not ref:
                continue
            if ref[0] == "notice":
                if not r.get("ok"):
                    self.audit("notice_failed", job_id=ref[1], detail=r.get("detail"))
                continue
            job = self.job(ref[0])
            if not job:
                continue
            poll = job["polls"][ref[1]]
            if r.get("ok") and r.get("poll_id"):
                poll["poll_id"] = r["poll_id"]
                poll["sent_at"] = self.now()
                self.audit("poll_sent", job_id=job["job_id"], poll_id=r["poll_id"], field=poll["field"])
            else:
                poll["send_error"] = r.get("detail")
                job["status"] = J.FAILED
                job["error"] = f"Could not send poll: {r.get('detail')}"
                self.audit("poll_send_failed", job_id=job["job_id"], detail=r.get("detail"))

    def take_votes(self):
        recs, self.state["votes"] = read_new_lines(self.p["votes"], self.state["votes"])
        for v in recs:
            if v.get("error"):
                if J.find_poll(self.jobs, v.get("poll_id"))[0]:
                    self.audit("vote_unreadable", poll_id=v.get("poll_id"), error=v["error"])
                continue
            job, ok, reason = J.apply_vote(self.jobs, v)
            if not job:
                continue
            if ok:
                poll = J.find_poll(self.jobs, v["poll_id"])[1]
                self.learn(job, poll["field"], reason)
                self.audit("vote_accepted", job_id=job["job_id"], poll_id=v["poll_id"], choice=reason,
                           voter=v.get("voter"))
                self.ask_next(job)
            else:
                self.audit("vote_ignored", job_id=job["job_id"], poll_id=v["poll_id"], reason=reason,
                           selected=v.get("selected"), voter=v.get("voter"))

    def expire(self):
        for j in J.expire_polls(self.jobs, self.now(), self.cfg.get("poll_timeout_min", 30) * 60):
            self.audit("job_cancelled", job_id=j["job_id"], reason=j["error"])
            self.notice(j, f"{j['job_id']} ({J.describe(j)}) cancelled: nobody voted on the poll in "
                           f"{self.cfg.get('poll_timeout_min', 30)} minutes. Please send the files again.")

    def tick(self):
        t0 = time.time()
        with self.lock:
            self._tick()
        took = time.time() - t0
        if took > 3:
            self.audit("slow_tick", seconds=round(took, 1))

    def _tick(self):
        self.cfg = load_cfg(self.p) or self.cfg
        self.take_inbox()
        self.close_windows()
        self.take_results()
        self.take_votes()
        self.expire()
        save_json(self.p["jobs"], self.jobs)
        save_json(self.p["state"], self.state)
        save_json(self.p["learn"], self.learned)


def print_status():
    for j in load_json(P["jobs"], []):
        t = time.strftime("%d-%m %H:%M:%S", time.localtime(j["received_at"]))
        print(f"{j['job_id']}  {t}  {j['status']:<22} {J.describe(j):<22} {j['options']}  {j.get('error') or ''}")


def get_token():
    path = os.path.join(HERE, "data", "s1_token.txt")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if not os.path.exists(path) or not open(path).read().strip():
        with open(path, "w") as f:
            f.write(secrets.token_urlsafe(24))
    return open(path).read().strip()


def check():
    ok = True
    for mod in ("fitz", "cv2", "numpy", "PIL"):
        try:
            __import__(mod)
            print("OK     ", mod)
        except Exception as e:
            ok = False
            print("MISSING", mod, "-", e)
    try:
        import processing
        exe = processing.tesseract_path()
        print("OK      tesseract", exe) if exe else print("MISSING tesseract (rotation check will be skipped)")
    except Exception as e:
        print("MISSING processing -", e)
    print("ALL OK" if ok else "FIX THE MISSING ITEMS")


def preview():
    """Save one PNG per page of every print-ready file, so the result can be looked at / sent as a picture."""
    import fitz
    out = os.path.join(HERE, "data", "preview")
    os.makedirs(out, exist_ok=True)
    n = 0
    for j in load_json(P["jobs"], []):
        pf = j.get("print_file")
        if not pf or not os.path.exists(pf):
            continue
        doc = fitz.open(pf)
        for i, page in enumerate(doc):
            name = os.path.join(out, f"{j['job_id']}_p{i + 1}.png")
            page.get_pixmap(dpi=60).save(name)
            n += 1
    print(n, "preview pictures saved in", out)
    return out


def main():
    if "--token" in sys.argv:
        print(get_token())
        return
    if "--preview" in sys.argv:
        os.startfile(preview()) if os.name == "nt" else preview()
        return
    if "--check" in sys.argv:
        check()
        return
    if "--status" in sys.argv:
        print_status()
        return
    lock = acquire_single_instance(os.path.join(HERE, "data", "agent.lock"))
    if lock is None:
        print("The wa-print agent is already running in another window. Close that one first, "
              "or run:  Get-Process python | Stop-Process", flush=True)
        return
    a = Agent()
    if not a.cfg.get("group_jid"):
        print("config.json has no group_jid")
        return
    a.audit("agent_started", dry_run=bool(a.cfg.get("dry_run", True)), group=a.cfg["group_jid"])
    port = int(a.cfg.get("s1_port", 4388))
    try:
        import s1_server
        s1_server.start(a, "0.0.0.0", port, get_token())
        a.audit("s1_service_started", port=port)
        print("S1 service listening on port", port, flush=True)
    except OSError as e:
        print("Could not open the S1 port", port, "-", e, flush=True)
        a.audit("s1_service_failed", port=port, error=str(e))
    print("wa-print agent running. group", a.cfg["group_jid"], "dry_run", a.cfg.get("dry_run", True), flush=True)
    while True:
        try:
            a.tick()
        except Exception as e:  # keep running; the error is in the audit log
            a.audit("tick_error", error=repr(e))
        time.sleep(TICK)


if __name__ == "__main__":
    main()
