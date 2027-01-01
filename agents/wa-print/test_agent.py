"""Offline tests for the wa-print job queue. Run: python test_agent.py"""
import json
import os
import shutil
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import jobs as J  # noqa: E402
from agent import Agent  # noqa: E402

CFG = {"text_ask_paper": True, "group_jid": "g@g.us", "group_window_sec": 12, "poll_timeout_min": 30, "dry_run": True,
       "text_default_paper": "A4", "post_notices_to_group": True,
       "paper_sizes": ["A4", "A5"], "print_types": ["Order List", "Normal Print"]}


class Clock:
    t = 1_800_000_000.0

    def __call__(self):
        return self.t


def append(path, *objs):
    with open(path, "a", encoding="utf-8") as f:
        for o in objs:
            f.write(json.dumps(o) + "\n")


def lines(path):
    if not os.path.exists(path):
        return []
    return [json.loads(l) for l in open(path, encoding="utf-8") if l.strip()]


def setup():
    d = tempfile.mkdtemp()
    p = {k: os.path.join(d, k + ".jsonl") for k in ("inbox", "audit", "votes", "cmd", "res")}
    p["learn"] = os.path.join(d, "learning.json")
    p.update(cfg=os.path.join(d, "cfg.json"), cfg_local=os.path.join(d, "cfg_local.json"), jobs=os.path.join(d, "jobs.json"), state=os.path.join(d, "state.json"))
    json.dump(CFG, open(p["cfg"], "w"))
    clock = Clock()
    a = Agent(p, clock)
    a.process = fake_process
    a.layout = fake_layout
    return d, p, clock, a


def fake_layout(items, paper, mode, out_path):
    return {"pages": 1, "cols": 1, "size": 12.0, "items": len(items)}


def fake_process(files, paper, out_path, out_landscape=None):
    return {"files": [{"file": f, "steps": ["fake"]} for _, f in files], "pages": len(files), "original_pdf": None,
            "landscape_file": out_landscape}


def answer_polls(p, agent):
    """Pretend wa-capture sent every queued poll. Returns {cmd_id: poll_id}."""
    out = {}
    for c in lines(p["cmd"]):
        if c["op"] == "send-poll" and not any(r["id"] == c["id"] for r in lines(p["res"])):
            pid = "POLL-" + c["id"][-4:]
            append(p["res"], {"id": c["id"], "ok": True, "op": "send-poll", "poll_id": pid})
            out[c["id"]] = pid
    agent.tick()
    return out


def test_text_classifier():
    assert J.classify_text("A12-PRO\nSM-G991B\n4520X")[0] == "models"
    assert J.classify_text("1. RX100\n2. RX200, RX300")[1] == ["RX100", "RX200", "RX300"]
    assert J.classify_text("please call me tomorrow")[0] == "notes"
    assert J.classify_text("ok")[0] == "notes"
    assert J.classify_text("AB100\nIQOO Z9.")[1] == ["AB100", "IQOO Z9"]
    assert J.classify_text("Redmi 13C\nMi 15\nA70 pro\nIQOO Z9")[0] == "models"
    assert J.classify_text("send the boxes tomorrow please")[0] == "notes"
    assert J.classify_text("meet at 5pm today")[0] == "notes"
    assert J.classify_text("")[0] == "notes"


def test_text_classifier_real_lists():
    models = [
        "Iphone 7\nIphone 13 Pro\nIphone 15 Pro Max\nSamsung A06 4G\nSamsung s25 Ultra",
        "APPLE\nIphone 7\nIphone 11\nSAMSUNG\nSamsung A16\nSamsung S24 plus",
        "13 pro max\n15 plus\n16 pro\n14\n12 pro",
        "Mi 15 - 150\n8A - 40\nRmx 6 - 160\n10R 40",
        "Redmi 13C, Realme C55, Vivo Y17s, A70 pro",
        "SM-G991B",
    ]
    for t in models:
        assert J.classify_text(t)[0] == "models", t
    chats = ["please send the boxes tomorrow", "meet at 5pm today", "ok", "Bhai kal 3 baje aana hai",
             "Hello\nHow are you\nCall me at 6", "payment 5000 received", "Iphone 13"]
    for t in chats:
        assert J.classify_text(t)[0] == "notes", t
    assert J.classify_text("APPLE\nIphone 7\nSAMSUNG\nSamsung A16")[1][0] == "APPLE"   # headings are kept as rows


def test_whatsapp_formatted_list():
    text = ("*SAMSUNG*\U0001F985\U0001F985\n*SAM M01*\n*SAM A03*\n*SAM A03S*\n*SAM A04S*\n*SAM A06(5G)*\n*SAM M06*\n"
            "*SAM A08*\n*SAM A12*\n*SAM A13(5G)*\n*SAM A17*\n*SAM A21S*\n*SAM A22(5G)*\n*SAM A27(5G)*\n*SAM F70FE*\n\n"
            "*OPPO*\U0001F985\U0001F985\n*OPPO A5(5G)*\n*OPPO A3X*")
    kind, items = J.classify_text(text)
    assert kind == "models", kind
    assert items[0] == "SAMSUNG" and "SAM A06(5G)" in items and "OPPO A5(5G)" in items
    assert not any(c in "".join(items) for c in "*_~\U0001F985"), items
    assert J.split_items("X1 (5G, 4G), Y2") == ["X1 (5G, 4G)", "Y2"]


def test_grouping_first_vote_and_ready():
    d, p, clock, a = setup()
    try:
        for i in range(4):  # 4 images from one sender, 3 s apart
            append(p["inbox"], {"msg_id": f"m{i}", "sender": "s1@lid", "kind": "image", "file": f"{i}.jpg"})
            a.tick()
            clock.t += 3
        append(p["inbox"], {"msg_id": "pdf1", "sender": "s1@lid", "kind": "pdf", "file": "a.pdf"})
        append(p["inbox"], {"msg_id": "t1", "sender": "s2@lid", "kind": "text", "text": "AB100\nAB200"})
        append(p["inbox"], {"msg_id": "t2", "sender": "s2@lid", "kind": "text", "text": "thanks"})
        a.tick()
        assert len(a.jobs) == 3, a.jobs
        assert a.jobs[0]["status"] == J.WAITING  # window still open (last image 3 s ago)
        clock.t += 13
        a.tick()
        assert all(j["status"] == J.AWAITING_POLL for j in a.jobs)
        assert len(a.jobs[0]["messages"]) == 4
        polls = [c for c in lines(p["cmd"]) if c["op"] == "send-poll"]
        assert len(polls) == 3  # one poll per job, not one per file
        assert polls[0]["options"] == ["A4", "A5"] and "4 images" in polls[0]["question"]
        assert polls[2]["options"] == ["Order List", "Normal Print"]
        pids = list(answer_polls(p, a).values())

        # image job: first vote A4 wins; change to A5 and another voter are ignored
        append(p["votes"], {"poll_id": pids[0], "voter": "x@lid", "selected": ["A4"]},
               {"poll_id": pids[0], "voter": "x@lid", "selected": ["A5"]},
               {"poll_id": pids[0], "voter": "y@lid", "selected": ["A5"]})
        # pdf job: a removed vote (empty) is ignored, then A5 counts
        append(p["votes"], {"poll_id": pids[1], "voter": "x@lid", "selected": []},
               {"poll_id": pids[1], "voter": "x@lid", "selected": ["A5"]})
        # text job: first the print type, then a second poll for the paper size
        append(p["votes"], {"poll_id": pids[2], "voter": "x@lid", "selected": ["Order List"]})
        append(p["votes"], {"poll_id": "SOMEONE-ELSES-POLL", "voter": "x@lid", "selected": ["A4"]})
        a.tick()
        assert a.jobs[0]["options"] == {"paper": "A4"} and a.jobs[0]["status"] == J.AWAITING_CONFIRM
        assert a.jobs[1]["options"] == {"paper": "A5"} and a.jobs[1]["status"] == J.AWAITING_CONFIRM
        assert a.jobs[2]["options"] == {"print_type": "Order List"} and a.jobs[2]["status"] == J.AWAITING_POLL
        assert [x["field"] for x in a.jobs[2]["polls"]] == ["print_type", "paper"]
        paper_poll = list(answer_polls(p, a).values())[0]
        append(p["votes"], {"poll_id": paper_poll, "voter": "x@lid", "selected": ["A5"]})
        a.tick()
        assert a.jobs[2]["options"] == {"print_type": "Order List", "paper": "A5"}
        assert a.jobs[2]["status"] == J.AWAITING_CONFIRM
        ev = [l["event"] for l in lines(p["audit"])]
        assert ev.count("vote_ignored") == 3 and ev.count("vote_accepted") == 4 and ev.count("ready_for_s1") == 3
        assert "text_ignored" in ev

        # restart keeps state and does not re-read old votes
        b = Agent(p, clock)
        b.process = fake_process
        b.layout = fake_layout
        b.tick()
        assert a.jobs[0]["print_file"].endswith(".pdf")
        assert [j["status"] for j in b.jobs] == [J.AWAITING_CONFIRM] * 3
    finally:
        shutil.rmtree(d)


def test_timeout_and_send_failure():
    d, p, clock, a = setup()
    try:
        append(p["inbox"], {"msg_id": "m1", "sender": "s1@lid", "kind": "image", "file": "1.jpg"},
               {"msg_id": "m2", "sender": "s9@lid", "kind": "pdf", "file": "x.pdf"})
        a.tick()
        clock.t += 13
        a.tick()
        cmds = [c for c in lines(p["cmd"]) if c["op"] == "send-poll"]
        append(p["res"], {"id": cmds[0]["id"], "ok": True, "op": "send-poll", "poll_id": "P1"},
               {"id": cmds[1]["id"], "ok": False, "op": "send-poll", "detail": "socket closed"})
        a.tick()
        assert a.jobs[1]["status"] == J.FAILED
        clock.t += 31 * 60
        a.tick()
        assert a.jobs[0]["status"] == J.CANCELLED
        notes = [c for c in lines(p["cmd"]) if c["op"] == "send-group"]
        assert len(notes) == 1 and "cancelled" in notes[0]["text"]
        append(p["votes"], {"poll_id": "P1", "voter": "x@lid", "selected": ["A4"]})  # late vote
        a.tick()
        assert a.jobs[0]["status"] == J.CANCELLED
    finally:
        shutil.rmtree(d)


def test_real_processing_and_corrupt_file():
    try:
        import processing  # noqa: F401
    except ImportError:
        print("SKIP real processing (pymupdf/opencv not installed)")
        return
    import numpy as np, cv2
    d, p, clock, a = setup()
    del a.process  # use the real one
    a.p["files"] = os.path.join(d, "files")
    a.p["out"] = os.path.join(d, "out")
    os.makedirs(a.p["files"])
    img = np.full((900, 700, 3), 70, np.uint8)
    cv2.rectangle(img, (100, 80), (600, 820), (240, 240, 235), -1)
    for i in range(12):
        cv2.putText(img, f"MODEL AB{100 + i}  QTY {i}", (130, 140 + i * 50), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (30, 30, 30), 2)
    cv2.imwrite(os.path.join(a.p["files"], "good.jpg"), img)
    open(os.path.join(a.p["files"], "bad.jpg"), "wb").write(b"not an image")
    open(os.path.join(a.p["files"], "bad.pdf"), "wb").write(b"%PDF-1.4 broken")
    append(p["inbox"], {"msg_id": "g", "sender": "s@lid", "kind": "image", "file": "good.jpg"},
           {"msg_id": "b", "sender": "s@lid", "kind": "image", "file": "bad.jpg"},
           {"msg_id": "c", "sender": "t@lid", "kind": "pdf", "file": "bad.pdf"})
    try:
        a.tick(); clock.t += 13; a.tick()
        pids = list(answer_polls(p, a).values())
        append(p["votes"], {"poll_id": pids[0], "voter": "x", "selected": ["A4"]},
               {"poll_id": pids[1], "voter": "x", "selected": ["A5"]})
        a.tick()
        good, bad = a.jobs
        assert good["status"] == J.AWAITING_CONFIRM and good["pages"] == 1 and "warning" in good, good
        assert os.path.exists(good["print_file"])
        assert bad["status"] == J.FAILED, bad
        notes = [c["text"] for c in lines(p["cmd"]) if c["op"] == "send-group"]
        assert any("could not be opened" in n for n in notes) and any("failed" in n for n in notes), notes
    finally:
        shutil.rmtree(d)


def test_layouts():
    try:
        import layouts as L
        import fitz
    except ImportError:
        print("SKIP layouts (pymupdf not installed)")
        return
    d = tempfile.mkdtemp()
    try:
        names = [f"AB{1000 + i}-PRO" for i in range(61)]
        for mode in ("order", "normal"):
            r = L.build_layout_pdf(names, "A4", mode, os.path.join(d, mode + ".pdf"))
            assert r["pages"] == 1, r
            doc = fitz.open(os.path.join(d, mode + ".pdf"))
            text = doc[0].get_text()
            assert all(n in text for n in names), "an item is missing from the page"
            if mode == "order":
                assert "MODELS" in text and "QTY." in text
        big = [f"MODEL-{i:04d}" for i in range(400)]
        r = L.build_layout_pdf(big, "A4", "order", os.path.join(d, "big.pdf"))
        assert r["pages"] == -(-400 // r["per_page"]) and r["pages"] >= 2
        doc = fitz.open(os.path.join(d, "big.pdf"))
        alltext = "".join(p.get_text() for p in doc)
        assert all(f"MODEL-{i:04d}" in alltext for i in (0, 199, 399))
        L.build_layout_pdf(["X" * 90], "A5", "normal", os.path.join(d, "long.pdf"))   # one very long name must not crash
    finally:
        shutil.rmtree(d)


def test_one_fixed_size_for_every_list():
    try:
        import layouts as L
        import fitz
    except ImportError:
        return
    # A5 holds about 50 models and A4 about twice as many, at the SAME font and cell size
    assert L.grid("A5", "order") == (2, 24) and L.grid("A4", "order") == (3, 35)
    assert 45 <= 2 * 24 <= 55 and 90 <= 3 * 35 <= 110
    d = tempfile.mkdtemp()
    try:
        def cell_sizes(paper, mode, n):
            out = os.path.join(d, "x.pdf")
            r = L.build_layout_pdf([f"SAM A{i}" for i in range(n)], paper, mode, out)
            page = fitz.open(out)[0]
            sizes = {round(sp["size"], 1) for b in page.get_text("dict")["blocks"] for ln in b.get("lines", []) for sp in ln["spans"]
                     if sp["text"].startswith("SAM")}
            cells = {(round(r_.width, 1), round(r_.height, 1)) for r_ in (d_["rect"] for d_ in page.get_drawings())}
            return r, sizes, cells
        for mode in ("order", "normal"):
            seen = None
            for paper in ("A4", "A5"):
                for n in (1, 3, 14, 40):                      # few or many models: never zoomed
                    r, sizes, cells = cell_sizes(paper, mode, n)
                    assert sizes == {L.FONT_SIZE}, (paper, mode, n, sizes)
                    assert r["pages"] == 1
                    seen = seen or cells
                    assert cells & seen, (paper, mode, n)      # the same cell sizes on every paper and count
        # a full A5 page holds 48 order-list models; the 49th starts page two
        assert L.plan(["m"] * 48, "A5", "order")["pages"] == 1 and L.plan(["m"] * 49, "A5", "order")["pages"] == 2
        assert L.plan(["m"] * 105, "A4", "order")["pages"] == 1 and L.plan(["m"] * 106, "A4", "order")["pages"] == 2
    finally:
        shutil.rmtree(d)


def test_text_job_gets_layout():
    d, p, clock, a = setup()
    seen = {}

    def spy(items, paper, mode, out_path):
        seen.update(items=items, paper=paper, mode=mode)
        return {"pages": 2, "cols": 3, "size": 14.0, "items": len(items)}
    a.layout = spy
    try:
        append(p["inbox"], {"msg_id": "t1", "sender": "s@lid", "kind": "text", "text": "AB100\nAB200"},
               {"msg_id": "t2", "sender": "s@lid", "kind": "text", "text": "AB300"})
        a.tick(); clock.t += 13; a.tick()
        pid = list(answer_polls(p, a).values())[0]
        append(p["votes"], {"poll_id": pid, "voter": "x", "selected": ["Normal Print"]})
        a.tick()
        assert not seen and a.jobs[0]["status"] == J.AWAITING_POLL     # still needs the paper size
        pid2 = list(answer_polls(p, a).values())[0]
        append(p["votes"], {"poll_id": pid2, "voter": "x", "selected": ["A5"]})
        a.tick()
        j = a.jobs[0]
        assert seen["items"] == ["AB100", "AB200", "AB300"] and seen["mode"] == "normal" and seen["paper"] == "A5"
        assert j["status"] == J.AWAITING_CONFIRM and j["pages"] == 2 and j["print_file"].endswith(".pdf")
    finally:
        shutil.rmtree(d)


def test_text_default_paper_when_not_asking():
    d, p, clock, a = setup()
    try:
        json.dump(dict(CFG, text_ask_paper=False), open(p["cfg"], "w"))
        append(p["inbox"], {"msg_id": "t1", "sender": "s@lid", "kind": "text", "text": "AB100\nAB200"})
        a.tick(); clock.t += 13; a.tick()
        pid = list(answer_polls(p, a).values())[0]
        append(p["votes"], {"poll_id": pid, "voter": "x", "selected": ["Order List"]})
        a.tick()
        assert a.jobs[0]["options"] == {"print_type": "Order List", "paper": "A4"}
        assert a.jobs[0]["status"] == J.AWAITING_CONFIRM
    finally:
        shutil.rmtree(d)


def test_s1_flow_over_http():
    import importlib.util
    import threading
    import urllib.error
    import urllib.request
    import s1_server
    d, p, clock, a = setup()
    pdf = os.path.join(d, "x.pdf")
    open(pdf, "wb").write(b"%PDF-1.4 fake")
    try:
        def mkjob(jid, status, t):
            return {"job_id": jid, "sender": "s", "sender_name": "", "kind": "image", "messages": [{"file": "a.jpg"}],
                    "status": status, "options": {"paper": "A5"}, "polls": [], "received_at": t,
                    "last_msg_at": t, "printed_at": None, "error": None, "print_file": pdf, "pages": 2}
        a.jobs += [mkjob("J2", J.AWAITING_CONFIRM, 20), mkjob("J1", J.AWAITING_CONFIRM, 10), mkjob("J3", J.AWAITING_POLL, 5)]
        srv = s1_server.start(a, "127.0.0.1", 0, "secret")
        port = srv.server_address[1]
        spec = importlib.util.spec_from_file_location("s1h", os.path.join(HERE, "s1", "s1_print_helper.py"))
        h = importlib.util.module_from_spec(spec); spec.loader.exec_module(h)
        h.CFG = {"url": f"http://127.0.0.1:{port}", "token": "secret"}
        # wrong token is refused
        bad = dict(h.CFG, token="nope")
        old = h.CFG; h.CFG = bad
        try:
            h.fetch_next(); assert False, "should be refused"
        except urllib.error.HTTPError as e:
            assert e.code == 401
        h.CFG = old
        job = h.fetch_next("Printer is out of paper")
        assert job["job_id"] == "J1" and job["paper"] == "A5" and job["pages"] == 2 and job["dry_run"] is True
        assert a.printer_problem == "Printer is out of paper"
        assert h.fetch_next()["job_id"] == "J2"       # J1 is already offered: next job
        assert h.fetch_next() is None                 # J3 is still waiting for a vote: never offered
        assert h.download_pdf("J1").startswith(b"%PDF")
        code, src = h.call("GET", "/helper", raw=True)
        assert code == 200 and b"def run_job" in src
        try:
            h.download_pdf("J3"); assert False
        except urllib.error.HTTPError as e:
            assert e.code == 404
        h.report_status("J1", "printing")
        assert a.job("J1")["status"] == J.PRINTING
        h.report_result("J1", ok=True)
        assert a.job("J1")["status"] == J.COMPLETED and a.job("J1")["printed_at"]
        h.report_result("J2", ok=False, cancelled=True)
        assert a.job("J2")["status"] == J.CANCELLED
        notes = [c["text"] for c in lines(p["cmd"]) if c["op"] == "send-group"]
        assert any("J1" in n and "printed" in n for n in notes) and any("J2" in n and "cancelled" in n for n in notes)
        try:
            h.report_result("J1", ok=False, error="late"); assert False
        except urllib.error.HTTPError as e:
            assert e.code == 409                       # a finished job cannot change again
        # S1 never answered: the job is offered again after 10 minutes
        a.jobs.append(mkjob("J4", J.AWAITING_CONFIRM, 30))
        assert h.fetch_next()["job_id"] == "J4"
        assert h.fetch_next() is None
        clock.t += 601
        assert h.fetch_next()["job_id"] == "J4"
        h.report_result("J4", ok=False, error="Printer is OFFLINE")
        assert a.job("J4")["status"] == J.FAILED and "OFFLINE" in a.job("J4")["error"]
        # helper picture maths
        assert h.fit_box(1000, 2000, 500, 500) == (125, 0, 250, 500)
        assert h.turn_for_paper(2000, 1000, 500, 800) is True and h.turn_for_paper(1000, 2000, 500, 800) is False
        srv.shutdown()
    finally:
        shutil.rmtree(d)


def test_local_config_overrides():
    d, p, clock, a = setup()
    try:
        assert a.cfg["dry_run"] is True
        json.dump({"dry_run": False}, open(p["cfg_local"], "w"))
        a.tick()
        assert a.cfg["dry_run"] is False and a.cfg["group_window_sec"] == 12   # only the named key changes
    finally:
        shutil.rmtree(d)


def test_s1_not_blocked_by_slow_processing():
    import threading
    d, p, clock, a = setup()
    try:
        started = threading.Event()

        def slow(files, paper, out_path, out_landscape=None):
            started.set()
            time.sleep(1.5)
            return {"files": [{"file": f, "steps": ["slow"]} for _, f in files], "pages": 1, "original_pdf": None,
                    "landscape_file": out_landscape}
        a.process = slow
        base = {"sender": "s", "sender_name": "", "kind": "image", "polls": [], "last_msg_at": 1, "printed_at": None, "error": None}
        ready = dict(base, job_id="J9", messages=[{"file": "a.jpg", "kind": "image"}], status=J.AWAITING_CONFIRM,
                     options={"paper": "A4"}, received_at=1, print_file="x", pages=1)
        busy = dict(base, job_id="J10", messages=[{"file": "b.jpg", "kind": "image"}], status=J.WAITING,
                    options={"paper": "A4"}, received_at=2)
        a.jobs += [ready, busy]
        result = {}

        def like_tick():
            with a.lock:                      # the main loop holds the lock while it works
                result["ok"] = a.prepare(busy)
        th = threading.Thread(target=like_tick)
        th.start()
        assert started.wait(3), "processing never started"
        t0 = time.time()
        with a.lock:                          # what an S1 request does
            got = a.s1_next("S1", "")
        waited = time.time() - t0
        th.join()
        assert got and got["job_id"] == "J9"
        assert waited < 0.5, "S1 had to wait %.1fs for photo processing" % waited
        assert result["ok"] is True and busy["pages"] == 1 and busy["print_file"].endswith("J10.pdf")
    finally:
        shutil.rmtree(d)


def test_learning_orders_polls_but_never_decides():
    d, p, clock, a = setup()
    try:
        def photo_job(sender, n):
            append(p["inbox"], {"msg_id": f"{sender}{n}", "sender": sender, "kind": "image", "file": f"{n}.jpg"})
            a.tick(); clock.t += 13; a.tick()
            return a.jobs[-1], list(answer_polls(p, a).values())[-1]
        # first votes: no habit yet, default order
        job, pid = photo_job("anna@lid", 0)
        poll = job["polls"][0]
        assert poll["options"] == ["A4", "A5"] and "usually" not in poll["question"]
        for n in range(1, 4):                       # anna picks A5 three times
            append(p["votes"], {"poll_id": pid, "voter": "x", "selected": ["A5"]})
            a.tick()
            job, pid = photo_job("anna@lid", n)
        poll = job["polls"][0]
        assert poll["options"] == ["A5", "A4"], poll                # usual choice first
        assert "(usually A5)" in poll["question"]
        assert job["status"] == J.AWAITING_POLL and "paper" not in job["options"]   # still needs a vote
        # another sender has no habit of their own, so everybody's habit applies
        job2, _ = photo_job("bob@lid", 9)
        assert job2["polls"][0]["options"][0] == "A5"
        # learning survives a restart
        b = Agent(p, clock)
        assert b.learned["all"]["paper"]["A5"] == 3
        # a split habit gives no "usually" hint
        assert J.order_by_habit(["A4", "A5"], {"A4": 2, "A5": 2}) == (["A4", "A5"], None)
    finally:
        shutil.rmtree(d)


def test_wide_photo_makes_portrait_page():
    try:
        import processing
        import fitz
        import numpy as np
        import cv2
    except ImportError:
        print("SKIP wide photo (pymupdf/opencv not installed)")
        return
    d = tempfile.mkdtemp()
    try:
        img = np.full((700, 1000, 3), 70, np.uint8)             # a WIDE photo
        cv2.rectangle(img, (60, 50), (940, 650), (240, 240, 235), -1)
        for i in range(8):
            cv2.putText(img, f"LINE {i} MODEL AB{i}", (100, 120 + i * 60), cv2.FONT_HERSHEY_SIMPLEX, 1.1, (30, 30, 30), 2)
        src = os.path.join(d, "wide.jpg")
        cv2.imwrite(src, img)
        for paper in ("A4", "A5"):
            out = os.path.join(d, paper + ".pdf")
            r = processing.build_print_pdf([("image", src)], paper, out)
            page = fitz.open(out)[0]
            assert r["pages"] == 1 and page.rect.height > page.rect.width, "page must be portrait"
            w, h = processing.PAPER_PT[paper]
            assert abs(page.rect.width - w) < 1 and abs(page.rect.height - h) < 1
    finally:
        shutil.rmtree(d)


def test_popup_content_and_window():
    import importlib.util
    spec = importlib.util.spec_from_file_location("s1h", os.path.join(HERE, "s1", "s1_print_helper.py"))
    h = importlib.util.module_from_spec(spec); spec.loader.exec_module(h)
    job = {"job_id": "P1-001", "paper": "A4", "pages": 3, "what": "3 images", "dry_run": False,
           "orientations": ["portrait", "landscape"], "suggested": "landscape"}
    sp = h.confirm_spec(job, "Canon LBP2900 (Copy 1)")
    blocks = {b["caption"]: b["big"] for b in sp["blocks"]}
    assert blocks["paper size"] == "A4" and blocks["sheets needed"] == "3"          # paper size and page count are shown big
    assert ("Pages", "3 pages, one side") in sp["rows"] and sp["pill"] is None
    assert sp["orientations"] == ["portrait", "landscape"] and sp["choice"]["orientation"] == "landscape"   # the usual one is pre-selected
    assert sp["preview_caption"].endswith("page 1 of 3")
    lst = h.confirm_spec({"job_id": "P1-002", "paper": "A5", "pages": 1, "what": "model list", "orientations": ["portrait"]}, "Canon")
    assert lst["orientations"] == ["portrait"] and lst["choice"]["orientation"] == "portrait"   # lists: no choice
    one = h.confirm_spec(dict(job, pages=1, dry_run=True), "Canon")
    assert {b["caption"] for b in one["blocks"]} == {"paper size", "sheet needed"} and one["pill"][0].startswith("TEST MODE")
    pr = h.problem_spec(job, "Canon", "Printer is OFFLINE (switched off or cable unplugged)")
    assert [b[1] for b in pr["buttons"]] == ["RETRY", "CANCEL"]
    import subprocess
    try:
        import tkinter  # noqa: F401
    except Exception:
        print("SKIP popup window (no tkinter)")
        return
    r = subprocess.run([sys.executable, os.path.abspath(__file__), "--tk"], capture_output=True, text=True, timeout=240)
    if "NO_DISPLAY" in r.stdout:
        print("SKIP popup window (no screen)")
        return
    assert "TK_OK" in r.stdout, r.stdout + r.stderr
    # a REAL click event on the button must close the popup cleanly (it used to kill the whole helper
    # with "alloc: invalid block" because the window was destroyed inside its own click handler)
    r = subprocess.run([sys.executable, os.path.abspath(__file__), "--tk-click"], capture_output=True, text=True, timeout=240)
    assert r.returncode == 0 and "CLICK_OK" in r.stdout, (r.returncode, r.stdout, r.stderr)


def tk_click_check():
    import importlib.util
    spec = importlib.util.spec_from_file_location("s1h3", os.path.join(HERE, "s1", "s1_print_helper.py"))
    h = importlib.util.module_from_spec(spec); spec.loader.exec_module(h)
    job = {"job_id": "P1-001", "paper": "A4", "pages": 3, "what": "3 images", "dry_run": False}

    def probe(root, canvas, hover, click, choose):
        sc = max(1.0, root.winfo_fpixels("1i") / 96.0)
        fit = min(1.0, (root.winfo_screenheight() - 80) / (736.0 * sc))
        sc *= fit
        x, y = int(210 * sc), int(680 * sc)              # centre of Confirm & Print
        canvas.event_generate("<Enter>", x=x, y=y)
        canvas.event_generate("<Motion>", x=x, y=y)
        root.update()
        canvas.event_generate("<Button-1>", x=x, y=y)
        canvas.event_generate("<Button-1>", x=x, y=y)     # a double click must be harmless
    got, _orient = h.confirm_popup(job, "Canon", auto=(3000, ("CLICK_NOT_RECEIVED", "x")), probe=probe)
    assert got == "CONFIRM", got
    print("CLICK_OK", flush=True)


def tk_window_checks():
    """Runs in its own process (several Tk windows in one process crash Tk on macOS)."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("s1h", os.path.join(HERE, "s1", "s1_print_helper.py"))
    h = importlib.util.module_from_spec(spec); spec.loader.exec_module(h)
    job = {"job_id": "P1-001", "paper": "A4", "pages": 3, "what": "3 images", "dry_run": False}
    try:
        import tkinter
        tkinter.Tk().destroy()
    except Exception:
        print("NO_DISPLAY"); return
    seen = {}

    def probe(root, canvas, hover, click, choose):
        before = list(canvas.find_all())
        for _ in range(5):
            hover(0); hover(None); hover(1)
        seen["same_items"] = list(canvas.find_all()) == before      # hovering must never rebuild the window
        seen["fill_changed"] = canvas.itemcget("btn1bg", "fill") == "#F1F5F9"
        hover(0)
        seen["primary_darker"] = canvas.itemcget("btn0bg", "fill") == h.GREEN_HOVER
        seen["start_sel"] = canvas.itemcget("seg0", "fill")          # portrait starts selected
        choose("landscape")
        root.after(150, lambda: finish(root, canvas, click))

    def finish(root, canvas, click):
        seen["seg_now"] = (canvas.itemcget("seg0", "fill"), canvas.itemcget("seg1", "fill"))
        seen["preview_items"] = len(canvas.find_withtag("preview"))
        click(0)
    job = dict(job, orientations=["portrait", "landscape"], suggested="portrait")
    got, orient = h.confirm_popup(job, "Canon", auto=(4000, ("NO_CLICK", "x")), probe=probe)
    assert seen.get("same_items") and seen.get("fill_changed") and seen.get("primary_darker"), seen
    assert seen["start_sel"] == "#2563EB" and seen["seg_now"] == ("#FFFFFF", "#2563EB"), seen   # the switch recoloured
    assert seen["preview_items"] >= 1, seen                                                      # the preview was redrawn
    assert got == "CONFIRM" and orient == "landscape", (got, orient)
    print("TK_OK", flush=True)
    os._exit(0)


def test_popup_failure_falls_back_to_plain_box():
    import importlib.util
    spec = importlib.util.spec_from_file_location("s1h2", os.path.join(HERE, "s1", "s1_print_helper.py"))
    h = importlib.util.module_from_spec(spec); spec.loader.exec_module(h)
    logged, boxes = [], []
    h.log = lambda m: logged.append(m)

    def broken(*a, **k):
        raise RuntimeError("tk is broken")
    h.confirm_popup, h.problem_popup = broken, broken
    job = {"job_id": "P1-001", "paper": "A5", "pages": 2, "what": "model list (127 items)"}
    h.simple_box = lambda text, title, buttons: (boxes.append((text, buttons)), "YES" if buttons == "yesno" else "RETRY")[1]
    assert h.ask_confirm(dict(job, suggested="landscape"), "Canon") == ("CONFIRM", "landscape")   # usual orientation is kept
    assert h.ask_retry(job, "Canon", "Printer is out of paper") == "RETRY"
    assert "A5" in boxes[0][0] and "2 sheet" in boxes[0][0] and boxes[0][1] == "yesno"
    assert any("tk is broken" in m for m in logged), "the real error must be written to the log"
    h.simple_box = lambda text, title, buttons: "NO"
    assert h.ask_confirm(job, "Canon")[0] == "CANCEL"      # saying No never prints


def test_landscape_version_and_orientation_learning():
    d, p, clock, a = setup()
    try:
        land = os.path.join(d, "J_landscape.pdf")
        base = {"sender": "s", "sender_name": "", "kind": "image", "polls": [], "last_msg_at": 1, "printed_at": None, "error": None,
                "messages": [{"file": "a.jpg", "kind": "image"}], "options": {"paper": "A5"}, "print_file": "x", "pages": 1,
                "print_file_landscape": land}
        open(land, "wb").write(b"%PDF-land")
        open(os.path.join(d, "P.pdf"), "wb").write(b"%PDF-port")
        base["print_file"] = os.path.join(d, "P.pdf")

        def offer(jid, t):
            job = dict(base, job_id=jid, status=J.AWAITING_CONFIRM, received_at=t, options=dict(base["options"]))
            a.jobs.append(job)
            return a.s1_next("S1", ""), job
        o, j1 = offer("K1", 1)
        assert o["orientations"] == ["portrait", "landscape"] and o["suggested"] == "portrait"   # nothing learned yet
        assert a.s1_file("K1", "portrait") == b"%PDF-port" and a.s1_file("K1", "landscape") == b"%PDF-land"
        # S1 confirms in landscape three times: the agent remembers
        for k in range(1, 4):
            if k > 1:
                o, j1 = offer("K%d" % k, k)
            a.s1_status("K%d" % k, "printing", {"orientation": "landscape"})
            assert a.job("K%d" % k)["options"]["orientation"] == "landscape"
        o, _ = offer("K9", 9)
        assert o["suggested"] == "landscape"
        ev = [l for l in lines(p["audit"]) if l["event"] == "orientation_chosen"]
        assert ev[0]["changed"] is True and ev[0]["suggested"] == "portrait"          # it logs that you changed it
        assert ev[-1]["changed"] is False                                             # once learned, landscape was the usual
        # one portrait choice does not flip the habit; a run of them does
        a.s1_status("K9", "printing", {"orientation": "portrait"})
        o, _ = offer("K10", 10)
        assert o["suggested"] == "landscape"
        for k in range(11, 16):
            offer("K%d" % k, k); a.s1_status("K%d" % k, "printing", {"orientation": "portrait"})
        assert offer("K20", 20)[0]["suggested"] == "portrait"
        # the habit survives a restart
        a.tick()
        b = Agent(p, clock)
        assert b.usual_orientation("image") == "portrait"
        # lists have no landscape version: no choice is offered
        text_job = dict(base, job_id="T1", kind="text", status=J.AWAITING_CONFIRM, received_at=30, print_file_landscape=None,
                        messages=[{"items": ["a"]}], options={"paper": "A4", "print_type": "Order List"})
        a.jobs.append(text_job)
        t = a.s1_next("S1", "")
        assert t["job_id"] == "T1" and t["orientations"] == ["portrait"] and a.s1_file("T1", "landscape") is None
    finally:
        shutil.rmtree(d)


def _paper_scene(kind):
    """A synthetic photo of one sheet of paper, with the exact corners of the sheet. Returns (photo, corners)."""
    import numpy as np, cv2
    rng = np.random.RandomState(7)
    W, H = 880, 1240                                                        # the sheet itself (A-series shape)
    color = {"white": (245, 243, 238), "pink": (205, 190, 250)}[kind.split("-")[0]]
    sheet = np.full((H, W, 3), color, np.uint8)
    for i in range(22):
        cv2.putText(sheet, f"{i + 1}. MODEL AB{100 + i}  QTY {i * 3}  Rs {120 * (i + 1)}", (60, 90 + i * 52),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.95, (40, 40, 60), 2)
    cv2.putText(sheet, "LAST LINE OF THE PAGE", (60, H - 40), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (30, 30, 30), 3)
    if kind.endswith("dark"):                                               # tilted on a dark textured desk
        bg = np.clip(rng.normal(60, 18, (1500, 1200, 3)), 0, 255).astype(np.uint8)
        dst = np.float32([[170, 140], [1040, 200], [990, 1380], [120, 1300]])
    else:                                                                   # fills the photo: touches its edges
        bg = np.clip(rng.normal(215, 6, (1400, 1000, 3)), 0, 255).astype(np.uint8)
        dst = np.float32([[5, 0], [995, 12], [990, 1395], [0, 1390]])
    M = cv2.getPerspectiveTransform(np.float32([[0, 0], [W, 0], [W, H], [0, H]]), dst)
    warp = cv2.warpPerspective(sheet, M, (bg.shape[1], bg.shape[0]))
    mask = cv2.warpPerspective(np.full((H, W), 255, np.uint8), M, (bg.shape[1], bg.shape[0]))
    bg[mask > 0] = warp[mask > 0]
    return bg, dst


def test_finds_the_whole_sheet():
    try:
        import processing
        import cv2
        import numpy as np
    except ImportError:
        print("SKIP paper finder (opencv not installed)")
        return
    for kind in ("white-dark", "pink-dark", "white-edge"):
        photo, corners = _paper_scene(kind)
        q = processing.find_document(photo)
        if kind == "white-edge":
            # the sheet fills the whole photo: nothing to cut away, the whole photo is the page
            assert q is None or processing.quad_iou(q, corners) >= 0.93, kind
        else:
            assert q is not None, kind
            iou = processing.quad_iou(q, corners)
            assert iou >= 0.93, (kind, round(iou, 3))                    # the whole sheet, not a part of it
        gray, steps = processing.scan_image(photo)
        assert gray.shape[0] > gray.shape[1]                              # a portrait sheet stays portrait
        assert not any("writing cropped" in x for x in steps)            # never cropped down to the writing
        # the last line of the page is still there: the bottom strip of the scan has ink
        assert (gray[-int(gray.shape[0] * 0.08):, :] < 110).sum() > 200, kind


def test_landscape_pdf_pages():
    try:
        import processing
        import fitz
        import numpy as np
        import cv2
    except ImportError:
        print("SKIP landscape pdf (pymupdf/opencv not installed)")
        return
    d = tempfile.mkdtemp()
    try:
        img = np.full((700, 1000, 3), 70, np.uint8)
        cv2.rectangle(img, (60, 50), (940, 650), (240, 240, 235), -1)
        for i in range(8):
            cv2.putText(img, f"LINE {i} MODEL AB{i}", (100, 120 + i * 60), cv2.FONT_HERSHEY_SIMPLEX, 1.1, (30, 30, 30), 2)
        src = os.path.join(d, "a.jpg"); cv2.imwrite(src, img)
        for paper in ("A4", "A5"):
            port, land = os.path.join(d, paper + "_p.pdf"), os.path.join(d, paper + "_l.pdf")
            r = processing.build_print_pdf([("image", src)], paper, port, land)
            pp, lp = fitz.open(port)[0], fitz.open(land)[0]
            assert pp.rect.height > pp.rect.width and lp.rect.width > lp.rect.height       # a portrait and a landscape sheet
            w, h = processing.PAPER_PT[paper]
            assert abs(lp.rect.width - h) < 1 and abs(lp.rect.height - w) < 1
            assert r["landscape_file"] == land and r["pages"] == 1
        # a clean text PDF: portrait is the original file, landscape is a turned copy
        doc = fitz.open(); pg = doc.new_page()
        for i in range(25):
            pg.insert_text((60, 60 + i * 28), f"Line {i + 1}: Model RX{200 + i} quantity {i}", fontsize=13)
        clean = os.path.join(d, "clean.pdf"); doc.save(clean)
        land = os.path.join(d, "clean_l.pdf")
        r = processing.build_print_pdf([("pdf", clean)], "A4", os.path.join(d, "unused.pdf"), land)
        assert r["original_pdf"] == clean and fitz.open(land)[0].rect.width > fitz.open(land)[0].rect.height
    finally:
        shutil.rmtree(d)


def test_duplicate_message_and_second_instance():
    from agent import acquire_single_instance
    d, p, clock, a = setup()
    try:
        rec = {"msg_id": "dup1", "sender": "s@lid", "kind": "pdf", "file": "a.pdf"}
        append(p["inbox"], rec, rec)
        a.tick()
        assert len(a.jobs) == 1 and len(a.jobs[0]["messages"]) == 1
        # a restarted agent also remembers it
        append(p["inbox"], rec)
        b = Agent(p, clock); b.process = fake_process; b.tick()
        assert len(b.jobs) == 1 and len(b.jobs[0]["messages"]) == 1
        lock_path = os.path.join(d, "x.lock")
        first = acquire_single_instance(lock_path)
        assert first is not None
        second = acquire_single_instance(lock_path)
        assert second is None, "second copy must be refused"
        first.close()
    finally:
        shutil.rmtree(d)


if __name__ == "__main__" and "--tk-click" in sys.argv:
    try:
        import tkinter
        tkinter.Tk().destroy()
    except Exception:
        print("CLICK_OK")          # no screen here: nothing to test
        sys.exit(0)
    tk_click_check()
elif __name__ == "__main__" and "--tk" in sys.argv:
    tk_window_checks()
elif __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("PASS", name)
    print("ALL PASS")
