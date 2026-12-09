// wa-watchdog.js -- Telegram alert when WhatsApp is disconnected / needs QR,
// plus a periodic backup of auth/ while connected. Never throws into index.js.
import fs from 'fs';
import path from 'path';
import { fileURLToPath } from 'url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const ENV_FILE = path.resolve(__dirname, '..', '..', '.env');
const AUTH_DIR = path.join(__dirname, 'auth');
const AUTH_BAK = path.join(__dirname, 'auth-backup');
const DOWN_AFTER_MS = 10 * 60 * 1000;
const DOWN_REPEAT_MS = 60 * 60 * 1000;
const QR_REPEAT_MS = 30 * 60 * 1000;
const BACKUP_EVERY_MS = 6 * 60 * 60 * 1000;

const log = (...a) => console.log(new Date().toISOString(), '[wa-watchdog]', ...a);

function readEnv() {
  const out = {};
  try {
    for (const line of fs.readFileSync(ENV_FILE, 'utf8').split(/\r?\n/)) {
      const m = line.match(/^\s*([A-Z0-9_]+)\s*=\s*(.*?)\s*$/);
      if (m) out[m[1]] = m[2].replace(/^["']|["']$/g, '');
    }
  } catch (e) { log('env read failed:', e.message); }
  return out;
}

async function notify(text) {
  const env = readEnv();
  const token = env.TELEGRAM_TOKEN, chat = env.TELEGRAM_CHAT_ID;
  if (!token || !chat) { log('telegram not configured; skipped'); return; }
  try {
    const r = await fetch('https://api.telegram.org/bot' + token + '/sendMessage', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ chat_id: chat, text }),
      signal: AbortSignal.timeout(15000),
    });
    log('telegram status', r.status);
  } catch (e) { log('telegram failed:', e.message); }
}

let connected = false;
let downSince = Date.now();
let lastCode = null;
let lastDownAlert = 0;
let lastQrAlert = 0;
let downAlerted = false;
let lastBackup = 0;

export function open() {
  connected = true;
  downSince = 0;
  if (downAlerted) notify('WhatsApp (wa-capture) is connected again.');
  downAlerted = false;
}

export function close(code) {
  lastCode = code;
  if (connected || !downSince) downSince = Date.now();
  connected = false;
}

export function qr() {
  connected = false;
  if (!downSince) downSince = Date.now();
  const now = Date.now();
  if (now - lastQrAlert > QR_REPEAT_MS) {
    lastQrAlert = now;
    downAlerted = true;
    notify('WhatsApp session needs a QR scan. On the VPS run: Start-Process C:\\agents\\wa-qr.png and scan it from the bot phone (Linked devices). Invoice PDFs and shop-demand will not send until then.');
  }
}

setInterval(() => {
  const now = Date.now();
  if (!connected && downSince && now - downSince > DOWN_AFTER_MS && now - lastDownAlert > DOWN_REPEAT_MS) {
    lastDownAlert = now;
    downAlerted = true;
    const mins = Math.round((now - downSince) / 60000);
    notify('WhatsApp (wa-capture) has been disconnected for ' + mins + ' min (last close code ' + lastCode + '). See C:\\agents\\logs\\agents-wa-capture.out.log');
  }
  if (connected && now - lastBackup > BACKUP_EVERY_MS) {
    lastBackup = now;
    try {
      if (fs.existsSync(path.join(AUTH_DIR, 'creds.json'))) {
        fs.rmSync(AUTH_BAK, { recursive: true, force: true });
        fs.cpSync(AUTH_DIR, AUTH_BAK, { recursive: true });
        log('auth backup refreshed');
      }
    } catch (e) { log('auth backup failed:', e.message); }
  }
}, 60000);

log('watchdog loaded');