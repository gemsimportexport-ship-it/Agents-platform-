/**
 * diag_connect.js — bare-minimum Baileys connect test.
 *
 * PURPOSE: prove whether the 515 -> 401 logout right after a QR scan is caused by
 * OUR code (add/send/presence) or by the WhatsApp account itself. This script does
 * NOTHING after connecting: no group fetch, no add, no send, no presence, no
 * command drainer. It just connects and logs every connection.update.
 *
 * If THIS still gets 401 within seconds of connecting, the logout is server-side
 * (account flagged / device-link rejected) — our wa-capture code cannot be the
 * cause, because this script runs none of it.
 *
 * Uses a SEPARATE auth dir (./auth_diag) so it never touches the real session.
 * Run:  node diag_connect.js       (scan the QR, then just watch)
 */
import { makeWASocket, useMultiFileAuthState, DisconnectReason } from '@whiskeysockets/baileys';
import qrcode from 'qrcode-terminal';
import pino from 'pino';
import path from 'path';
import { fileURLToPath } from 'url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const AUTH_DIR = path.join(__dirname, 'auth_diag');
const log = (...a) => console.log(new Date().toISOString(), '[diag]', ...a);

async function start() {
  const { state, saveCreds } = await useMultiFileAuthState(AUTH_DIR);
  const sock = makeWASocket({
    auth: state,
    logger: pino({ level: 'silent' }),
    printQRInTerminal: false,
    syncFullHistory: false,
    markOnlineOnConnect: false,
  });
  sock.ev.on('creds.update', saveCreds);
  sock.ev.on('connection.update', (u) => {
    const { connection, lastDisconnect, qr } = u;
    if (qr) { log('Scan this QR:'); qrcode.generate(qr, { small: true }); }
    if (connection) log('connection =', connection);
    if (connection === 'open') {
      log('OPEN — doing NOTHING. Watching for 60s. If no 401 appears, our code is the cause.');
      let n = 0;
      const t = setInterval(() => { n += 5; log(`still connected after ${n}s (no command sent)`); if (n >= 60) { clearInterval(t); log('60s elapsed, still connected — session is HEALTHY, logout was our code.'); } }, 5000);
    }
    if (connection === 'close') {
      const code = lastDisconnect?.error?.output?.statusCode;
      const loggedOut = code === DisconnectReason.loggedOut;
      log('CLOSE code =', code, loggedOut ? '(401 LOGGED OUT — server-side, NOT our code)' : '(reconnecting)');
      if (!loggedOut) setTimeout(start, 3000);
      else log('Account rejected this bare connection. The logout is NOT caused by wa-capture logic.');
    }
  });
}
start();
