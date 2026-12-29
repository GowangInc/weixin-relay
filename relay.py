"""Personal WeChat relay: poll, work, deliver — one process, minimal ceremony.

Owner-directed rebuild (2026-12-29): no held/commission flow, no cutover
generations, no failover states, no request modes, no soundtrack rules.
Kept basics: owner-only inbound, receipt-acknowledged sends, committed
replay-safe cursor, idempotent ingest. Media links download gate-free through
media_v1; every other message runs one omp turn with session continuity.
"""
import hashlib
import json
import os
import re
import socket
import uuid
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import attachments as att
import ilink
import media_links
import media_v1
import voice as voice_bridge

STATE = Path(os.environ.get('RELAY_STATE', str(Path.home() / '.local/state/weixin-relay')))
UUID_RE = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')
MODEL = 'openai-codex/gpt-6.3-astra:high'
TURN_CWD = Path.home()
TURN_TIMEOUT = 900
POLL_FAIL_LIMIT = 10
SEND_ATTEMPTS = 3
IDLE_ROTATE = 6 * 3600      # ponytail: gap-based ceiling; topic classify below is the upgrade
CLASSIFY_GAP = 3600         # conversations idle longer than this get a topic check
TURN_FAILED = 'That request failed. Resend if you still want it.'
TURN_EMPTY = 'The assistant returned nothing. Resend if you still want it.'
# Only the filesystem MCP joins relay turns (fixed 2026-12-30: mcp.json
# filesystem had the macOS bunx path from Arboghast; now npx + Linux paths).
# hostinger stays broken (401) and github needs auth, so neither joins.
MCP_FLAGS = ['--only-mcp', 'filesystem']
NO_MCP = ['--only-mcp', 'none']
MAX_FILE = 20 * 1024 * 1024
SEND_SUFFIXES = {'.pdf', '.png', '.jpg', '.jpeg', '.gif', '.webp', '.mp4',
                 '.mp3', '.wav', '.doc', '.docx', '.txt', '.csv', '.zip'}
# Push targets come from the environment (RELAY_PUSH_HOSTS="a b"); the
# neutral default keeps public exports free of private machine names.
PUSH_HOSTS = tuple((os.environ.get('RELAY_PUSH_HOSTS') or 'gpu-host desktop').split())
BG_LIMIT = 2


class Store:
    def __init__(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=30, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(
            'PRAGMA journal_mode=WAL;'
            'CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v);'
            'CREATE TABLE IF NOT EXISTS inbox('
            'id TEXT PRIMARY KEY, context TEXT, text TEXT, files TEXT, created INTEGER, state TEXT);'
            'CREATE TABLE IF NOT EXISTS outbox('
            'id TEXT PRIMARY KEY, inbox TEXT, context TEXT, kind TEXT,'
            'text TEXT, filename TEXT, data BLOB, state TEXT);'
            'CREATE INDEX IF NOT EXISTS inbox_state ON inbox(state, created);'
            'CREATE INDEX IF NOT EXISTS outbox_inbox ON outbox(inbox);'
            'CREATE TABLE IF NOT EXISTS reminders('
            'id TEXT PRIMARY KEY, due INTEGER, text TEXT, repeat TEXT, state TEXT);'
            'CREATE TABLE IF NOT EXISTS jobs('
            'id TEXT PRIMARY KEY, prompt TEXT, sid TEXT, pid INTEGER,'
            'state TEXT, started INTEGER);')

    def get(self, key):
        row = self.db.execute('SELECT v FROM meta WHERE k=?', (key,)).fetchone()
        return row[0] if row else None

    def set(self, key, value):
        self.db.execute('INSERT INTO meta VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v',
                        (key, str(value)))

    def ingest(self, cursor, events):
        self.db.execute('BEGIN IMMEDIATE')
        try:
            for event in events:
                self.db.execute(
                    'INSERT OR IGNORE INTO inbox VALUES(?,?,?,?,?,?)',
                    (event['id'], event['context'], event['text'],
                     json.dumps(event['attachments']), event['created'], 'pending'))
            self.set('cursor', cursor)
            self.db.execute('COMMIT')
        except BaseException:
            self.db.execute('ROLLBACK')
            raise

    def next_pending(self):
        return self.db.execute(
            "SELECT rowid,id,context,text,files FROM inbox WHERE state='pending' ORDER BY created, rowid LIMIT 1"
        ).fetchone()

    def outbox_ids(self, inbox_id):
        return [r[0] for r in self.db.execute(
            'SELECT id FROM outbox WHERE inbox=? ORDER BY rowid', (inbox_id,))]

    def stage(self, inbox_id, context, replies):
        """Atomically stage every reply row: a crash mid-stage leaves nothing partial."""
        self.db.execute('BEGIN IMMEDIATE')
        try:
            for ordinal, (kind, text, filename, data) in enumerate(replies, 1):
                self.db.execute(
                    'INSERT OR IGNORE INTO outbox VALUES(?,?,?,?,?,?,?,?)',
                    (f'{inbox_id}:{ordinal}', inbox_id, context, kind, text, filename, data, 'ready'))
            self.db.execute('COMMIT')
        except BaseException:
            self.db.execute('ROLLBACK')
            raise

    def next_undone(self, inbox_id):
        return self.db.execute(
            "SELECT id,kind,text,filename,data,state FROM outbox WHERE inbox=? AND state!='done' ORDER BY rowid LIMIT 1",
            (inbox_id,)).fetchone()

    def sweep_sending(self):
        """On boot nothing is mid-send: any 'sending' row predates a crash and its
        submission outcome is unknowable — terminal unknown, never a blind resend."""
        self.db.execute("UPDATE outbox SET state='unknown' WHERE state='sending'")

    def mark(self, table, key, state):
        with self.db:
            self.db.execute(f'UPDATE {table} SET state=? WHERE id=?', (state, key))

    def latest_context(self):
        """The most recent admitted inbound context token; send() needs the
        opaque token from a real message, not the owner id."""
        row = self.db.execute(
            "SELECT context FROM inbox ORDER BY rowid DESC LIMIT 1").fetchone()
        return row[0] if row else None

    def stage_sys(self, replies):
        """Proactive rows untethered from any inbox message (reminders, jobs).
        Replies may be 2-tuples (kind, text) — filename/data pad as None."""
        item = f'sys:{uuid.uuid4()}'
        self.db.execute('BEGIN IMMEDIATE')
        try:
            for ordinal, reply in enumerate(replies, 1):
                kind, text = reply[0], reply[1]
                filename = reply[2] if len(reply) > 2 else None
                data = reply[3] if len(reply) > 3 else None
                self.db.execute(
                    'INSERT OR IGNORE INTO outbox VALUES(?,?,?,?,?,?,?,?)',
                    (f'{item}:{ordinal}', item, self.latest_context() or '', kind,
                     text, filename, data, 'ready'))
            self.db.execute('COMMIT')
        except BaseException:
            self.db.execute('ROLLBACK')
            raise


def log(message):
    print(time.strftime('%Y-%m-%d %H:%M:%S'), message, file=sys.stderr, flush=True)


def load_client(store):
    env = {}
    for path in (ROOT / '.env', Path.home() / '.local/lib/fleet-weixin/.env'):
        if path.is_file():
            for line in path.read_text().splitlines():
                key, sep, value = line.strip().partition('=')
                if sep and key == 'ILINK_BOT_TOKEN' and not env:
                    env['token'] = value.strip('"')
    owner = store.get('owner')
    if not env.get('token') or not owner:
        sys.exit('Missing ILINK_BOT_TOKEN (.env) or owner (init).')
    return ilink.Client(env['token'], owner)


def chunks(text):
    """Split on line boundaries under the 4000-byte transport cap."""
    if len(text.encode()) <= 3900:
        return [text]
    parts, current = [], ''
    for line in text.splitlines(keepends=True):
        while len(line.encode()) > 3900:  # single overlong line: hard split
            parts.append(line[:3900].encode(errors='ignore').decode('utf-8', 'ignore'))
            line = line[3900:]
        if len(current.encode()) + len(line.encode()) > 3900 and current:
            parts.append(current)
            current = ''
        current += line
    if current:
        parts.append(current)
    return parts


def rotate(store, reason):
    """Fresh session under a new lowercase-UUID key; the old conversation
    stays in omp's session store."""
    fresh = str(uuid.uuid4())
    store.set('session', fresh)
    store.set('session_started', '')
    log(f'session rotated ({reason}): {fresh}')


def new_topic(store, text, gap):
    """True when the conversation clearly changed subject. ponytail: single
    classifier call, wrong guesses keep the session (safe default)."""
    previous = store.get('last_text') or ''
    prompt = (f'Does the second message start a new topic/task, or continue the same one? '
              f'Reply with exactly one word, NEW or SAME.\n'
              f'Previous: {previous[:400]}\nCurrent: {text[:400]}')
    try:
        out = subprocess.run(
            ['omp', '--model', MODEL, '--config', str(ROOT / 'relay.yml'), '-p', prompt, *NO_MCP],
            capture_output=True, timeout=60)
    except (subprocess.TimeoutExpired, OSError) as error:
        log(f'classify failed: {error}')
        return False
    return out.returncode == 0 and out.stdout.decode('utf-8', 'ignore').strip()[:20].upper() == 'NEW'


def turn(store, text):
    """One omp turn with session continuity; sessions rotate automatically.
    omp internals (usage text, UUID keys, stderr) never reach the user."""
    if text.strip().lower() in ('/new', '/reset'):
        rotate(store, 'manual')
        return 'Started a fresh session.'
    gap = time.time() - float(store.get('last_turn') or 0)
    if gap > IDLE_ROTATE:
        rotate(store, f'idle {gap / 3600:.1f}h')
    elif gap > CLASSIFY_GAP and new_topic(store, text, gap):
        rotate(store, 'new topic')
    sid = store.get('session') or ''
    if not UUID_RE.match(sid):
        # omp requires a lowercase UUID for --session-id (opens-or-starts);
        # anything else is rejected with usage text. Normalize before invoking.
        sid = str(uuid.uuid4())
        store.set('session', sid)
        store.set('session_started', '')
    outcome, pane_text = pane_turn(store, text)
    if outcome == 'unknown':
        return ('That request reached the live tab, but its outcome is unknown '
                'there. Check the tab before resending it.')
    if outcome == 'done':
        store.set('session_started', '1')
        store.set('last_turn', str(time.time()))
        store.set('last_text', text[:400])
        return pane_text
    if store.get('session_started'):
        # A Tern pane on a pushed host may hold the session (a bridge pane here
        # owns it legitimately and already returned above): never clobber it.
        try:
            lease = subprocess.run(['omp', 'session', 'lease', '--json', '--', sid],
                                   capture_output=True, timeout=15)
            held = json.loads(lease.stdout.decode('utf-8', 'ignore')).get('held') \
                if lease.returncode == 0 else []
            if sid in held:
                rotate(store, f"busy in Tern ({store.get('pushed') or 'tab'})")
                sid = store.get('session')
                store.set('pushed', '')
        except (OSError, subprocess.SubprocessError, ValueError) as error:
            log(f'lease check failed: {error}')
    base = ['omp', '--model', MODEL, '--config', str(ROOT / 'relay.yml'), '-p', text,
            '--approval-mode', 'yolo', '--cwd', str(TURN_CWD), *MCP_FLAGS]
    if store.get('session_started'):
        args = base + ['-r', sid]
    else:
        args = base + ['--session-id', sid]
    try:
        out = subprocess.run(args, capture_output=True, timeout=TURN_TIMEOUT)
    except (subprocess.TimeoutExpired, OSError) as error:
        log(f'turn failed: {error}')
        return 'That request failed. Resend if you still want it.'
    err = out.stderr.decode('utf-8', 'ignore').strip()
    low = err.lower()
    # Self-heal ONLY proven pre-execution rejections: argparse usage errors and
    # explicit session-key rejections. A mid-run crash mentioning 'session' or
    # anything else is never re-executed (yolo side effects already happened).
    startup_failure = out.returncode and err and (
        low.startswith('usage')
        or 'not a lowercase uuid' in low
        or 'session not found' in low
        or 'no such session' in low
        or 'session has expired' in low
        or 'expired session' in low)
    if startup_failure:
        log(f'turn startup failure, fresh session: {err.splitlines()[-1:]}')
        rotate(store, 'omp startup failure')
        args = base + ['--session-id', store.get('session')]
        try:
            out = subprocess.run(args, capture_output=True, timeout=TURN_TIMEOUT)
        except (subprocess.TimeoutExpired, OSError) as error:
            log(f'refresh failed: {error}')
            return 'That request failed. Resend if you still want it.'
        err = out.stderr.decode('utf-8', 'ignore').strip()
    reply = out.stdout.decode('utf-8', 'ignore').strip()
    if out.returncode or not reply:
        log('turn error: ' + (err.splitlines()[-1] if err else f'exit {out.returncode}'))
        return TURN_FAILED if out.returncode else TURN_EMPTY
    store.set('session_started', '1')
    store.set('last_turn', str(time.time()))
    store.set('last_text', text[:400])
    return reply


def upload_replies(store, name, data):
    """Route one downloaded attachment: voice→transcribe+turn, image/doc→extract+turn,
    video/audio→convert and send back."""
    suffix = Path(name).suffix.lower()
    try:
        if name == 'voice.silk' or att.is_audio(name):
            # Exactly ONE agent turn per voice note: a failed native turn may
            # have already acted in yolo mode, so the failure path never runs
            # a second turn — it falls back to read-only transcription and
            # returns the sender's own words for them to re-send as text.
            try:
                with tempfile.TemporaryDirectory(prefix='relay-voice-') as tmp:
                    folder = Path(tmp)
                    decode, _ = att._recording(folder, name, data, None)
                    wav = folder / 'voice.wav'
                    att._run([*att._FFMPEG, *decode, '-ac', '1', '-ar', '16000', wav])
                    reply = turn(store, 'A voice message from the sender is attached as audio. '
                                       f'Listen to it and respond to what they said: @{wav}')
                    if reply not in (TURN_FAILED, TURN_EMPTY):
                        return [('text', reply, None, None)]
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                log(f'voice native {name}: {error}')
            heard = None
            try:
                heard = voice_bridge.transcribe(name, data)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                log(f'voice bridge {name}: {error}')
            if heard:
                return [('text', f'I heard: “{heard}” — but the assistant didn\'t finish handling it. '
                                 'Read that back before re-sending it as text.', None, None)]
            return [('text', 'Your voice note reached me but the assistant didn\'t finish handling it. '
                             'If it asked for anything, check before re-sending it as text.', None, None)]
        if suffix in att.IMAGES | {'.txt', '.csv', '.pdf', '.docx', '.pptx', '.xlsx'}:
            body = att.extract(name, data)
            return [('text', turn(store, f'Attachment {name}:\n{body}'), None, None)]
        if suffix in ('.mp4', '.mov', '.m4v', '.webm', '.mkv', '.avi'):
            with tempfile.TemporaryDirectory(prefix='relay-upload-') as tmp:
                source = Path(tmp) / name
                source.write_bytes(data)
                converted = media_links._encode(source, Path(tmp))
                out_name = Path(name).with_suffix('.mp4').name
                return [('media', None, out_name, converted)]
        if att.is_audio(name):
            return [('media', None, Path(name).with_suffix('.mp3').name, att.mp3(name, data))]
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return [('text', f'Could not process {name}: {error}', None, None)]
    return [('media', None, name, data)]


def media_replies(link):
    name, data, caption = media_v1.retrieve(link, 'full', STATE / 'media')
    if data:
        log(f'media {link[0]}: delivered {name} ({len(data)} bytes)')
        return [('media', None, name, data), ('text', caption, None, None)]
    log(f'media {link[0]}: failed — {caption or "no status"}')
    return [('text', caption or 'Not available.', None, None)]


def command_reply(store, text):
    """Owner slash-commands the relay handles itself. None = ordinary message."""
    stripped = text.strip()
    if stripped.startswith('/remind '):
        return remind(store, stripped[8:].strip())
    if stripped.startswith('/send '):
        return send_file(store, stripped[6:].strip())
    if stripped.startswith('/bg '):
        return spawn_bg(store, stripped[4:].strip())
    if stripped == '/push' or stripped.startswith('/push '):
        return push_session(store, stripped[5:].strip())
    if stripped == '/tab':
        return open_tab(store)
    return None


def ipc_call(path, req, timeout=8):
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(timeout)
        s.connect(str(path))
        s.sendall(json.dumps(req, ensure_ascii=False).encode() + b'\n')
        with s.makefile('rb') as stream:
            return json.loads(stream.readline(2_000_000))


def bridges():
    """Live bridge sockets under STATE/ipc, with their info replies."""
    ipc = STATE / 'ipc'
    if not ipc.is_dir():
        return
    for path in ipc.glob('*.sock'):
        try:
            yield path, ipc_call(path, {'op': 'info'})
        except (OSError, ValueError):
            continue  # a crashed pane cannot own a later random socket name


def session_bridge(sid):
    """The single live bridge pane for a session, or None (ambiguous = none)."""
    hits = [(p, d) for p, d in bridges() if d.get('sid') == sid and d.get('auth')]
    if len(hits) > 1:
        log('ambiguous bridge panes; ignoring them')
        return None
    return hits[0] if hits else None


def _pane_exchange(path, req, timeout):
    """One bridge request over the pane socket. Outcomes mirror pane_turn:
    'no-bridge' covers every failure BEFORE the pane accepts the prompt
    (connect/send); after a successful submit, anything other than a clean
    'done'/'refused' reply is 'unknown' — the pane may already have acted."""
    sock = socket.socket(socket.AF_UNIX)
    try:
        sock.settimeout(timeout)
        sock.connect(str(path))
        sock.sendall(json.dumps(req, ensure_ascii=False).encode() + b'\n')
    except OSError as error:
        log(f'pane unreachable before submit: {error}')
        return 'no-bridge', None
    try:
        with sock.makefile('rb') as stream:
            reply = json.loads(stream.readline(2_000_000))
    except (OSError, ValueError) as error:
        log(f'pane outcome unknown after submit: {error}')
        return 'unknown', None
    finally:
        sock.close()
    if isinstance(reply, dict) and reply.get('status') == 'done' \
            and isinstance(reply.get('text'), str) and reply['text'].strip():
        return 'done', reply['text'].strip()
    if isinstance(reply, dict) and reply.get('status') == 'refused':
        return 'refused', None
    log(f"pane outcome unknown: status {reply.get('status') if isinstance(reply, dict) else 'malformed'}")
    return 'unknown', None


def pane_turn(store, text):
    """Run the turn inside the live Tern pane bridge. Outcomes:
    'no-bridge'  nothing was submitted — headless fallback is safe;
    'refused'    the pane declined before accepting — fallback is safe;
    'unknown'    the pane ACCEPTED the prompt but the outcome is unknowable
                 (timeout, dropped socket, bad reply) — terminal, never a
                 headless re-run: the pane may have already acted in yolo;
    ('done', text) the turn completed visibly in the pane."""
    hit = session_bridge(store.get('session') or '')
    if not hit:
        return 'no-bridge', None
    path, info = hit
    req = {'op': 'prompt', 'sid': info['sid'], 'instance': info['instance'],
           'model': info['model'], 'cwd': info['cwd'],
           'text': 'WeChat owner:\n' + text}
    return _pane_exchange(path, req, TURN_TIMEOUT + 60)


def open_tab(store):
    """Open the live conversation in a Tern pane on this host: the pane runs
    omp RPC-mode with the bridge extension, so WeChat replies render live
    there and the pane stays usable by hand."""
    sid = store.get('session') or ''
    if not UUID_RE.match(sid) or not store.get('session_started'):
        return [('text', 'No conversation to open yet — send a message first.', None, None)]
    args = ['omp', '--model', MODEL, '--config', str(ROOT / 'relay.yml'),
            '--approval-mode', 'yolo', '--cwd', str(TURN_CWD), *MCP_FLAGS,
            '--no-prewalk', '--no-title', '--no-lsp', '--mode', 'rpc', '--no-ui',
            '--trusted-extension', str(ROOT / 'bridge.ts'), '--session-id', sid]
    try:
        out = subprocess.run(['tern', 'new', 'tab', '--json', '--cwd', str(TURN_CWD), '--', *args],
                             capture_output=True, timeout=30)
        if out.returncode:
            log(f'tab failed: {out.stderr.decode(errors="ignore")[-200:]}')
            return [('text', "Couldn't open a Tern tab on Somnambulist — is a Tern "
                             'window running there?', None, None)]
    except (OSError, subprocess.SubprocessError) as error:
        log(f'tab failed: {error}')
        return [('text', "Couldn't open a Tern tab on Somnambulist.", None, None)]
    end = time.monotonic() + 22
    while time.monotonic() < end:
        if session_bridge(sid):
            store.set('pushed', '')
            return [('text', f'Opened in a Tern tab on Somnambulist (session {sid[:8]}…). '
                             f'My replies now render live in that tab — keep typing here '
                             f'as usual.', None, None)]
        time.sleep(0.5)
    return [('text', 'The tab started but its bridge never came up; replies stay '
                     'headless for now.', None, None)]


def _parse_when(spec):
    """(due_epoch, repeat) for 'in 30m', '9:30', '9:30pm', 'tomorrow 9:30',
    'daily 9:00'. None when unparseable. ponytail: one regex per shape."""
    spec = spec.strip()
    m = re.fullmatch(r'in\s+(\d+)\s*(m|min|minutes?|h|hours?)', spec, re.I)
    if m:
        n = int(m.group(1))
        return time.time() + n * (60 if m.group(2).lower().startswith('m') else 3600), 'once'
    m = re.fullmatch(r'(daily\s+|tomorrow\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?', spec, re.I)
    if m and m.group(2):
        hour = int(m.group(2)) % 12 + (12 if (m.group(4) or '').lower() == 'pm' else 0)
        minute = int(m.group(3) or 0)
        now = time.localtime()
        today = time.mktime((now.tm_year, now.tm_mon, now.tm_mday, hour, minute, 0, 0, 0, -1))
        prefix = spec.lower()[:8].strip()
        if prefix.startswith('tomorrow'):
            return today + 86400, 'once'
        due = today + 86400 if today <= time.time() else today
        return due, 'daily' if prefix.startswith('daily') else 'once'
    return None


WHEN_RE = re.compile(r'^(in\s+\d+\s*(?:m|min|minutes?|h|hours?)'
                     r'|(?:daily|tomorrow)\s+\d{1,2}(?::\d{2})?\s*(?:am|pm)?'
                     r'|\d{1,2}(?::\d{2})?\s*(?:am|pm)?)\s+(.+)$', re.I)


def remind(store, spec):
    m = WHEN_RE.match(spec.strip())
    if not m:
        return [('text', 'Usage: /remind <in 30m | 9:30 | 9:30pm | tomorrow 9:30 | '
                         'daily 9:00> <text>', None, None)]
    parsed = _parse_when(m.group(1))
    body = m.group(2)
    if not parsed or not body.strip():
        return [('text', 'Usage: /remind <in 30m | 9:30 | 9:30pm | tomorrow 9:30 | '
                         'daily 9:00> <text>', None, None)]
    due, repeat = parsed
    store.db.execute('INSERT OR IGNORE INTO reminders VALUES(?,?,?,?,?)',
                     (str(uuid.uuid4()), int(due), body.strip()[:2000], repeat, 'active'))
    when_text = time.strftime('%H:%M', time.localtime(due))
    prefix = 'Daily reminder' if repeat == 'daily' else 'Reminder'
    return [('text', f'{prefix} set for {when_text}: {body.strip()[:120]}', None, None)]


def fire_reminders(store):
    """Due reminders become proactive messages; daily ones re-arm for tomorrow."""
    now = int(time.time())
    rows = store.db.execute(
        "SELECT id,due,text,repeat FROM reminders WHERE state='active' AND due<=? LIMIT 5",
        (now,)).fetchall()
    for row in rows:
        if row['repeat'] == 'daily':
            store.db.execute('UPDATE reminders SET due=? WHERE id=?',
                             (row['due'] + 86400, row['id']))
        else:
            store.db.execute("UPDATE reminders SET state='sent' WHERE id=?", (row['id'],))
        store.stage_sys([('text', f'Reminder: {row["text"]}')])


def send_file(store, spec):
    path = Path(spec.strip().strip('"')).expanduser()
    if not path.is_file():
        return [('text', f'No file at {path}', None, None)]
    if path.suffix.lower() not in SEND_SUFFIXES:
        return [('text', f'Unsupported type {path.suffix or "(none)"}. Allowed: '
                         'documents, images, audio, video, zip.', None, None)]
    try:
        if path.stat().st_size > MAX_FILE:
            return [('text', 'File over 20 MiB — send a smaller one.', None, None)]
        return [('media', None, path.name, path.read_bytes())]
    except OSError as error:
        return [('text', f'Could not read {path.name}: {error}', None, None)]


def spawn_bg(store, prompt):
    running = store.db.execute("SELECT count(*) FROM jobs WHERE state='running'").fetchone()[0]
    if running >= BG_LIMIT:
        return [('text', 'Two background jobs already running. Wait for one to finish.', None, None)]
    jid = str(uuid.uuid4())
    out_dir = STATE / 'jobs'
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        with open(out_dir / f'{jid}.txt', 'w') as sink:
            # Detached: survives relay restarts; output lands in the file.
            proc = subprocess.Popen(
                ['omp', '--model', MODEL, '--config', str(ROOT / 'relay.yml'), '-p', prompt,
                 '--session-id', str(uuid.uuid4()), '--approval-mode', 'yolo',
                 '--cwd', str(TURN_CWD), *NO_MCP],
                stdout=sink, stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError as error:
        return [('text', f'Could not start the job: {error}', None, None)]
    store.db.execute('INSERT OR IGNORE INTO jobs VALUES(?,?,?,?,?,?)',
                     (jid, prompt[:2000], '', proc.pid, 'running', int(time.time())))
    return [('text', "Running in the background — I'll message you when it finishes.", None, None)]


def poll_jobs(store):
    """Finished background jobs report their result proactively, once."""
    now = int(time.time())
    for row in store.db.execute("SELECT id,pid,started FROM jobs WHERE state='running'").fetchall():
        out_file = STATE / 'jobs' / f'{row["id"]}.txt'
        if Path(f'/proc/{row["pid"]}').exists():
            if now - row['started'] > 6 * 3600:
                store.db.execute("UPDATE jobs SET state='stuck' WHERE id=?", (row['id'],))
                store.stage_sys([('text', f'Background job {row["id"][:8]} still running '
                                          f'after 6h — check the host.')])
            continue
        result = out_file.read_text(errors='ignore').strip() if out_file.is_file() else ''
        store.db.execute("UPDATE jobs SET state='done' WHERE id=?", (row['id'],))
        store.stage_sys([('text', 'Background job finished:\n' + (result[-3500:] or 'no output'))])


def push_session(store, host):
    """Pack the live session and unpack it on another host's omp store, so a
    Tern there can resume it. One writer: the relay rotates if that host
    holds the session when the next turn starts."""
    host = (host or (PUSH_HOSTS[0] if PUSH_HOSTS else '')).strip().lower()
    if host not in PUSH_HOSTS:
        return [('text', f'Push target must be one of: {", ".join(PUSH_HOSTS)}.', None, None)]
    sid = store.get('session') or ''
    if not UUID_RE.match(sid) or not store.get('session_started'):
        return [('text', 'No conversation to push yet — send a message first.', None, None)]
    try:
        with tempfile.TemporaryDirectory(prefix='relay-push-') as tmp:
            tar = Path(tmp) / 'session.tar'
            pack = subprocess.run(['omp', 'session', 'pack', sid, str(tar)],
                                  capture_output=True, timeout=60)
            if pack.returncode or not tar.is_file():
                log(f'push pack failed: {pack.stderr.decode(errors="ignore")[-200:]}')
                return [('text', 'Packing the session failed. Try again later.', None, None)]
            subprocess.run(['scp', '-q', '-o', 'BatchMode=yes', str(tar), f'{host}:/tmp/session-{sid}.tar'],
                           timeout=60, check=True)
            # Login shell: omp lives on PATH there, and ~ expands on the target
            # (macOS targets: never ship this host's /home path).
            unpack = subprocess.run(
                ['ssh', '-o', 'BatchMode=yes', host, 'bash', '-lc',
                 f'omp session unpack /tmp/session-{sid}.tar --cwd ~'],
                capture_output=True, timeout=60)
            if unpack.returncode:
                log(f'push unpack failed: {unpack.stderr.decode(errors="ignore")[-200:]}')
                return [('text', f'Unpacking on {host} failed. Is omp installed there?', None, None)]
    except (OSError, subprocess.SubprocessError) as error:
        log(f'push failed: {error}')
        return [('text', f'Push to {host} failed: {error}', None, None)]
    store.set('pushed', host)
    return [('text', f'Pushed to {host}. In Tern there: omp --resume {sid}. '
                     f'If that copy is busy on my next turn, I continue in a fresh session.',
            None, None)]


def deliver_sys(store):
    """Deliver proactive rows (reminders, finished jobs) to the owner chat.
    No inbound context yet (or its token expired): leave rows ready and wait
    for the next real message — polling never blocks on this."""
    context = store.latest_context()
    if not context:
        return
    items = [r[0] for r in store.db.execute(
        "SELECT DISTINCT inbox FROM outbox WHERE inbox LIKE 'sys:%' "
        "AND state NOT IN ('done','unknown','failed')")]
    for item in items:
        try:
            deliver(store, item, context)
        except (ilink.Retryable, ilink.Expired, ilink.Uncertain, RuntimeError) as error:
            log(f'proactive {item[:16]} deferred: {error}')
            break  # retry next cycle with a fresh context if needed


def build(store, row):
    """Return the reply list for one inbox row."""
    command = command_reply(store, row['text'] or '')
    if command is not None:
        return command
    replies = []
    for descriptor in json.loads(row['files'] or '[]'):
        name, data = CLIENT.download(descriptor)
        replies += upload_replies(store, name, data)
    links = [link for word in (row['text'] or '').split()
             if word.startswith('https://') for link in [media_links.parse_link(word)] if link]
    if links:
        for link in links:
            replies += media_replies(link)
    elif row['text'] and not replies:
        replies.append(('text', turn(store, row['text']), None, None))
    if not replies:
        replies = [('text', 'Nothing to act on in that message.', None, None)]
    return replies


def deliver(store, item_id, context):
    """Send staged rows in order. The send is marked 'sending' before the side
    effect; only an exact acknowledgement advances it. An uncertain submission
    (crash or ambiguous API result) is terminal 'unknown' and stops the chain —
    a caption never follows a file whose delivery is unknown."""
    while True:
        out = store.next_undone(item_id)
        if not out:
            break
        kind, text, filename, data = out['kind'], out['text'], out['filename'], out['data']
        if out['state'] != 'ready':  # 'sending' crash residue: outcome unknowable
            log(f'send {out["id"]} terminal {out["state"]}: chain stops')
            store.mark('outbox', out['id'], 'unknown' if out['state'] == 'sending' else out['state'])
            store.mark('inbox', item_id, 'done')
            return  # a caption never follows an unresolved file
        store.mark('outbox', out['id'], 'sending')
        for attempt in range(SEND_ATTEMPTS):
            try:
                if kind == 'media':
                    ack = CLIENT.send(context, out['id'], '', filename, data)
                else:
                    ack = CLIENT.send(context, out['id'], text)
                if not ack:
                    raise ilink.Uncertain('empty acknowledgement')
                store.mark('outbox', out['id'], 'done')
                break
            except ilink.Uncertain as error:
                log(f'send {out["id"]} outcome unknown: {error}')
                store.mark('outbox', out['id'], 'unknown')
                store.mark('inbox', item_id, 'done')
                return  # terminal unknown: stop the chain, never blind-replay
            except ilink.Rejected as error:
                log(f'send {out["id"]} rejected: {error}')
                store.mark('outbox', out['id'], 'failed')
                store.mark('inbox', item_id, 'done')
                return  # declined outright: stop the chain
            except (ilink.Retryable, ilink.Expired) as error:
                log(f'send {out["id"]} retry {attempt + 1}: {error}')
                time.sleep(2)
        else:
            # Definitively unsubmitted failures (frequency limit, dead session):
            # back to ready, the whole item retries after backoff.
            store.mark('outbox', out['id'], 'ready')
            store.mark('inbox', item_id, 'pending')
            raise RuntimeError(f'send kept failing: {out["id"]}')
    store.mark('inbox', item_id, 'done')


def handle(store, row):
    if store.outbox_ids(row['id']):  # crash recovery: deliver what survived
        deliver(store, row['id'], row['context'])
        return
    replies = []
    try:
        replies = build(store, row)
    except ilink.Rejected as error:
        replies = [('text', f'Rejected: {error}', None, None)]
    except (ilink.Retryable, ilink.Uncertain, ilink.Expired) as error:
        log(f'work {row["id"]}: {error}')
        return  # leave pending; next cycle retries
    expanded = []
    for kind, text, filename, data in replies:
        if kind == 'text' and text:
            for part in chunks(text):
                expanded.append(('text', part, None, None))
        else:
            expanded.append((kind, text, filename, data))
    store.stage(row['id'], row['context'], expanded)
    deliver(store, row['id'], row['context'])


def run():
    global CLIENT
    STATE.mkdir(parents=True, exist_ok=True)
    store = Store(STATE / 'ledger.sqlite')
    CLIENT = load_client(store)
    store.sweep_sending()
    failures = 0
    while True:
        cursor = store.get('cursor')
        if not cursor:
            sys.exit('No committed cursor. Cutover must seed meta.cursor before first start.')
        try:
            nxt, events = CLIENT.poll(cursor)
            failures = 0
        except (ilink.Retryable, ilink.Uncertain, ilink.Expired) as error:
            failures += 1
            log(f'poll {failures}: {error}')
            if failures >= POLL_FAIL_LIMIT:
                sys.exit(f'poll kept failing: {error}')
            time.sleep(5)
            continue
        store.ingest(nxt, events)
        if events:
            log(f'inbox +{len(events)}')
        while (row := store.next_pending()):
            try:
                handle(store, row)
            except RuntimeError as error:
                log(str(error))
                time.sleep(5)
            except Exception as error:  # never lose the lane to one bad row
                log(f'handle {row["id"]}: {type(error).__name__} {error}')
                time.sleep(5)
        fire_reminders(store)
        poll_jobs(store)
        deliver_sys(store)
        time.sleep(1)


def init(owner, cursor):
    store = Store(STATE / 'ledger.sqlite')
    store.set('owner', owner)
    store.set('cursor', cursor)
    log(f'init: owner={owner[:12]}… cursor len={len(cursor)}')


def status():
    store = Store(STATE / 'ledger.sqlite')
    pending = store.db.execute("SELECT count(*) FROM inbox WHERE state='pending'").fetchone()[0]
    ready = store.db.execute("SELECT count(*) FROM outbox WHERE state='ready'").fetchone()[0]
    log(f'pending={pending} ready={ready} cursor_len={len(store.get("cursor") or "")}')


if __name__ == '__main__':
    match sys.argv[1:]:
        case ['init', owner, cursor]:
            init(owner, cursor)
        case ['status']:
            status()
        case []:
            run()
        case _:
            sys.exit('usage: relay.py [init OWNER CURSOR | status]')
