// wa-print-capture.js
// Saves messages from the WhatsApp PRINT group into the wa-print agent's inbox.
// Kept in its own file so it cannot disturb BANK RECEIPTS or any other agent.
// It only downloads and writes files; all print logic lives in agents/wa-print.
//
// Group id comes from agents/wa-print/config.json -> "group_jid" (re-read when the file changes).
// Output: agents/wa-print/data/inbox/<file> + one line per message in data/inbox.jsonl
import fs from 'fs';
import path from 'path';
import { fileURLToPath } from 'url';
import pino from 'pino';
import { downloadMediaMessage } from '@whiskeysockets/baileys';
import * as wdbg from './wa-debug.js';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const PRINT_DIR = process.env.WA_PRINT_DIR || path.resolve(__dirname, '..', '..', 'agents', 'wa-print');
const CFG_FILE = path.join(PRINT_DIR, 'config.json');
const INBOX_DIR = path.join(PRINT_DIR, 'data', 'inbox');
const INBOX_LOG = path.join(PRINT_DIR, 'data', 'inbox.jsonl');
const log = (...a) => console.log(new Date().toISOString(), '[wa-print]', ...a);

let cfgCache = { mtime: 0, jid: '' };
function groupJid() {
  try {
    const st = fs.statSync(CFG_FILE);
    if (st.mtimeMs !== cfgCache.mtime) {
      const c = JSON.parse(fs.readFileSync(CFG_FILE, 'utf8'));
      cfgCache = { mtime: st.mtimeMs, jid: String(c.group_jid || '') };
    }
  } catch { cfgCache = { mtime: 0, jid: '' }; }
  return cfgCache.jid;
}

function withTimeout(promise, ms, label) {
  let t;
  const timeout = new Promise((_, reject) => { t = setTimeout(() => reject(new Error(`TIMEOUT after ${ms}ms: ${label}`)), ms); });
  return Promise.race([promise, timeout]).finally(() => clearTimeout(t));
}

const safe = (s) => String(s || '').replace(/[^A-Za-z0-9._-]/g, '_').slice(0, 80);
const EXT = { 'image/jpeg': '.jpg', 'image/png': '.png', 'image/webp': '.webp', 'application/pdf': '.pdf' };

// Pick out what the print agent cares about. Exported for tests.
export function classify(m) {
  m = m || {};
  const img = m.imageMessage || m.viewOnceMessage?.message?.imageMessage || m.viewOnceMessageV2?.message?.imageMessage;
  if (img) return { kind: 'image', mime: img.mimetype || 'image/jpeg', caption: img.caption || '' };
  const doc = m.documentMessage || m.documentWithCaptionMessage?.message?.documentMessage;
  if (doc) {
    const mime = doc.mimetype || '';
    if (mime === 'application/pdf') return { kind: 'pdf', mime, caption: doc.caption || '', fileName: doc.fileName || '' };
    if (mime.startsWith('image/')) return { kind: 'image', mime, caption: doc.caption || '', fileName: doc.fileName || '' };
    return { kind: 'other', mime, fileName: doc.fileName || '' };
  }
  const text = m.conversation || m.extendedTextMessage?.text;
  if (text && text.trim()) return { kind: 'text', text };
  return null;
}

export function attachPrintCapture(sock) {
  fs.mkdirSync(INBOX_DIR, { recursive: true });
  sock.ev.on('messages.upsert', async ({ messages, type }) => {
    const jid = groupJid();
    if (!jid) return;
    for (const msg of messages) {
      try {
        if (msg.key.remoteJid !== jid) continue;
        // Skip what this service sent itself (polls, notices). Messages typed on the
        // shop's own phone are also fromMe, so fromMe alone is not a reason to skip.
        if (msg.key.fromMe && wdbg.wasSentByUs(msg.key.id)) continue;
        const c = classify(msg.message);
        if (!c || c.kind === 'other') continue;
        const ts = Number(msg.messageTimestamp || Math.floor(Date.now() / 1000));
        const rec = { msg_id: msg.key.id, sender: msg.key.participant || msg.key.remoteJid,
          sender_name: msg.pushName || '', from_me: Boolean(msg.key.fromMe), ts, kind: c.kind,
          upsert_type: type };
        if (c.kind === 'text') rec.text = c.text;
        else {
          const buf = await withTimeout(downloadMediaMessage(msg, 'buffer', {},
            { logger: pino({ level: 'silent' }), reuploadRequest: sock.updateMediaMessage }), 60000, 'print media download');
          const fname = `${ts}-${safe(msg.key.id)}${EXT[c.mime] || (c.kind === 'pdf' ? '.pdf' : '.jpg')}`;
          fs.writeFileSync(path.join(INBOX_DIR, fname), buf);
          Object.assign(rec, { file: fname, mime: c.mime, caption: c.caption || '', file_name: c.fileName || '', bytes: buf.length });
        }
        fs.appendFileSync(INBOX_LOG, JSON.stringify(rec) + '\n');
        log('captured', c.kind, rec.file || (rec.text || '').slice(0, 30));
      } catch (e) {
        // Still record the message so the agent can report the download failure.
        try { fs.appendFileSync(INBOX_LOG, JSON.stringify({ msg_id: msg.key?.id, sender: msg.key?.participant,
          ts: Number(msg.messageTimestamp || 0), kind: 'error', error: e.message }) + '\n'); } catch {}
        log('capture error:', e.message);
      }
    }
  });
  log('print capture attached, inbox', INBOX_DIR);
}
