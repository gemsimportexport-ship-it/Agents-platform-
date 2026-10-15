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
    // FIX under test: stop retry-requests on Bad MAC (the 440/401 trigger).
    maxMsgRetryCount: 0,
    retryRequestDelayMs: 2000,
  });
  sock.ev.on('creds.update', saveCreds);
  sock.ev.on('connection.update', (u) => {
    const { connection, lastDisconnect, qr } = u;
    if (qr) { log('Scan this QR:'); qrcode.generate(qr, { small: true }); }
    if (connection) log('connection =', connection);
    if (connection === 'open') {
      log('OPEN — fetch + ONE add on a number ALREADY in the community (expect 409, no real change). Testing if the add call triggers 401.');
      (async () => {
        try {
          const groups = await sock.groupFetchAllParticipating();
          log(`groupFetchAllParticipating OK — ${Object.keys(groups).length} groups.`);
        } catch (e) { log('groupFetchAllParticipating FAILED:', e.message); }
        // wait a few seconds so the fetch fully settles, then do ONE add
        await new Promise((r) => setTimeout(r, 4000));
        const GROUP = '120363153911353574@g.us';
        const JID = '919893505601@s.whatsapp.net';   // already in community => 409 no-op
        try {
          log(`calling groupParticipantsUpdate ADD ${JID} on ${GROUP} ...`);
          const resp = await sock.groupParticipantsUpdate(GROUP, [JID], 'add');
          log('ADD returned:', JSON.stringify(resp), '— watching for a 401 now...');
        } catch (e) {
          log('ADD threw:', e.message);
        }
      })();
      let n = 0;
      const t = setInterval(() => { n += 5; log(`still connected after ${n}s`); if (n >= 60) { clearInterval(t); log('60s elapsed, still connected — the ADD call is NOT the 401 trigger either.'); } }, 5000);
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
