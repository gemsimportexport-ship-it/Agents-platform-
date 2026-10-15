/**
 * diag_connect.js — isolate the add->401 behaviour on the Community add group.
 *
 * Confirmed so far (via earlier runs):
 *  - idle connect: 60s stable, no 401  -> account healthy
 *  - + groupFetchAllParticipating: 60s stable -> fetch safe
 *  - + ONE groupParticipantsUpdate add: 401 ~360ms after the add returns 409
 *
 * THIS version tests the next question: is that 401 a HARD logout, or a TRANSIENT
 * drop the session recovers from on reconnect? It:
 *   - reconnects on EVERY close (including 401), WITHOUT wiping auth
 *   - does exactly ONE add per successful connection, on a number already in the
 *     group (expect 409 no-op), up to MAX_ADDS total
 *   - clears its per-connection timer on close (no orphan "still connected" lies)
 * If each reconnect succeeds and a later add also returns 409, the 401 is
 * transient => real fix is "treat this 401 as reconnect, keep auth". If the
 * reconnect itself starts failing (408/401 loop with no open), it is a real
 * logout => the add addressing (phone JID vs LID) is wrong.
 *
 * Separate auth dir (auth_diag); never touches the real session.
 */
import { makeWASocket, useMultiFileAuthState, DisconnectReason } from '@whiskeysockets/baileys';
import qrcode from 'qrcode-terminal';
import pino from 'pino';
import path from 'path';
import { fileURLToPath } from 'url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const AUTH_DIR = path.join(__dirname, 'auth_diag');
const GROUP = '120363153911353574@g.us';
const JID = '919893505601@s.whatsapp.net';   // already in community => 409 no-op
const MAX_ADDS = 1;
const log = (...a) => console.log(new Date().toISOString(), '[diag]', ...a);

let addCount = 0;
let connCount = 0;

async function start() {
  connCount++;
  const myConn = connCount;
  const { state, saveCreds } = await useMultiFileAuthState(AUTH_DIR);
  const sock = makeWASocket({
    auth: state,
    logger: pino({ level: 'silent' }),
    printQRInTerminal: false,
    syncFullHistory: false,
    markOnlineOnConnect: false,
  });
  let timer = null;
  sock.ev.on('creds.update', saveCreds);
  sock.ev.on('connection.update', (u) => {
    const { connection, lastDisconnect, qr } = u;
    if (qr) { log('Scan this QR:'); qrcode.generate(qr, { small: true }); }
    if (connection) log(`[conn#${myConn}] connection =`, connection);

    if (connection === 'open') {
      (async () => {
        try { await sock.groupFetchAllParticipating(); } catch {}
        await new Promise((r) => setTimeout(r, 3000));
        if (addCount >= MAX_ADDS) { log(`done — ${MAX_ADDS} adds attempted across reconnects. If each returned 409 and the session kept recovering, the 401 is TRANSIENT.`); return; }
        addCount++;
        log(`[conn#${myConn}] ADD attempt #${addCount} -> ${JID} on ${GROUP}`);
        try {
          const resp = await sock.groupParticipantsUpdate(GROUP, [JID], 'add');
          const st = resp && resp[0] ? resp[0].status : '?';
          log(`[conn#${myConn}] ADD #${addCount} returned status=${st}. Watching this connection...`);
        } catch (e) {
          log(`[conn#${myConn}] ADD #${addCount} threw:`, e.message);
        }
      })();
      let n = 0;
      timer = setInterval(() => { n += 5; log(`[conn#${myConn}] alive ${n}s`); }, 5000);
    }

    if (connection === 'close') {
      if (timer) { clearInterval(timer); timer = null; }
      const err = lastDisconnect?.error;
      const code = err?.output?.statusCode;
      log(`[conn#${myConn}] CLOSE code = ${code}`);
      // Dump the FULL error so the exact 401 reason WhatsApp sends is visible
      // (device_removed / conflict / bad-request etc.) — the thing we have been
      // guessing at. This is the field that names the real cause.
      try {
        const payload = err && err.output ? err.output.payload : null;
        log(`[conn#${myConn}] payload =`, JSON.stringify(payload));
        log(`[conn#${myConn}] err.message =`, err ? err.message : '(none)');
        log(`[conn#${myConn}] err.data =`, JSON.stringify(err ? err.data : null));
      } catch (e) { log('err dump failed:', e.message); }
      try { sock.ev.removeAllListeners(); sock.end?.(); } catch {}
      // ONE reconnect only, so we do not storm the account with rescans.
      if (myConn < 2 && code !== DisconnectReason.loggedOut) setTimeout(start, 4000);
      else log('stopping (either logged out, or already retried once) — not re-storming.');
    }
  });
}
start();
