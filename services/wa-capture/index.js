/**
 * wa-capture ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÂ¢Ã¢â€šÂ¬Ã‚Â Baileys WhatsApp capture for the BANK RECEIPTS group.
 *
 * WHY BAILEYS: it speaks the WhatsApp multi-device protocol over a WebSocket ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÂ¢Ã¢â€šÂ¬Ã‚Â NO
 * headless browser. ~80 MB vs Chrome's ~500 MB. This is what makes live capture
 * viable on a memory-shared box (and it never "cold-starts" a browser).
 *
 * WHAT IT DOES:
 *  - Persists auth in ./auth (one QR login, then reconnects forever).
 *  - Watches ONLY the BANK RECEIPTS group.
 *  - Saves each new image + caption into the bank-receipts agent inbox, appends a
 *    WhatsApp-export-format line to _live_chat.txt, then (debounced) triggers the
 *    Python pipeline via run.py.
 *  - Never sends anything. Reconnects on disconnect. Logs to stdout (NSSM captures).
 *
 * Env: WA_GROUP_NAME (default "BANK RECEIPTS"), AGENT_DIR (bank-receipts path),
 *      PYTHON (python exe), PIPELINE_DEBOUNCE_MS (default 30000).
 */
import { makeWASocket, useMultiFileAuthState, DisconnectReason, downloadMediaMessage }
  from '@whiskeysockets/baileys';
import qrcode from 'qrcode-terminal';
import QRCode from 'qrcode';
import pino from 'pino';
import fs from 'fs';
import path from 'path';
import { fileURLToPath } from 'url';
import { execFile } from 'child_process';
import { attachCommandDrainer, withTimeout } from './wa-commands.js';
import * as wd from './wa-watchdog.js';
import * as wdbg from './wa-debug.js';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(__dirname, '..', '..');                 // platform root
const GROUP_NAME = process.env.WA_GROUP_NAME || 'BANK RECEIPTS';
const AGENT_DIR = process.env.AGENT_DIR || path.join(ROOT, 'agents', 'bank-receipts');
// Prefer the platform venv's interpreter (guarantees certifi + correct deps).
// On Windows: .venv\Scripts\python.exe; POSIX: .venv/bin/python3; else PATH python.
const _venvWin = path.join(ROOT, '.venv', 'Scripts', 'python.exe');
const _venvPosix = path.join(ROOT, '.venv', 'bin', 'python3');
const PYTHON = process.env.PYTHON
  || (fs.existsSync(_venvWin) ? _venvWin
      : fs.existsSync(_venvPosix) ? _venvPosix
      : (process.platform === 'win32' ? 'python' : 'python3'));
const DEBOUNCE = parseInt(process.env.PIPELINE_DEBOUNCE_MS || '30000', 10);
const AUTH_DIR = path.join(__dirname, 'auth');
const INBOX = path.join(AGENT_DIR, 'data', 'images');
const LIVE_CHAT = path.join(AGENT_DIR, 'data', '_live_chat.txt');
const OUTBOX = path.join(AGENT_DIR, 'data', 'outbox.jsonl');
const OUTBOX_SENT = path.join(AGENT_DIR, 'data', 'outbox.sent.jsonl');

fs.mkdirSync(INBOX, { recursive: true });
fs.mkdirSync(AUTH_DIR, { recursive: true });

const log = (...a) => console.log(new Date().toISOString(), '[wa-capture]', ...a);

let targetJid = null;
let pipelineTimer = null;

// --- wa-community command drainer: shares THIS socket/session (never a 2nd client).
// currentSock is updated on every (re)connect; the drainer reads it via getSock().
let currentSock = null;
let drainerAttached = false;
// socketReady gates the command drainer: commands are only executed once the
// connection has fully SETTLED (initial group fetch/sync complete). During the
// window right after connection==='open', Baileys is still syncing and a
// groupParticipantsUpdate/sendMessage can hang WITHOUT the per-call timeout
// firing (the sync await stalls the single-threaded event loop). Draining only
// when ready avoids that hang entirely. Exposed to the drainer via getReady().
let socketReady = false;

function schedulePipeline() {
  if (pipelineTimer) clearTimeout(pipelineTimer);
  pipelineTimer = setTimeout(runPipeline, DEBOUNCE);
}

function runPipeline() {
  log('triggering pipeline...');
  execFile(PYTHON, [path.join(AGENT_DIR, 'run.py'), 'pipeline'], { cwd: AGENT_DIR },
    (err, stdout, stderr) => {
      if (err) log('pipeline error:', err.message, (stderr || '').slice(-300));
      else log('pipeline done:', (stdout || '').trim().split('\n').slice(-1)[0]);
    });
}

function appendChat(sender, text) {
  const ts = new Date().toISOString();
  fs.appendFileSync(LIVE_CHAT, `[${ts}] ${sender}: ${text}\n`);
}

// Append an EDIT marker so the pipeline can prefer the corrected caption over the
// original. Format keeps the WhatsApp-export shape so ingest still parses it, and
// the "[EDITED] " prefix lets the parser recognise it as a correction.
function appendEditedChat(sender, newText) {
  const ts = new Date().toISOString();
  fs.appendFileSync(LIVE_CHAT, `[${ts}] ${sender}: [EDITED] ${newText}\n`);
}

// Pull the plain text out of any message shape, INCLUDING an edit. WhatsApp delivers
// an edit as protocolMessage.editedMessage (via messages.upsert) OR as an entry in
// messages.update with an editedMessage payload. Returns null when there is no text.
function extractEditedText(m) {
  if (!m) return null;
  const edited = m.protocolMessage?.editedMessage || m.editedMessage;
  const target = edited || m;
  return target.conversation
    || target.extendedTextMessage?.text
    || target.imageMessage?.caption
    || null;
}

// --- OUTBOX: send messages queued by the Python side (AUTO DONE / ASK_GROUP) ---
let outboxSent = 0;
let outboxTimer = null;
function startOutbox(sock) {
  if (outboxTimer) return;   // one drainer only
  // initialise sent-count from the persisted marker so a restart doesn't resend
  try { outboxSent = parseInt(fs.readFileSync(OUTBOX_SENT, 'utf8').trim(), 10) || 0; } catch { outboxSent = 0; }
  outboxTimer = setInterval(async () => {
    try {
      if (!targetJid || !fs.existsSync(OUTBOX)) return;
      const lines = fs.readFileSync(OUTBOX, 'utf8').split('\n').filter((l) => l.trim());
      for (let i = outboxSent; i < lines.length; i++) {
        let msg;
        try { msg = JSON.parse(lines[i]); } catch { continue; }
        if (msg && msg.text) {
          await sock.sendMessage(targetJid, { text: msg.text });
          log('SENT to group:', msg.text.slice(0, 50).replace(/\n/g, ' '));
        }
        outboxSent = i + 1;
        fs.writeFileSync(OUTBOX_SENT, String(outboxSent));
      }
    } catch (e) { log('outbox send error:', e.message); }
  }, 5000);
}

async function start() {
  const { state, saveCreds } = await useMultiFileAuthState(AUTH_DIR);
  const sock = makeWASocket({
    auth: state,
    logger: pino({ level: 'silent' }),
    printQRInTerminal: false,
    syncFullHistory: false,
    // Linked device must NOT announce presence as if it were a primary phone.
    // With the default (true) Baileys sends an active-presence update on connect;
    // on a frequently-reconnecting linked device WhatsApp treats that as a
    // conflicting active session and kicks it with a 401 loggedOut ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÂ¢Ã¢â€šÂ¬Ã‚Â the exact
    // "add OK -> 28ms later 401" pattern seen in the logs. Stay a silent device.
    markOnlineOnConnect: false,
    // ROOT CAUSE of the 440/401 logout (confirmed by diag_connect.js + Baileys
    // issue #2234): big Community groups deliver encrypted messages this linked
    // device cannot decrypt ("Bad MAC"). On EACH failure Baileys sends a
    // retry-request (sendRetryRequest -> sendPeerDataOperationMessage, an
    // OUTBOUND write). That storm of retries is what WhatsApp kicks the session
    // for (440 connection-replaced / 401). We don't need to read those group
    // messages at all (we only watch BANK RECEIPTS + send adds), so disable the
    // retry entirely: maxMsgRetryCount:0 means a Bad MAC is dropped silently
    // instead of triggering an outbound retry-request.
    maxMsgRetryCount: 5,
    getMessage: async (key) => wdbg.getStored(key),
    retryRequestDelayMs: 2000,
  });

  sock.ev.on('creds.update', saveCreds);

  sock.ev.on('connection.update', async (u) => {
    const { connection, lastDisconnect, qr } = u;
    if (qr) {
      log('Scan this QR in WhatsApp -> Linked Devices:'); wd.qr();
      qrcode.generate(qr, { small: true });
      // Also emit the raw QR string + write it to a file, so a clean scannable
      // PNG can be generated when the terminal mangles the ASCII blocks.
      log('QR: ' + qr);
      try { fs.writeFileSync('C:/agents/wa-qr.txt', qr); } catch (e) {}
      // Write a clean, high-contrast PNG of the LATEST QR, overwriting on every
      // refresh. WhatsApp rotates the QR about every 20s and the OLD one dies the
      // instant a new one is emitted ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÂ¢Ã¢â€šÂ¬Ã‚Â scanning a stale terminal frame is the
      // "Couldn't link / try again" cause. Opening this PNG (it auto-updates) and
      // scanning it guarantees you always hit the current QR. Larger margin +
      // size so a phone camera locks on fast.
      QRCode.toFile('C:/agents/wa-qr.png', qr, { margin: 2, width: 512,
        errorCorrectionLevel: 'M' })
        .then(() => log('QR PNG updated: C:/agents/wa-qr.png (open it; it refreshes automatically)'))
        .catch((e) => log('QR PNG write failed:', e.message));
    }
    if (connection === 'open') {
      log('connected. resolving group', JSON.stringify(GROUP_NAME)); wd.open();
      currentSock = sock; wdbg.attach(sock);
      socketReady = false;   // not ready until the initial group fetch below finishes
      if (!drainerAttached) {
        attachCommandDrainer(() => currentSock, () => socketReady);   // wa-community add/send
        drainerAttached = true;
      }
      try {
        const groups = await withTimeout(sock.groupFetchAllParticipating(), 25000, 'post-connect groupFetchAllParticipating');
        const match = Object.values(groups).find((g) => g.subject === GROUP_NAME);
        if (match) { targetJid = match.id; log('watching group jid', targetJid); startOutbox(sock); }
        else log('GROUP NOT FOUND ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÂ¢Ã¢â€šÂ¬Ã‚Â check WA_GROUP_NAME. Watching none.');
      } catch (e) { log('group resolve failed:', e.message); }
      // Settle window: give Baileys a few seconds after the group fetch to finish
      // its post-connect app-state sync before we let outbound add/send run. This
      // is the window where sends otherwise hang. Only now mark the socket ready.
      setTimeout(() => { if (currentSock === sock) { socketReady = true; log('socket ready for commands'); } }, 5000);
    }
    if (connection === 'close') {
      const code = lastDisconnect?.error?.output?.statusCode;
      currentSock = null;   // pause the command drainer until a fresh socket opens
      socketReady = false;  // and never run commands against a dead/closing socket
      const loggedOut = code === DisconnectReason.loggedOut; wd.close(code);
      log('connection closed', code, loggedOut ? '(logged out ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÂ¢Ã¢â€šÂ¬Ã‚Â delete auth/ and re-scan)' : '(reconnecting)');
      try { sock.ev.removeAllListeners(); sock.end?.(); } catch {}
      if (loggedOut) {
        // The stored credential has been invalidated by WhatsApp. Leaving it on
        // disk makes the NEXT start reload a dead cred and 401 again immediately ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÂ¢Ã¢â€šÂ¬Ã‚Â
        // the infinite 401 loop seen when the service auto-restarts. Clear it so
        // the next start presents a fresh QR instead of reusing dead auth.
        try { fs.rmSync(AUTH_DIR, { recursive: true, force: true }); log('auth dir cleared after logout ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬ÃƒÂ¢Ã¢â€šÂ¬Ã‚Â presenting a fresh QR'); } catch (e) { log('auth clear failed:', e.message); }
        // Now that the dead credential is gone, start AGAIN. With no stored auth,
        // Baileys emits a QR (connection.update -> qr) instead of 401'ing, so the
        // user can re-scan WITHOUT having to kill and relaunch the process. A short
        // backoff lets WhatsApp's anti-abuse cool off before the fresh connect.
        backoff = Math.min(Math.max(backoff, 5000) * 1.5, 30000);
        setTimeout(startGuarded, backoff);
      } else {
        backoff = Math.min(backoff * 1.5, 30000);   // grow the gap, cap at 30s
        setTimeout(startGuarded, backoff);           // guarded => never overlapping sockets
      }
    }
  });

  sock.ev.on('messages.upsert', async ({ messages }) => {
    for (const msg of messages) {
      try {
        if (!targetJid || msg.key.remoteJid !== targetJid) continue;   // only BANK RECEIPTS
        if (msg.key.fromMe) continue;
        const sender = msg.pushName || msg.key.participant || 'unknown';
        const m = msg.message || {};

        // --- EDIT via upsert: a protocolMessage carrying an editedMessage ---
        if (m.protocolMessage?.editedMessage) {
          const newText = extractEditedText(m);
          if (newText && newText.trim()) {
            appendEditedChat(sender, newText.replace(/\n/g, ' '));
            log('EDIT captured:', newText.slice(0, 40));
            schedulePipeline();
          }
          continue;
        }

        const img = m.imageMessage || (m.viewOnceMessage?.message?.imageMessage);

        if (img) {
          const buf = await downloadMediaMessage(msg, 'buffer', {},
            { logger: pino({ level: 'silent' }), reuploadRequest: sock.updateMediaMessage });
          const ts = (msg.messageTimestamp || Math.floor(Date.now() / 1000)).toString();
          const fname = `LIVE-${ts}-${Math.random().toString(36).slice(2, 7)}.jpg`;
          fs.writeFileSync(path.join(INBOX, fname), buf);
          appendChat(sender, `<attached: ${fname}>`);
          if (img.caption) appendChat(sender, img.caption.replace(/\n/g, ' '));
          log('saved image', fname, img.caption ? `+caption "${img.caption.slice(0,30)}"` : '');
          schedulePipeline();
        } else {
          const text = m.conversation || m.extendedTextMessage?.text;
          if (text && text.trim()) {
            appendChat(sender, text.replace(/\n/g, ' '));
            log('caption:', text.slice(0, 40));
            schedulePipeline();
          }
        }
      } catch (e) { log('message handler error:', e.message); }
    }
  });

  // --- EDIT via messages.update: WhatsApp's dedicated edit/revoke channel ---
  sock.ev.on('messages.update', async (updates) => {
    for (const up of updates) {
      try {
        if (!targetJid || up.key?.remoteJid !== targetJid) continue;
        if (up.key?.fromMe) continue;
        const newText = extractEditedText(up.update?.message);
        if (newText && newText.trim()) {
          const sender = up.update?.pushName || up.key?.participant || 'unknown';
          appendEditedChat(sender, newText.replace(/\n/g, ' '));
          log('EDIT captured (update):', newText.slice(0, 40));
          schedulePipeline();
        }
      } catch (e) { log('edit handler error:', e.message); }
    }
  });
}

// --- resilience: never let a stray async Baileys throw kill the process ---
process.on('uncaughtException', (e) => log('uncaughtException (ignored):', e.message));
process.on('unhandledRejection', (e) => log('unhandledRejection (ignored):', e && e.message ? e.message : e));

// --- guarded single-socket start with backoff (prevents reconnect storms) ---
let starting = false;
let backoff = 2000;

async function startGuarded() {
  if (starting) return;
  starting = true;
  try {
    await start();
    backoff = 2000;               // reset on a clean start
  } catch (e) {
    log('start failed:', e.message);
  } finally {
    starting = false;
  }
}

log('starting Baileys capture (no browser). auth dir:', AUTH_DIR);
startGuarded();
