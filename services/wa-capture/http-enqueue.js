// http-enqueue.js Ã¢â‚¬â€ tiny HTTP endpoint that accepts an invoice PDF + group JID
// from the Zoho Chrome extension and appends a send-group-file command to the
// shared wa_commands.jsonl queue (drained by wa-commands.js on the live socket).
import http from "http";
import fs from "fs";
import path from "path";
import { fileURLToPath } from "url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const AGENT_DIR = process.env.WA_COMMUNITY_DIR
  || path.resolve(__dirname, "..", "..", "agents", "wa-community");
const CMD_FILE = process.env.WA_CMD_FILE || path.join(AGENT_DIR, "data", "wa_commands.jsonl");
const RESULT_FILE = process.env.WA_RESULT_FILE || path.join(AGENT_DIR, "data", "wa_results.jsonl");
const PORT = parseInt(process.env.ENQUEUE_PORT || "4110", 10);
const TOKEN = fs.readFileSync(path.join(__dirname, "enqueue.token"), "utf8").trim();
const MAP_FILE = path.join(__dirname, "invoice_group_map.json");
function readMap() { try { return JSON.parse(fs.readFileSync(MAP_FILE, "utf8")); } catch { return {}; } }
function writeMap(m) { try { fs.writeFileSync(MAP_FILE, JSON.stringify(m, null, 2)); } catch {} }
function mapKey(name, mobile) {
  const mob = String(mobile || "").replace(/\D/g, "");
  if (mob.length >= 10) return "mob:" + mob.slice(-10);
  return "name:" + String(name || "").trim().toLowerCase();
}

const log = (...a) => console.log(new Date().toISOString(), "[http-enqueue]", ...a);

function readResultFor(id, timeoutMs = 45000) {
  return new Promise((resolve) => {
    const deadline = Date.now() + timeoutMs;
    const tick = setInterval(() => {
      try {
        const lines = fs.readFileSync(RESULT_FILE, "utf8").split("\n").filter(Boolean);
        for (let i = lines.length - 1; i >= 0; i--) {
          const o = JSON.parse(lines[i]);
          if (o.id === id) { clearInterval(tick); return resolve(o); }
        }
      } catch {}
      if (Date.now() > deadline) { clearInterval(tick); resolve(null); }
    }, 1000);
  });
}

const server = http.createServer((req, res) => {
  // CORS so the extension (books.zoho.com origin) can call us
  res.setHeader("Access-Control-Allow-Origin", "*");
  res.setHeader("Access-Control-Allow-Headers", "Content-Type, X-Auth-Token");
  res.setHeader("Access-Control-Allow-Methods", "POST, OPTIONS");
  if (req.method === "OPTIONS") { res.writeHead(204); return res.end(); }

  if (req.method === "POST" && req.url === "/enqueue") {
    if ((req.headers["x-auth-token"] || "") !== TOKEN) {
      res.writeHead(401); return res.end(JSON.stringify({ ok: false, error: "bad token" }));
    }
    let body = "";
    req.on("data", (c) => { body += c; if (body.length > 25e6) req.destroy(); });
    req.on("end", async () => {
      let p;
      try { p = JSON.parse(body); } catch { res.writeHead(400); return res.end(JSON.stringify({ ok: false, error: "bad json" })); }
      const { group_jid, file_b64, filename, caption } = p;
      if (!group_jid || !file_b64) { res.writeHead(400); return res.end(JSON.stringify({ ok: false, error: "missing group_jid/file_b64" })); }
      const id = "ext-" + Date.now() + "-" + Math.random().toString(36).slice(2, 8);
      const cmd = { id, op: "send-group-file", group_jid, file_b64, filename: filename || "document.pdf", caption: caption || "" };
      try {
        fs.mkdirSync(path.dirname(CMD_FILE), { recursive: true });
        fs.appendFileSync(CMD_FILE, JSON.stringify(cmd) + "\n");
      } catch (e) { res.writeHead(500); return res.end(JSON.stringify({ ok: false, error: e.message })); }
      log("enqueued", id, "->", group_jid);
      const result = await readResultFor(id);
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify(result || { ok: false, error: "timed out waiting for send result", id }));
    });
    return;
  }

  if (req.method === "GET" && req.url === "/ping") {
    res.writeHead(200, { "Content-Type": "application/json" });
    return res.end(JSON.stringify({ ok: true, service: "http-enqueue" }));
  }

  if (req.method === "POST" && req.url === "/groups") {
    if ((req.headers["x-auth-token"] || "") !== TOKEN) { res.writeHead(401); return res.end(JSON.stringify({ ok:false, error:"bad token" })); }
    (async () => {
      const id = "list-" + Date.now() + "-" + Math.random().toString(36).slice(2,8);
      try {
        fs.mkdirSync(path.dirname(CMD_FILE), { recursive: true });
        fs.appendFileSync(CMD_FILE, JSON.stringify({ id, op: "list" }) + "\n");
      } catch (e) { res.writeHead(500); return res.end(JSON.stringify({ ok:false, error:e.message })); }
      const result = await readResultFor(id, 30000);
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify(result || { ok:false, error:"timed out listing groups" }));
    })();
    return;
  }

  if (req.method === "GET" && req.url.startsWith("/map")) {
    if ((req.headers["x-auth-token"] || "") !== TOKEN) { res.writeHead(401); return res.end(JSON.stringify({ ok:false, error:"bad token" })); }
    const u = new URL(req.url, "http://x");
    const key = mapKey(u.searchParams.get("name"), u.searchParams.get("mobile"));
    const m = readMap();
    res.writeHead(200, { "Content-Type": "application/json" });
    return res.end(JSON.stringify({ ok:true, mapping: m[key] || null, key }));
  }

  if (req.method === "POST" && req.url === "/map") {
    if ((req.headers["x-auth-token"] || "") !== TOKEN) { res.writeHead(401); return res.end(JSON.stringify({ ok:false, error:"bad token" })); }
    let body = ""; req.on("data", c => body += c);
    req.on("end", () => {
      let p; try { p = JSON.parse(body); } catch { res.writeHead(400); return res.end(JSON.stringify({ ok:false, error:"bad json" })); }
      const key = mapKey(p.name, p.mobile);
      const m = readMap(); m[key] = { group_jid: p.group_jid, group_name: p.group_name || "", name: p.name || "", mobile: p.mobile || "" };
      writeMap(m);
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ ok:true, key }));
    });
    return;
  }

  if (req.method === "POST" && req.url === "/create-group") {
    if ((req.headers["x-auth-token"] || "") !== TOKEN) { res.writeHead(401); return res.end(JSON.stringify({ ok:false, error:"bad token" })); }
    let body = ""; req.on("data", c => body += c);
    req.on("end", () => {
      (async () => {
        let p; try { p = JSON.parse(body); } catch { res.writeHead(400); return res.end(JSON.stringify({ ok:false, error:"bad json" })); }
        const mobile = String(p.mobile || "").replace(/\D/g, "");
        if (!p.subject || mobile.length < 10) { res.writeHead(400); return res.end(JSON.stringify({ ok:false, error:"subject and 10+ digit mobile required" })); }
        const id = "cg-" + Date.now() + "-" + Math.random().toString(36).slice(2,8);
        try {
          fs.mkdirSync(path.dirname(CMD_FILE), { recursive: true });
          fs.appendFileSync(CMD_FILE, JSON.stringify({ id, op: "create-group", subject: p.subject, mobile }) + "\n");
        } catch (e) { res.writeHead(500); return res.end(JSON.stringify({ ok:false, error:e.message })); }
        log("create-group enqueued", id, p.subject);
        const result = await readResultFor(id, 90000);
        res.writeHead(200, { "Content-Type": "application/json" });
        res.end(JSON.stringify(result || { ok:false, error:"timed out creating group", id }));
      })();
    });
    return;
  }
  res.writeHead(404); res.end(JSON.stringify({ ok: false, error: "not found" }));
});

server.listen(PORT, "0.0.0.0", () => log("listening on", PORT));