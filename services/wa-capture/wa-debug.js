// wa-debug.js -- logs every send and receipt, and keeps a store of sent messages
// so Baileys can re-send one when a member's phone asks for it again (getMessage).
// The store is kept on disk, so a restart no longer loses it.
import fs from 'fs';
import path from 'path';
import { fileURLToPath } from 'url';
import { BufferJSON } from '@whiskeysockets/baileys';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const LOG = process.env.WA_DEBUG_LOG || 'C:/agents/logs/wa-send-debug.log';
const STORE_DIR = process.env.WA_MSG_STORE || path.join(__dirname, 'msg-store');
const KEEP_DAYS = 7;
const MEM_MAX = 500;

const w = (o) => { try { fs.appendFileSync(LOG, JSON.stringify({ t: new Date().toISOString(), ...o }) + '\n'); } catch {} };
const mem = new Map();
const fileFor = (id) => path.join(STORE_DIR, String(id).replace(/[^A-Za-z0-9_-]/g, '_') + '.json');

try { fs.mkdirSync(STORE_DIR, { recursive: true }); } catch {}

function remember(id, message) {
  mem.set(id, message);
  if (mem.size > MEM_MAX) mem.delete(mem.keys().next().value);
  try { fs.writeFileSync(fileFor(id), JSON.stringify(message, BufferJSON.replacer)); }
  catch (e) { w({ evt: 'store-error', id, error: e.message }); }
}

function recall(id) {
  if (mem.has(id)) return mem.get(id);
  try {
    const m = JSON.parse(fs.readFileSync(fileFor(id), 'utf8'), BufferJSON.reviver);
    mem.set(id, m);
    return m;
  } catch { return undefined; }
}

export function prune(now = Date.now()) {
  let removed = 0;
  try {
    for (const f of fs.readdirSync(STORE_DIR)) {
      const p = path.join(STORE_DIR, f);
      try { if (now - fs.statSync(p).mtimeMs > KEEP_DAYS * 86400000) { fs.unlinkSync(p); removed++; } } catch {}
    }
  } catch {}
  return removed;
}

// True when this service sent the message (it is in the sent store).
export function wasSentByUs(id) { return Boolean(id) && recall(id) !== undefined; }

export function getStored(key) {
  const m = recall(key && key.id);
  w({ evt: 'getMessage', id: key && key.id, found: Boolean(m) });
  return m || undefined;
}

let pruneTimer = null;

export function attach(sock) {
  const orig = sock.sendMessage.bind(sock);
  sock.sendMessage = async (jid, content, opts) => {
    const kind = Object.keys(content || {}).filter((k) => k !== 'caption');
    const t0 = Date.now();
    try {
      const res = await orig(jid, content, opts);
      if (res && res.key && res.key.id && res.message) remember(res.key.id, res.message);
      w({ evt: 'send', jid, kind, id: res?.key?.id, remoteJid: res?.key?.remoteJid, fromMe: res?.key?.fromMe, status: res?.status, ms: Date.now() - t0,
          mime: content?.mimetype, fileName: content?.fileName, bytes: content?.document ? content.document.length : undefined });
      return res;
    } catch (e) {
      w({ evt: 'send-error', jid, kind, error: e && e.message, stack: e && e.stack && e.stack.split('\n').slice(0, 3).join(' | ') });
      throw e;
    }
  };
  sock.ev.on('messages.update', (ups) => { for (const u of ups) if (u.key?.fromMe) w({ evt: 'ack', id: u.key.id, jid: u.key.remoteJid, status: u.update?.status, update: Object.keys(u.update || {}) }); });
  sock.ev.on('message-receipt.update', (ups) => { for (const u of ups) if (u.key?.fromMe) w({ evt: 'receipt', id: u.key.id, jid: u.key.remoteJid, type: u.receipt?.readTimestamp ? 'read' : (u.receipt?.receiptTimestamp ? 'delivered' : 'other'), user: u.receipt?.userJid }); });
  if (!pruneTimer) {
    w({ evt: 'store-pruned', removed: prune() });
    pruneTimer = setInterval(() => w({ evt: 'store-pruned', removed: prune() }), 6 * 3600000);
    pruneTimer.unref?.();
  }
  w({ evt: 'attached', me: sock.user?.id, lid: sock.user?.lid, store: STORE_DIR });
}
