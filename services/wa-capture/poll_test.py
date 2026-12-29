"""Poll test for the shared WhatsApp session.

  python poll_test.py list                 -> prints your groups (name + id)
  python poll_test.py send GROUP_ID        -> sends a test poll, then waits 90s and prints votes

Uses the same command/result files as the other agents. Sends ONE poll only.
"""
import json, os, sys, time, uuid

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, '..', '..', 'agents', 'wa-community', 'data')
CMD = os.environ.get('WA_CMD_FILE', os.path.join(DATA, 'wa_commands.jsonl'))
RES = os.environ.get('WA_RESULT_FILE', os.path.join(DATA, 'wa_results.jsonl'))
VOTES = os.environ.get('WA_POLL_VOTES_FILE', os.path.join(HERE, 'poll_votes.jsonl'))


def enqueue(cmd):
    cmd['id'] = 'polltest-' + uuid.uuid4().hex[:8]
    with open(CMD, 'a', encoding='utf-8') as f:
        f.write(json.dumps(cmd) + '\n')
    return cmd['id']


def wait_result(cid, secs=60):
    end = time.time() + secs
    while time.time() < end:
        if os.path.exists(RES):
            with open(RES, encoding='utf-8') as f:
                for line in f:
                    try:
                        r = json.loads(line)
                    except Exception:
                        continue
                    if r.get('id') == cid:
                        return r
        time.sleep(1)
    return None


def main():
    if len(sys.argv) < 2:
        print(__doc__); return
    if sys.argv[1] == 'list':
        r = wait_result(enqueue({'op': 'list'}))
        if not r:
            print('NO RESULT (is the wa-capture service connected?)'); return
        for g in r.get('groups', []):
            print(g['jid'], '|', g['subject'], '|', g['your_role'])
    elif sys.argv[1] == 'send' and len(sys.argv) > 2:
        r = wait_result(enqueue({'op': 'send-poll', 'group_jid': sys.argv[2],
                                 'question': 'Poll test - select paper size', 'options': ['A4', 'A5']}))
        print('SEND RESULT:', r)
        if not r or not r.get('ok'):
            return
        print('Now vote on the poll in WhatsApp (A4 or A5). Waiting 90 seconds...')
        time.sleep(90)
        found = False
        if os.path.exists(VOTES):
            with open(VOTES, encoding='utf-8') as f:
                for line in f:
                    if r['poll_id'] in line:
                        print('VOTE:', line.strip()); found = True
        print('VOTES SEEN' if found else 'NO VOTE SEEN')
    else:
        print(__doc__)


main()
