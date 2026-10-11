#!/usr/bin/env node
/**
 * tg-skip :: Telegram listener for the wa-community skip-list.
 *
 * Flow (approval-gated, owner-locked):
 *   1. ANYONE in the group posts:  @skip <name1>, <name2>
 *        -> we fuzzy-match each name against PENDING customers (via the Python
 *           skip_cli) and reply with a numbered confirmation block.
 *   2. The OWNER (TG_OWNER_ID) replies:  all approved   | skip approved <name>
 *        -> matching requests are applied: customer -> 'skipped' (never add/invite again).
 *      Or the owner replies:  don't skip <name>  | reject <name>
 *        -> those requests are rejected (customer stays in the normal loop).
 *   3. @skip-list        -> show awaiting requests + already-skipped customers.
 *      @unskip <name>    -> owner-only: bring a skipped customer back.
 *      @myid             -> bot replies with YOUR Telegram numeric id (used to
 *                           fill TG_OWNER_ID the first time).
 *
 * This process owns ONLY Telegram messaging. All DB reads/writes go through the
 * Python skip_cli (single DB owner = no SQLite write race). Node built-in https
 * + child_process only — no npm dependencies, memory-light, long-poll idle ~0.
 */
import https from "node:https";
import { spawn } from "node:child_process";
import { readFileSync, existsSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = path.resolve(__dirname, "..", "..");

// ---- config (env first, with sane VPS defaults) ---------------------------
function loadDotEnv() {
  // Minimal .env reader so this service can run standalone under NSSM without a
  // shell that already exported the vars. Does NOT override real env vars.
  const envPath = path.join(REPO_ROOT, ".env");
  if (!existsSync(envPath)) return;
  for (const raw of readFileSync(envPath, "utf8").split(/\r?\n/)) {
    const line = raw.trim();
    if (!line || line.startsWith("#")) continue;
    const eq = line.indexOf("=");
    if (eq < 0) continue;
    const k = line.slice(0, eq).trim();
    const v = line.slice(eq + 1).trim();
    if (!(k in process.env)) process.env[k] = v;
  }
}
loadDotEnv();

const TOKEN = process.env.TELEGRAM_TOKEN;
const CHAT_ID = process.env.TG_SKIP_CHAT_ID || process.env.TELEGRAM_CHAT_ID; // the group we listen in
const OWNER_ID = (process.env.TG_OWNER_ID || "").trim();                     // numeric TG user id allowed to approve
const PY = process.env.TG_SKIP_PYTHON ||
  (process.platform === "win32"
    ? path.join(REPO_ROOT, ".venv", "Scripts", "python.exe")
    : "python3");
const SKIP_CLI = path.join(REPO_ROOT, "agents", "wa-community", "skip_cli.py");
const POLL_TIMEOUT = 50; // long-poll seconds

function log(...a) {
  console.log(new Date().toISOString(), "[tg-skip]", ...a);
}

if (!TOKEN) { log("FATAL: TELEGRAM_TOKEN not set"); process.exit(1); }
if (!CHAT_ID) { log("FATAL: no chat id (TG_SKIP_CHAT_ID / TELEGRAM_CHAT_ID)"); process.exit(1); }
if (!OWNER_ID) log("WARN: TG_OWNER_ID not set — approvals are DISABLED until you set it. Post @myid in the group to get your id.");

// ---- Telegram API (built-in https, no deps) -------------------------------
function tg(method, params) {
  return new Promise((resolve, reject) => {
    const body = JSON.stringify(params || {});
    const req = https.request(
      {
        host: "api.telegram.org",
        path: `/bot${TOKEN}/${method}`,
        method: "POST",
        headers: { "Content-Type": "application/json", "Content-Length": Buffer.byteLength(body) },
        timeout: (POLL_TIMEOUT + 15) * 1000,
      },
      (res) => {
        let data = "";
        res.on("data", (c) => (data += c));
        res.on("end", () => {
          try { resolve(JSON.parse(data)); }
          catch (e) { reject(new Error("bad TG json: " + data.slice(0, 200))); }
        });
      }
    );
    req.on("error", reject);
    req.on("timeout", () => req.destroy(new Error("tg timeout")));
    req.write(body);
    req.end();
  });
}

async function sendMsg(text) {
  try {
    await tg("sendMessage", { chat_id: CHAT_ID, text, disable_web_page_preview: true });
  } catch (e) { log("sendMessage failed:", e.message); }
}

// ---- Python skip_cli bridge (single DB owner) -----------------------------
function runSkipCli(verb, args = {}) {
  return new Promise((resolve) => {
    const argv = [SKIP_CLI, verb];
    if (args.names != null) { argv.push("--names", args.names); }
    if (args.by != null) { argv.push("--by", String(args.by)); }
    const p = spawn(PY, argv, { cwd: path.join(REPO_ROOT, "agents", "wa-community") });
    let out = "", err = "";
    p.stdout.setEncoding("utf8");
    p.stderr.setEncoding("utf8");
    p.stdout.on("data", (d) => (out += d));
    p.stderr.on("data", (d) => (err += d));
    p.on("close", (code) => {
      if (code !== 0) { log("skip_cli", verb, "exit", code, err.slice(0, 300)); }
      try { resolve(JSON.parse(out.trim().split("\n").pop())); }
      catch (e) { resolve({ ok: false, error: "cli parse: " + out.slice(0, 200) }); }
    });
    p.on("error", (e) => resolve({ ok: false, error: "spawn: " + e.message }));
  });
}

// ---- command handlers -----------------------------------------------------
async function handleSkipRequest(names, fromName) {
  const res = await runSkipCli("request", { names: names.join(", "), by: fromName });
  if (!res.ok) { await sendMsg("Skip failed: " + (res.error || "unknown")); return; }
  const lines = ["🛑 Skip request — needs owner approval", ""];
  if (res.created.length) {
    res.created.forEach((c, i) => {
      let l = `${i + 1}. ${c.customer_name}` + (c.mobile ? `  (${c.mobile})` : "");
      if (c.other_matches && c.other_matches.length)
        l += `\n   (also matched: ${c.other_matches.join("; ")})`;
      lines.push(l);
    });
    lines.push("");
    lines.push("Owner: reply  \"all approved\"  to skip all,");
    lines.push("or  \"skip approved <name>\"  /  \"don't skip <name>\"  for specific ones.");
  } else {
    lines.push("No matching PENDING customer found.");
  }
  if (res.not_found && res.not_found.length)
    lines.push("\nNot found (not pending / unknown name): " + res.not_found.join(", "));
  await sendMsg(lines.join("\n"));
}

async function handleDecision(names, approved) {
  const verb = approved ? "approve" : "reject";
  const res = await runSkipCli(verb, { names: names.length ? names.join(", ") : "all" });
  if (!res.ok) { await sendMsg("Decision failed: " + (res.error || "unknown")); return; }
  if (!res.decided.length) { await sendMsg("No awaiting skip requests matched that."); return; }
  const names2 = res.decided.map((d) => d.customer_name).join(", ");
  if (approved) await sendMsg(`✅ Skipped (won't be added/invited again): ${names2}\nRemaining awaiting approval: ${res.remaining}`);
  else await sendMsg(`↩️ Kept in the loop (not skipped): ${names2}\nRemaining awaiting approval: ${res.remaining}`);
}

async function handleList() {
  const res = await runSkipCli("list");
  if (!res.ok) { await sendMsg("List failed: " + (res.error || "unknown")); return; }
  const lines = ["📋 Skip status", ""];
  lines.push(`Awaiting approval (${res.awaiting.length}):`);
  res.awaiting.forEach((r) => lines.push(`• ${r.customer_name}`));
  lines.push("");
  lines.push(`Already skipped (${res.skipped.length}):`);
  res.skipped.forEach((r) => lines.push(`• ${r.customer_name}`));
  await sendMsg(lines.join("\n"));
}

async function handleUnskip(names) {
  const res = await runSkipCli("unskip", { names: names.join(", ") });
  if (!res.ok) { await sendMsg("Unskip failed: " + (res.error || "unknown")); return; }
  if (!res.unskipped.length) { await sendMsg("No skipped customer matched that name."); return; }
  await sendMsg(`↩️ Back in the loop: ${res.unskipped.join(", ")}`);
}

// ---- message router -------------------------------------------------------
function parseAfter(text, marker) {
  const i = text.toLowerCase().indexOf(marker);
  return i < 0 ? "" : text.slice(i + marker.length).trim();
}
function splitNames(s) {
  return s.replace(/\n/g, ",").split(",").map((x) => x.trim()).filter(Boolean);
}

async function handleMessage(msg) {
  const text = (msg.text || "").trim();
  if (!text) return;
  const low = text.toLowerCase();
  const fromId = String(msg.from?.id || "");
  const fromName = msg.from?.first_name || msg.from?.username || fromId;
  const isOwner = OWNER_ID && fromId === OWNER_ID;

  // @myid — anyone, so the owner can discover their id to configure TG_OWNER_ID
  if (low === "@myid" || low === "/myid") {
    await sendMsg(`Your Telegram id: ${fromId}\n(name: ${fromName})`);
    return;
  }

  // @skip <names> — anyone may REQUEST
  if (low.startsWith("@skip-list") || low === "@skiplist") { await handleList(); return; }
  if (low.startsWith("@skip ") || low === "@skip") {
    const names = splitNames(parseAfter(text, "@skip"));
    if (!names.length) { await sendMsg("Usage: @skip <customer name>, <another name>"); return; }
    await handleSkipRequest(names, fromName);
    return;
  }

  // Owner-only decisions
  const ownerDecision =
    low.startsWith("all approved") || low.startsWith("skip approved") ||
    low.startsWith("approve") || low.startsWith("don't skip") ||
    low.startsWith("dont skip") || low.startsWith("do not skip") ||
    low.startsWith("reject") || low.startsWith("@unskip");

  if (ownerDecision) {
    if (!isOwner) {
      await sendMsg(`Only the owner can approve/reject skips. (your id ${fromId} is not the owner)`);
      return;
    }
    if (low.startsWith("@unskip")) { await handleUnskip(splitNames(parseAfter(text, "@unskip"))); return; }
    if (low.startsWith("all approved")) { await handleDecision([], true); return; }
    if (low.startsWith("skip approved")) { await handleDecision(splitNames(parseAfter(text, "skip approved")), true); return; }
    if (low.startsWith("approve")) { await handleDecision(splitNames(parseAfter(text, "approve")), true); return; }
    if (low.startsWith("don't skip")) { await handleDecision(splitNames(parseAfter(text, "don't skip")), false); return; }
    if (low.startsWith("dont skip")) { await handleDecision(splitNames(parseAfter(text, "dont skip")), false); return; }
    if (low.startsWith("do not skip")) { await handleDecision(splitNames(parseAfter(text, "do not skip")), false); return; }
    if (low.startsWith("reject")) { await handleDecision(splitNames(parseAfter(text, "reject")), false); return; }
  }
}

// ---- long-poll loop -------------------------------------------------------
let offset = 0;
async function poll() {
  try {
    const res = await tg("getUpdates", { offset, timeout: POLL_TIMEOUT, allowed_updates: ["message"] });
    if (res && res.ok && Array.isArray(res.result)) {
      for (const u of res.result) {
        offset = u.update_id + 1;
        const msg = u.message;
        if (!msg) continue;
        // only react to messages in OUR configured chat
        if (String(msg.chat?.id) !== String(CHAT_ID)) continue;
        try { await handleMessage(msg); }
        catch (e) { log("handleMessage error:", e.message); }
      }
    } else if (res && !res.ok) {
      log("getUpdates not ok:", JSON.stringify(res).slice(0, 200));
      await new Promise((r) => setTimeout(r, 5000)); // back off on 409/etc
    }
  } catch (e) {
    log("poll error:", e.message);
    await new Promise((r) => setTimeout(r, 5000));
  }
  setImmediate(poll);
}

log(`starting. chat=${CHAT_ID} owner=${OWNER_ID || "(unset)"} python=${PY}`);
log("listening for @skip / approvals ...");
poll();
