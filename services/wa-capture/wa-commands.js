/**
 * wa-commands.js â€” execute Community add/send commands on the LIVE Baileys socket.
 *
 * The wa-community Python agent appends JSON command lines to COMMANDS_FILE; this
 * drainer (running INSIDE the existing wa-capture process, sharing its one socket
 * and auth session) executes each new command and appends a result line to
 * RESULTS_FILE. Running inside wa-capture is deliberate: a SECOND WhatsApp client
 * on the same session corrupts it.
 *
 * Command: {"id","op":"add","number":"9198...","group_jid":"...@g.us"}
 *          {"id","op":"send","number":"9198...","text":"..."}
 *          {"id","op":"send-group","group_jid":"...@g.us","text":"..."}
 * Result : {"id","ok":bool,"op","detail","code"?}
 *
 * A per-run day cap + inter-send gap are enforced here (the last-resort choke
 * point) so no bug can flood WhatsApp and risk a ban â€” independent of the agent.
 *
 * Env:
 *   WA_COMMUNITY_DIR     agent dir (default ../../agents/wa-community relative to this file)
 *   WA_CMD_FILE          override commands file path
 *   WA_RESULT_FILE       override results file path
 *   WA_SEND_GAP_MS       gap between actions (default 8000)
 *   WA_MAX_SENDS_PER_DAY hard daily cap (default 400)
 */
import fs from 'fs';
import path from 'path';
import { fileURLToPath } from 'url';
import { extraOps } from './wa-extra-ops.js';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const AGENT_DIR = process.env.WA_COMMUNITY_DIR
  || path.resolve(__dirname, '..', '..', 'agents', 'wa-community');
const CMD_FILE = process.env.WA_CMD_FILE || path.join(AGENT_DIR, 'data', 'wa_commands.jsonl');
const RESULT_FILE = process.env.WA_RESULT_FILE || path.join(AGENT_DIR, 'data', 'wa_results.jsonl');
const SENT_MARKER = path.join(AGENT_DIR, 'data', 'wa_commands.cursor');
const DAYCAP_FILE = path.join(AGENT_DIR, 'data', 'wa_daycap.json');
const SEND_GAP_MS = parseInt(process.env.WA_SEND_GAP_MS || '8000', 10);
// Group sends (shop-demand burst) use a short gap; adds/DM sends keep SEND_GAP_MS.
// Random gap per group send (uniform between MIN and MAX) so the timing has no fixed rhythm.
const GROUP_GAP_MIN_MS = parseInt(process.env.WA_GROUP_GAP_MIN_MS || '5000', 10);
const GROUP_GAP_MAX_MS = parseInt(process.env.WA_GROUP_GAP_MAX_MS || '8000', 10);
const groupGap = () => GROUP_GAP_MIN_MS + Math.floor(Math.random() * (GROUP_GAP_MAX_MS - GROUP_GAP_MIN_MS + 1));
const DRAIN_TICK_MS = parseInt(process.env.WA_DRAIN_TICK_MS || '1000', 10);
const MAX_PER_DAY = parseInt(process.env.WA_MAX_SENDS_PER_DAY || '400', 10);
// 'add' (group member add) is the SINGLE most ban-prone WhatsApp operation â€” a
// burst of adds is what provoked the 401 logout. Throttle it far harder than a
// normal message: a long inter-add gap and a small daily add cap. Plain sends
// (shop-demand list, bank-receipts replies) keep the fast 8s gap / 400 cap.
const ADD_GAP_MS = parseInt(process.env.WA_ADD_GAP_MS || '90000', 10);   // 90s between adds
const MAX_ADDS_PER_DAY = parseInt(process.env.WA_MAX_ADDS_PER_DAY || '15', 10);
// 'add' is DISABLED by default. A single privacy-blocked add (status 401/403) is
// what kicks the WHOLE shared session (401 loggedOut) â€” which then wipes auth and
// forces a fresh QR. That one operation is the entire cause of the "re-scan every
// time" pain. So an 'add' command is NOT executed unless the operator explicitly
// opts in with WA_ADD_ENABLED=1. When disabled, the add is acknowledged with a
// clear result and the cursor advances (so it never fires on connect and never
// logs the session out). Member-adds are done via an invite-LINK message instead.
const ADD_ENABLED = process.env.WA_ADD_ENABLED === '1';

const log = (...a) => console.log(new Date().toISOString(), '[wa-commands]', ...a);

function readCursor() {
  try { return parseInt(fs.readFileSync(SENT_MARKER, 'utf8').trim(), 10) || 0; }
  catch { return 0; }
}
function writeCursor(n) { try { fs.writeFileSync(SENT_MARKER, String(n)); } catch {} }

function dayKey() { return new Date().toISOString().slice(0, 10); }
function readDayCap() {
  try {
    const o = JSON.parse(fs.readFileSync(DAYCAP_FILE, 'utf8'));
    if (o.day === dayKey()) return { adds: 0, ...o };
  } catch {}
  return { day: dayKey(), count: 0, adds: 0 };
}
function bumpDayCap(cap, isAdd) {
  cap.count += 1;
  if (isAdd) cap.adds = (cap.adds || 0) + 1;
  try { fs.writeFileSync(DAYCAP_FILE, JSON.stringify(cap)); } catch {}
}

function appendResult(obj) {
  try {
    fs.mkdirSync(path.dirname(RESULT_FILE), { recursive: true });
    fs.appendFileSync(RESULT_FILE, JSON.stringify(obj) + '\n');
  } catch (e) { log('result write failed:', e.message); }
}

function jidForNumber(num) {
  const digits = String(num).replace(/\D/g, '');
  return `${digits}@s.whatsapp.net`;
}

/**
 * READ-ONLY diagnostic: this group's members in Communities arrive as @lid
 * (hidden ids), not phone JIDs, so phone-number matching finds 0. Before
 * committing to a resolve strategy, dump what this Baileys build actually
 * exposes so we pick the RIGHT mechanism (no guessing):
 *   - whether a participant object carries a phone (jid/phoneNumber field)
 *   - whether sock.signalRepository.lidMapping + getLIDForPN exist, and
 *   - for a sample customer number, what phone->LID resolves to (if anything).
 * Sends nothing. Takes an optional `number` to probe phone->LID resolution.
 */
async function doLidProbe(sock, groupJid, number) {
  const out = { op: 'lid-probe', group_jid: groupJid };
  try {
    // 1. raw shape of the first few participants (keys + a sample)
    const md = await withTimeout(sock.groupMetadata(groupJid), 20000, `groupMetadata ${groupJid}`);
    const parts = md.participants || [];
    out.participant_total = parts.length;
    out.sample_participants = parts.slice(0, 3).map((p) => ({ keys: Object.keys(p), value: p }));
    out.linked_parent = md.linkedParent || null;

    // 2. what LID-mapping API does this build expose?
    const sr = sock.signalRepository || null;
    out.has_signalRepository = !!sr;
    const lm = sr && sr.lidMapping ? sr.lidMapping : null;
    out.has_lidMapping = !!lm;
    if (lm) out.lidMapping_methods = Object.getOwnPropertyNames(Object.getPrototypeOf(lm) || {})
      .concat(Object.keys(lm));

    // 3. for a sample number, try phone -> LID resolution each known way
    if (number) {
      const pn = jidForNumber(number);
      out.probe_number = pn;
      if (lm && typeof lm.getLIDForPN === 'function') {
        try { out.getLIDForPN = await lm.getLIDForPN(pn); }
        catch (e) { out.getLIDForPN_err = e.message; }
      }
      if (typeof sock.getLIDForPN === 'function') {
        try { out.sock_getLIDForPN = await sock.getLIDForPN(pn); }
        catch (e) { out.sock_getLIDForPN_err = e.message; }
      }
      // is the resolved LID (if any) actually in this group's roster?
      const lidVal = (out.getLIDForPN || out.sock_getLIDForPN || '').toString();
      if (lidVal) {
        const bareLid = lidVal.split('@')[0].split(':')[0];
        out.resolved_lid_in_roster =
          parts.some((p) => (p.id || '').split('@')[0].split(':')[0] === bareLid);
      }
    }
    return { ok: true, detail: `${parts.length} participants`, ...out };
  } catch (e) {
    return { ok: false, detail: e.message, ...out };
  }
}

/**
 * Query ONE group's live metadata (more authoritative than the bulk list for
 * Community announce groups) and report whether THIS account is an admin, plus
 * the parent Community's admin list. Used to verify auto-add will work.
 */
async function doCheckAdmin(sock, groupJid) {
  // The bot is addressed by TWO identities: its phone JID and its LID (hidden id
  // used in Communities). Match on both â€” Community admins appear as @lid.
  const uid = (sock.user && sock.user.id) ? sock.user.id : '';
  const ulid = (sock.user && sock.user.lid) ? sock.user.lid : '';
  const mePhone = uid.split(':')[0].split('@')[0];
  const meLid = ulid.split(':')[0].split('@')[0];
  const isMe = (pid) => {
    const bare = (pid || '').split('@')[0].split(':')[0];
    return (mePhone && bare === mePhone) || (meLid && bare === meLid);
  };
  const out = { group_jid: groupJid };
  try {
    const md = await withTimeout(sock.groupMetadata(groupJid), 20000, `groupMetadata ${groupJid}`);
    const parts = md.participants || [];
    const meP = parts.find((p) => isMe(p.id));
    out.subject = md.subject;
    out.your_role = meP ? (meP.admin || 'member') : 'not a participant';
    out.size = parts.length;
    out.linked_parent = md.linkedParent || null;
    out.admins = parts.filter((p) => p.admin).map((p) => ({ id: p.id, admin: p.admin }));
    // also check the PARENT community group (adding members is a community-admin right)
    if (md.linkedParent) {
      try {
        const pmd = await withTimeout(sock.groupMetadata(md.linkedParent), 20000, `groupMetadata parent ${md.linkedParent}`);
        const pMe = (pmd.participants || []).find((p) => isMe(p.id));
        out.parent_subject = pmd.subject;
        out.parent_your_role = pMe ? (pMe.admin || 'member') : 'not a participant';
      } catch (e) { out.parent_error = e.message; }
    }
    out.me_phone = mePhone;
    out.me_lid = meLid || '(none exposed)';
    return { ok: true, op: 'check-admin', detail: `role=${out.your_role}`, ...out };
  } catch (e) {
    return { ok: false, op: 'check-admin', detail: e.message, ...out };
  }
}

/**
 * Read a group's LIVE participant list and return every member's phone number
 * (bare digits, no @-suffix). For a Community ANNOUNCE group the real roster
 * lives on the PARENT community, so we union this group's participants with the
 * linked parent's. This is a READ-ONLY metadata fetch â€” it sends nothing, so it
 * can never trip WhatsApp's anti-abuse (unlike 'add'). The wa-community agent
 * calls this before every follow-up to detect members who joined via the invite
 * link, so it can stop reminders immediately.
 *
 * Participants are addressed by phone JID (â€¦@s.whatsapp.net) OR, in Communities,
 * by a hidden LID (â€¦@lid). A LID is NOT a phone number and cannot be matched to
 * a customer's number, so we expose BOTH lists: `numbers` (matchable phone
 * digits) and `lids` (hidden ids we could not resolve to a phone). The agent
 * matches customers against `numbers`.
 */
async function doGroupMembers(sock, groupJid) {
  if (!groupJid || !/@g\.us$/.test(String(groupJid))) {
    return { ok: false, op: 'group-members', detail: `invalid group_jid: ${groupJid}` };
  }
  const numbers = new Set();
  const lids = new Set();
  // In a Community the participant's `id` is the hidden @lid, but the real phone
  // number is carried alongside in `p.jid` (â€¦@s.whatsapp.net). Earlier we only
  // read `id`, so every member looked like an unmatchable LID. Prefer `jid`
  // (and `phoneNumber`, used by some Baileys builds); fall back to `id` only
  // when it is itself a phone JID. A member with no phone JID anywhere is
  // recorded as an (unmatchable) LID so the caller still sees the true count.
  const collect = (participants) => {
    for (const p of participants || []) {
      const phoneSrc = [p.jid, p.phoneNumber, p.id]
        .find((v) => v && !String(v).endsWith('@lid'));
      if (phoneSrc) {
        const digits = String(phoneSrc).split('@')[0].split(':')[0].replace(/\D/g, '');
        if (digits) { numbers.add(digits); continue; }
      }
      const lidSrc = p.lid || p.id || '';
      const bareLid = String(lidSrc).split('@')[0].split(':')[0];
      if (bareLid) lids.add(bareLid);
    }
  };
  try {
    const md = await withTimeout(sock.groupMetadata(groupJid), 20000, `groupMetadata ${groupJid}`);
    collect(md.participants);
    const parentJid = md.linkedParent || null;
    if (parentJid) {
      try {
        const pmd = await withTimeout(sock.groupMetadata(parentJid), 20000, `groupMetadata parent ${parentJid}`);
        collect(pmd.participants);
      } catch (e) { /* parent read best-effort; this group's roster still returned */ }
    }
    return {
      ok: true, op: 'group-members',
      group_jid: groupJid, parent_jid: parentJid,
      count: numbers.size, lid_count: lids.size,
      numbers: Array.from(numbers), lids: Array.from(lids),
      detail: `${numbers.size} phone members (+${lids.size} lid-only)`,
    };
  } catch (e) {
    return { ok: false, op: 'group-members', detail: e.message };
  }
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// Race a promise against a hard timeout so a hung WhatsApp call (e.g. an add
// that WhatsApp never answers for a particular number) can never block the
// drainer indefinitely â€” it rejects with a TIMEOUT marker instead.
export function withTimeout(promise, ms, label) {
  let t;
  const timeout = new Promise((_, reject) => {
    t = setTimeout(() => reject(new Error(`TIMEOUT after ${ms}ms: ${label}`)), ms);
  });
  return Promise.race([promise, timeout]).finally(() => clearTimeout(t));
}

/**
 * Try to add a number to the Community group. WhatsApp returns a per-participant
 * status: 200 = added; 403/408 = privacy/invite-only (not added, invite needed);
 * 409 = already a participant. We treat 200 and 409 as "in the Community".
 */
async function doAdd(sock, number, groupJid) {
  const jid = jidForNumber(number);
  // NOTE: do NOT gate on onWhatsApp() â€” it returns exists:false for valid numbers
  // on this session, which falsely blocked real adds. Attempt the add and trust
  // WhatsApp's actual per-participant status code, which is authoritative.
  let resp;
  try {
    resp = await withTimeout(
      sock.groupParticipantsUpdate(groupJid, [jid], 'add'),
      30000, `add ${number}`);
  } catch (e) {
    return { ok: false, op: 'add', code: 0, detail: `add error: ${e.message}` };
  }
  const entry = Array.isArray(resp) ? resp[0] : null;
  const code = entry ? parseInt(entry.status, 10) : 0;
  // 200 = added; 409 = already in; both mean "in the community"
  if (code === 200 || code === 409) return { ok: true, op: 'add', code, detail: 'in community' };
  // 401/403 = privacy blocks silent add (invite needed); 408 = invite sent;
  // 404 = not on WhatsApp; others => fall back to invite link.
  const map = { 401: 'privacy: invite needed', 403: 'privacy: invite needed',
    408: 'invite sent, awaiting accept', 404: 'not a WhatsApp user' };
  return { ok: false, op: 'add', code, detail: map[code] || `add refused (status ${code})` };
}

/**
 * Dump every group this account participates in, with JID, subject, your admin
 * status, and Community linkage. Used to discover the add_group_jid. Writes the
 * table to RESULT_FILE (as one result line) AND to the service log.
 */
async function doListGroups(sock) {
  const groups = await withTimeout(sock.groupFetchAllParticipating(), 25000, 'groupFetchAllParticipating');
  const me = (sock.user && sock.user.id ? sock.user.id : '').split(':')[0].split('@')[0];
  const rows = Object.values(groups).map((g) => {
    const participants = g.participants || [];
    const meP = participants.find((p) => (p.id || '').split('@')[0].split(':')[0] === me);
    const admin = meP ? (meP.admin || 'member') : 'unknown';
    return {
      jid: g.id,
      subject: g.subject,
      your_role: admin,              // 'superadmin' | 'admin' | 'member' | 'unknown'
      size: participants.length,
      is_community_announce: !!g.isCommunityAnnounce,
      linked_parent: g.linkedParent || null,   // present on sub-groups of a Community
    };
  });
  rows.sort((a, b) => (a.subject || '').localeCompare(b.subject || ''));
  log('GROUPS (' + rows.length + '):');
  for (const r of rows) {
    log(`  ${r.your_role.padEnd(10)} ${String(r.size).padStart(4)}  ${r.jid}  ${r.subject}` +
        (r.is_community_announce ? '  [community-announce]' : '') +
        (r.linked_parent ? `  [in community ${r.linked_parent}]` : ''));
  }
  return { ok: true, op: 'list', detail: `${rows.length} groups`, groups: rows };
}

async function doSend(sock, number, text) {
  const jid = jidForNumber(number);
  // No onWhatsApp() gate â€” unreliable on this session (false negatives). Send and
  // trust the result; a genuinely invalid number throws and is reported below.
  try {
    await withTimeout(sock.sendMessage(jid, { text }), 30000, `send ${number}`);
    return { ok: true, op: 'send', detail: 'sent' };
  } catch (e) {
    return { ok: false, op: 'send', code: 0, detail: `send error: ${e.message}` };
  }
}

/**
 * Send a text message to a GROUP by its JID (â€¦@g.us). Used by the shop-demand
 * agent to post the daily SHOP DEMAND list to its dedicated group. The group_jid
 * is passed straight to sendMessage (NOT converted via jidForNumber), so this
 * works for any group the account is a member of.
 */
async function doSendGroup(sock, groupJid, text) {
  if (!groupJid || !/@g\.us$/.test(String(groupJid))) {
    return { ok: false, op: 'send-group', code: 0, detail: `invalid group_jid: ${groupJid}` };
  }
  try {
    await withTimeout(sock.sendMessage(groupJid, { text }), 30000, `send-group ${groupJid}`);
    return { ok: true, op: 'send-group', detail: 'sent' };
  } catch (e) {
    return { ok: false, op: 'send-group', code: 0, detail: `send-group error: ${e.message}` };
  }
}

/**
 * Attach the drainer. Call once from wa-capture's start() after the socket opens.
 * Polls the command file every 5s and processes new lines sequentially (so the
 * inter-send gap and day cap actually throttle outbound traffic).
 */
export function attachCommandDrainer(getSock, getReady) {
  let busy = false;
  let busySince = 0;
  // The inter-send/add GAP is NO LONGER enforced with `await sleep()` INSIDE the
  // busy section. That was the bug: with ADD_GAP_MS=90s a pass that did 2+ adds
  // stayed "busy" for 180s+, which is longer than the 120s watchdog â€” so the
  // watchdog force-cleared `busy` MID-pass (while it was legitimately sleeping),
  // the next tick started an OVERLAPPING pass, and the same add fired twice. That
  // duplicate-add storm is what WhatsApp 401-logged-out the shared session.
  // Fix: the gap is now enforced by a persistent `nextSendAllowedAt` timestamp
  // that survives across ticks. A pass holds `busy` only for the actual network
  // calls (each already withTimeout-bounded), never for the 90s gap â€” so a pass
  // can never run long enough to trip the watchdog, and passes never overlap.
  let nextSendAllowedAt = 0;
  const BUSY_MAX_MS = 180000;  // watchdog last-resort ONLY. With the gap no longer
                               // slept inside `busy` and at most one send/add per
                               // pass, a legit pass holds busy for mere network
                               // time (each call withTimeout-bounded <=30s), well
                               // under this. It now only ever fires on a true wedge.
  const MAX_PER_PASS = 1;      // process at most ONE throttled send/add per pass,
                               // then release busy and continue next tick. Combined
                               // with nextSendAllowedAt this guarantees passes stay
                               // short and never overlap (no duplicate adds, ever).
  fs.mkdirSync(path.dirname(CMD_FILE), { recursive: true });
  if (!fs.existsSync(CMD_FILE)) fs.writeFileSync(CMD_FILE, '');
  log('command drainer attached. cmd:', CMD_FILE);

  setInterval(async () => {
    if (busy) {
      // Watchdog: if a prior pass has been "busy" far longer than any wrapped
      // call could legitimately take, assume it is wedged and force it clear so
      // the drainer can never freeze permanently on one pathological command.
      if (busySince && (Date.now() - busySince) > BUSY_MAX_MS) {
        log('drain watchdog: busy stuck >', BUSY_MAX_MS, 'ms â€” force clearing');
        busy = false;
      } else {
        return;
      }
    }
    const sock = getSock();
    if (!sock) return;
    // Wait until the connection has fully settled before executing commands.
    // We do NOT advance the cursor here â€” the command stays queued and is picked
    // up on the next tick once ready, so nothing is silently lost.
    if (getReady && !getReady()) return;
    busy = true;
    busySince = Date.now();
    let processedThisPass = 0;
    try {
      const lines = fs.readFileSync(CMD_FILE, 'utf8').split('\n').filter((l) => l.trim());
      let cursor = readCursor();
      // Guard: if the command file was truncated/rewritten (fewer lines than the
      // stored cursor), the cursor is stale and points PAST the end â€” the loop
      // `for (i=cursor; i<lines.length)` would then never run and EVERY new
      // command is silently skipped (no result ever written, Python times out).
      // Clamp it back to the current length so fresh commands are processed.
      if (cursor > lines.length) {
        log('cursor', cursor, '> lines', lines.length, 'â€” file shrank; clamping cursor to', lines.length);
        cursor = lines.length;
        writeCursor(cursor);
      }
      for (let i = cursor; i < lines.length; i++) {
        // Per-pass batch cap: process at most MAX_PER_PASS commands, then release
        // `busy` and continue on the next tick. This GUARANTEES a single pass can
        // never run long enough to trip the 90s watchdog â€” which was force-clearing
        // `busy` mid-pass and letting the next tick start an OVERLAPPING pass that
        // re-processed the same commands (the duplicate add/send storm that got the
        // number rate-limited and logged out). Short passes => no overlap, ever.
        if (processedThisPass >= MAX_PER_PASS) break;

        let cmd;
        try { cmd = JSON.parse(lines[i]); } catch { writeCursor(i + 1); continue; }

        const cap = readDayCap();
        const isAdd = cmd.op === 'add';
        // 'group-members' / 'list' / 'check-admin' are READ-ONLY metadata reads:
        // they send nothing, so they are exempt from the day cap, the inter-send
        // gap and the add gate below. Only outbound ops (add/send/send-group)
        // count as a "send".
        const isSend = cmd.op === 'add' || cmd.op === 'send' || cmd.op === 'send-group' || Boolean(extraOps[cmd.op]);
        // SAFETY GATE: 'add' is disabled unless WA_ADD_ENABLED=1. A privacy-blocked
        // add is the one operation that 401-logs-out the whole shared session and
        // forces a re-scan. When disabled, acknowledge it and advance the cursor so
        // it is NEVER executed against the socket (no logout, no QR loop).
        if (isAdd && !ADD_ENABLED) {
          appendResult({ id: cmd.id, ok: false, op: 'add', code: 0,
            detail: 'add disabled (set WA_ADD_ENABLED=1 to allow) â€” skipped to protect shared session' });
          writeCursor(i + 1);
          continue;
        }
        if (isSend && cap.count >= MAX_PER_DAY) {
          appendResult({ id: cmd.id, ok: false, op: cmd.op, code: 429,
            detail: `daily send cap ${MAX_PER_DAY} reached` });
          writeCursor(i + 1);
          continue;
        }
        // Separate, much smaller cap for the ban-prone 'add' operation.
        if (isAdd && (cap.adds || 0) >= MAX_ADDS_PER_DAY) {
          appendResult({ id: cmd.id, ok: false, op: cmd.op, code: 429,
            detail: `daily ADD cap ${MAX_ADDS_PER_DAY} reached â€” try again tomorrow` });
          writeCursor(i + 1);
          continue;
        }

        // INTER-SEND GAP GATE (replaces the old `await sleep()` that used to run
        // INSIDE this pass while holding `busy`). For a real send/add, if we are
        // still inside the cooldown window from the previous one, do NOT sleep
        // here â€” just BREAK the pass. The command stays queued (cursor unchanged)
        // and a later tick picks it up once the window has passed. This keeps the
        // pass short (busy released immediately) so the watchdog never misfires
        // and passes never overlap.
        if (isSend && Date.now() < nextSendAllowedAt) break;

        let result;
        try {
          if (cmd.op === 'add') result = await doAdd(sock, cmd.number, cmd.group_jid);
          else if (cmd.op === 'send') result = await doSend(sock, cmd.number, cmd.text);
          else if (cmd.op === 'send-group') result = await doSendGroup(sock, cmd.group_jid, cmd.text);
          else if (cmd.op === 'list') result = await doListGroups(sock);
          else if (cmd.op === 'group-members') result = await doGroupMembers(sock, cmd.group_jid);
          else if (cmd.op === 'lid-probe') result = await doLidProbe(sock, cmd.group_jid, cmd.number);
          else if (cmd.op === 'check-admin') result = await doCheckAdmin(sock, cmd.group_jid);
          else if (extraOps[cmd.op]) result = await extraOps[cmd.op](sock, cmd);
          else result = { ok: false, op: cmd.op, detail: 'unknown op' };
        } catch (e) {
          result = { ok: false, op: cmd.op, detail: e.message };
        }
        result.id = cmd.id;
        appendResult(result);
        if (isSend) { bumpDayCap(cap, isAdd); processedThisPass++; }
        log(cmd.op, cmd.number || '', '->', result.ok ? 'OK' : `FAIL(${result.detail})`);
        writeCursor(i + 1);

        // WhatsApp is rate-limiting or the socket dropped: STOP this pass right
        // now. Hammering through the rest of the queue is exactly what escalates
        // a soft rate-limit into a hard 401 logout / ban. The unprocessed
        // commands stay queued (cursor points at the next one) and resume on a
        // later tick, after the inter-send gap has let the limit cool off.
        const d = (result.detail || '').toLowerCase();
        if (!result.ok && (d.includes('rate-overlimit') || d.includes('rate') ||
                           d.includes('connection closed') || d.includes('connection-closed'))) {
          log('rate-limit / socket drop detected â€” pausing drain pass, will resume next tick');
          break;
        }

        // Throttle only real sends. An 'add' waits far longer than a plain send,
        // since a rapid run of adds is what WhatsApp treats as abuse. We do NOT
        // sleep here (that used to hold `busy` and trip the watchdog). Instead we
        // record WHEN the next send/add is allowed; the gate at the top of the
        // loop body breaks the pass until that time, enforcing the gap across
        // ticks without ever holding `busy` for the duration.
        if (isAdd) nextSendAllowedAt = Date.now() + ADD_GAP_MS;
        else if (cmd.op === 'send-group') nextSendAllowedAt = Date.now() + groupGap();
        else if (isSend) nextSendAllowedAt = Date.now() + SEND_GAP_MS;
      }
    } catch (e) {
      log('drain error:', e.message);
    } finally {
      busy = false;
      busySince = 0;
    }
  }, DRAIN_TICK_MS);
}
