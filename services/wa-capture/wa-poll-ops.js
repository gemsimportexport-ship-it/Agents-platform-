// wa-poll-ops.js
// Poll support for the shared WhatsApp session. Kept in its own file so it cannot
// disturb the other agents.
//  - op 'send-poll'  : sends a WhatsApp poll to a group (goes through the normal command queue).
//  - attachPollListener(sock): records every vote (decrypted) as one line in poll_votes.jsonl.
// This file only RECORDS votes. "First vote wins" and all job logic belong to the print agent.
import fs from 'fs';
import path from 'path';
import { fileURLToPath } from 'url';
import crypto from 'crypto';
import * as wdbg from './wa-debug.js';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const VOTES_FILE = process.env.WA_POLL_VOTES_FILE || path.join(__dirname, 'poll_votes.jsonl');
const log = (...a) => console.log(new Date().toISOString(), '[wa-poll]', ...a);

function withTimeout(promise, ms, label) {
  let t;
  const timeout = new Promise((_, reject) => { t = setTimeout(() => reject(new Error(`TIMEOUT after ${ms}ms: ${label}`)), ms); });
  return Promise.race([promise, timeout]).finally(() => clearTimeout(t));
}

function appendVote(obj) {
  try { fs.appendFileSync(VOTES_FILE, JSON.stringify(obj) + '\n'); }
  catch (e) { log('vote write failed:', e.message); }
}

async function doSendPoll(sock, groupJid, question, options) {
  if (!groupJid || !/@g\.us$/.test(String(groupJid))) {
    return { ok: false, op: 'send-poll', code: 0, detail: `invalid group_jid: ${groupJid}` };
  }
  const opts = Array.isArray(options) ? options.map((o) => String(o).trim()).filter(Boolean) : [];
  if (!question || opts.length < 2 || new Set(opts).size !== opts.length) {
    return { ok: false, op: 'send-poll', code: 0, detail: 'need a question and 2+ different options' };
  }
  try {
    // selectableCount 1 = single choice
    const res = await withTimeout(sock.sendMessage(groupJid, {
      poll: { name: String(question), values: opts, selectableCount: 1 },
    }), 45000, `send-poll ${groupJid}`);
    const pollId = res && res.key && res.key.id;
    if (!pollId) return { ok: false, op: 'send-poll', code: 0, detail: 'sent but no message id returned' };
    return { ok: true, op: 'send-poll', poll_id: pollId, detail: 'sent' };
  } catch (e) {
    return { ok: false, op: 'send-poll', code: 0, detail: `send-poll error: ${e.message}` };
  }
}

export const pollOps = {
  'send-poll': (sock, cmd) => doSendPoll(sock, cmd.group_jid, cmd.question, cmd.options),
};

// Option names of the stored poll message (any poll version).
function pollOptions(pollMsg) {
  const m = pollMsg || {};
  const c = m.pollCreationMessage || m.pollCreationMessageV2 || m.pollCreationMessageV3 || {};
  return (c.options || []).map((o) => o.optionName || '');
}

// WhatsApp sends each chosen option as sha256(option name). Baileys' own helper
// compares these as text and fails when the hash arrives as a plain byte array,
// which gives "Unknown". So we compare hex strings ourselves. Exported for tests.
export function matchSelected(pollMsg, selectedOptions) {
  const byHash = new Map(pollOptions(pollMsg).map((n) =>
    [crypto.createHash('sha256').update(Buffer.from(n, 'utf8')).digest('hex'), n]));
  return (selectedOptions || []).map((h) => {
    const hex = Buffer.from(h).toString('hex');
    return byHash.get(hex) || `unknown:${hex.slice(0, 12)}`;
  });
}

// Turn one messages.update entry into zero or more vote records. Exported for tests.
export function votesFromUpdate(up, getPoll) {
  const updates = up && up.update && up.update.pollUpdates;
  if (!updates || !updates.length) return [];
  const pollMsg = getPoll(up.key);
  if (!pollMsg) return [{ poll_id: up.key && up.key.id, error: 'poll message not in store (cannot decrypt)' }];
  const out = [];
  for (const pu of updates) {
    try {
      const voter = (pu.pollUpdateMessageKey && (pu.pollUpdateMessageKey.participant || pu.pollUpdateMessageKey.remoteJid)) || null;
      const selected = matchSelected(pollMsg, pu.vote && pu.vote.selectedOptions);
      out.push({ poll_id: up.key.id, group: up.key.remoteJid, voter, selected,
                 vote_ts: Number(pu.senderTimestampMs) || null, seen_at: new Date().toISOString() });
    } catch (e) {
      out.push({ poll_id: up.key && up.key.id, error: `decode failed: ${e.message}` });
    }
  }
  return out;
}

export function attachPollListener(sock) {
  sock.ev.on('messages.update', (updates) => {
    for (const up of updates) {
      try {
        const recs = votesFromUpdate(up, (k) => wdbg.getStored(k));
        for (const r of recs) { appendVote(r); log('vote', JSON.stringify(r)); }
      } catch (e) { log('poll listener error:', e.message); }
    }
  });
  log('poll listener attached');
}
