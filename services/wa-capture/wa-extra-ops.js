// wa-extra-ops.js
// Extra drainer ops kept OUT of wa-commands.js so a git update of that file cannot remove them.
// Ops: send-group-file (PDF to a group), create-group (customer + office numbers, office numbers made admin).
import fs from 'fs';
import path from 'path';
import { fileURLToPath } from 'url';
import { pollOps } from './wa-poll-ops.js';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const CREATE_CFG = path.join(__dirname, 'group_create_config.json');
const CREATE_STATE = path.join(__dirname, 'group_create_state.json');
const GROUP_SUFFIX = '/ VISHAL GWL';

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const dayKey = () => new Date().toISOString().slice(0, 10);
function withTimeout(promise, ms, label) {
  let t;
  const timeout = new Promise((_, reject) => { t = setTimeout(() => reject(new Error(`TIMEOUT after ${ms}ms: ${label}`)), ms); });
  return Promise.race([promise, timeout]).finally(() => clearTimeout(t));
}
function normPhone(n) {
  let d = String(n || '').replace(/\D/g, '');
  if (d.length === 10) d = '91' + d;
  return d;
}
const jidForNumber = (n) => `${normPhone(n)}@s.whatsapp.net`;

async function doSendGroupFile(sock, groupJid, fileB64, filename, caption) {
  if (!groupJid || !/@g\.us$/.test(String(groupJid))) {
    return { ok: false, op: 'send-group-file', code: 0, detail: `invalid group_jid: ${groupJid}` };
  }
  if (!fileB64) return { ok: false, op: 'send-group-file', code: 0, detail: 'missing file_b64' };
  try {
    const buf = Buffer.from(fileB64, 'base64');
    await withTimeout(sock.sendMessage(groupJid, {
      document: buf, mimetype: 'application/pdf', fileName: filename || 'document.pdf', caption: caption || ''
    }), 60000, `send-group-file ${groupJid}`);
    return { ok: true, op: 'send-group-file', detail: 'sent' };
  } catch (e) {
    return { ok: false, op: 'send-group-file', code: 0, detail: `send-group-file error: ${e.message}` };
  }
}

async function doCreateGroup(sock, subjectRaw, mobile) {
  let cfg;
  try { cfg = JSON.parse(fs.readFileSync(CREATE_CFG, 'utf8')); }
  catch (e) { return { ok: false, op: 'create-group', code: 0, detail: `config missing/invalid: ${e.message}` }; }
  const maxPerDay = cfg.max_per_day || 10;
  const minGapMs = (cfg.min_gap_sec || 60) * 1000;
  let st = {};
  try { st = JSON.parse(fs.readFileSync(CREATE_STATE, 'utf8')); } catch {}
  if (st.day !== dayKey()) st = { day: dayKey(), count: 0, last: 0 };
  const base = String(subjectRaw || '').trim().replace(/\s*\/\s*vishal\s*gwl\s*$/i, '').trim();
  if (!base) return { ok: false, op: 'create-group', code: 0, detail: 'empty group name' };
  const customer = normPhone(mobile);
  if (customer.length < 11) return { ok: false, op: 'create-group', code: 0, detail: `invalid customer mobile: ${mobile}` };
  if (st.count >= maxPerDay) return { ok: false, op: 'create-group', code: 429, detail: `daily create-group cap ${maxPerDay} reached` };
  const wait = (st.last || 0) + minGapMs - Date.now();
  if (wait > 0) return { ok: false, op: 'create-group', code: 429, detail: `throttled, retry in ${Math.ceil(wait / 1000)}s` };

  const subject = `${base} ${GROUP_SUFFIX}`;
  const uid = (sock.user && sock.user.id) ? sock.user.id : '';
  const mePhone = uid.split(':')[0].split('@')[0];
  const wanted = [...new Set([customer, ...(cfg.fixed_numbers || []).map(normPhone)])].filter(Boolean);
  const skipped = wanted.filter((n) => n === mePhone);
  const toAdd = wanted.filter((n) => n !== mePhone);
  const notes = [];
  if (skipped.length) notes.push(`skipped (bot's own number, it is the creator): ${skipped.join(',')}`);

  let md;
  try {
    md = await withTimeout(sock.groupCreate(subject, toAdd.map(jidForNumber)), 60000, 'groupCreate');
  } catch (e) {
    return { ok: false, op: 'create-group', code: 0, detail: `groupCreate error: ${e.message}` };
  }
  st.count = (st.count || 0) + 1;
  st.last = Date.now();
  try { fs.writeFileSync(CREATE_STATE, JSON.stringify(st)); } catch {}
  if (!md || !md.id) return { ok: false, op: 'create-group', code: 0, detail: 'groupCreate returned no group id' };

  const present = new Set((md.participants || [])
    .flatMap((p) => [p.phoneNumber, p.id].filter(Boolean))
    .map((x) => String(x).split('@')[0].split(':')[0]));
  const missing = toAdd.filter((n) => !present.has(n));
  if (missing.length) notes.push(`not confirmed in group (privacy/invite needed, or hidden LID id): ${missing.join(',')}`);

  // Make the fixed office numbers admins (the bot is already the creator). Best effort only.
  const adminTargets = (cfg.fixed_numbers || []).map(normPhone).filter((n) => n && n !== mePhone);
  if (adminTargets.length) {
    try {
      await sleep(3000);
      const pr = await withTimeout(sock.groupParticipantsUpdate(md.id, adminTargets.map(jidForNumber), 'promote'), 30000, 'promote');
      const bad = (Array.isArray(pr) ? pr : []).filter((x) => String(x.status) !== '200');
      notes.push(bad.length
        ? `admin promote not applied for ${bad.length} of ${adminTargets.length} (status ${bad.map((x) => x.status).join(',')})`
        : `made admin: ${adminTargets.length} office numbers`);
    } catch (e) { notes.push(`admin promote failed: ${e.message}`); }
  }
  return { ok: true, op: 'create-group', jid: md.id, subject, notes, detail: 'created' };
}

export const extraOps = {
  ...pollOps,
  'send-group-file': (sock, cmd) => doSendGroupFile(sock, cmd.group_jid, cmd.file_b64, cmd.filename, cmd.caption),
  'create-group': (sock, cmd) => doCreateGroup(sock, cmd.subject, cmd.mobile),
};