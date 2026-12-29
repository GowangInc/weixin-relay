"""Offline tests for the mini relay: mocked client, omp, media and network."""
import json
import socket
import sqlite3
import subprocess
import time
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import relay


def offline_guard(case):
    """Fail closed on real network addresses; AF_UNIX paths are local IPC."""
    real = socket.socket.connect
    def guarded(sock, address):
        if isinstance(address, (str, bytes)):
            return real(sock, address)
        raise AssertionError('unexpected network connect')
    case.enterContext(patch('socket.socket.connect', guarded))


class Base(unittest.TestCase):
    def setUp(self):
        offline_guard(self)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        relay.STATE = Path(self.tmp.name)
        self.store = relay.Store(Path(self.tmp.name) / 'ledger.sqlite')
        self.store.set('owner', 'owner123')
        self.store.set('cursor', 'seedcursor')
        relay.CLIENT = FakeClient()
        self.turns = []

    def event(self, id='m1', text='', files=None):
        return dict(id=id, sender='owner123', context='ctx-token', text=text,
                    attachments=files or [], created=1700000000000, origins=[])

    def turn(self, reply='assistant reply'):
        def fake(args, capture_output, timeout):
            self.turns.append(args)
            relay.CLIENT.turn_calls.append(args)
            class Done:
                returncode, stdout, stderr = 0, reply.encode(), b''
            return Done()
        return fake


class FakeClient:
    def __init__(self):
        self.sent = []
        self.downloads = {}
        self.turn_calls = []

    def poll(self, cursor):
        return cursor, []

    def download(self, descriptor):
        return self.downloads[json.dumps(descriptor, sort_keys=True)]

    def send(self, context, delivery_id, text, filename=None, data=None):
        self.sent.append((context, delivery_id, text, filename, data))
        return 'srv-' + delivery_id


class TestIngest(Base):
    def test_ingest_dedupes_and_commits_cursor(self):
        self.store.ingest('c2', [self.event('m1', 'hello'), self.event('m2', 'hi')])
        self.store.ingest('c3', [self.event('m1', 'hello')])
        rows = self.store.db.execute('SELECT id,text FROM inbox ORDER BY rowid').fetchall()
        self.assertEqual([tuple(r) for r in rows], [('m1', 'hello'), ('m2', 'hi')])
        self.assertEqual(self.store.get('cursor'), 'c3')

    def test_pending_oldest_first(self):
        self.store.ingest('c2', [self.event('m1', 'a', ), self.event('m2', 'b')])
        self.store.db.execute("UPDATE inbox SET created=1 WHERE id='m2'")
        self.assertEqual(self.store.next_pending()['id'], 'm2')


class TestTurn(Base):
    def test_first_turn_uses_session_id_then_resume(self):
        self.store.ingest('c2', [self.event(text='hello there')])
        row = self.store.next_pending()
        with patch.object(relay.subprocess, 'run', self.turn()):
            relay.handle(self.store, row)
        self.assertIn('--session-id', self.turns[0])
        self.assertEqual(relay.CLIENT.sent[0][2], 'assistant reply')
        # Second message resumes (a lease check precedes the omp call).
        self.store.ingest('c3', [self.event('m2', 'again')])
        with patch.object(relay.subprocess, 'run', self.turn('two')):
            relay.handle(self.store, self.store.next_pending())
        self.assertIn('-r', self.turns[-1])

    def test_new_rotates_session_to_uuid(self):
        self.store.ingest('c2', [self.event(text='/new')])
        with patch.object(relay.subprocess, 'run', self.turn()):
            relay.handle(self.store, self.store.next_pending())
        self.assertTrue(relay.UUID_RE.match(self.store.get('session')))
        self.assertEqual(relay.CLIENT.sent[0][2], 'Started a fresh session.')

    def test_invalid_stored_sid_normalized_before_omp(self):
        self.store.ingest('c2', [self.event(text='hello')])
        self.store.set('session', 'weixin-personal-20261229-182704')  # legacy non-UUID
        self.store.set('session_started', '1')
        self.store.set('last_turn', str(time.time()))
        with patch.object(relay.subprocess, 'run', self.turn()):
            relay.handle(self.store, self.store.next_pending())
        stored = self.store.get('session')
        self.assertTrue(relay.UUID_RE.match(stored))
        self.assertEqual(self.turns[0][-1], stored)
        self.assertIn('--session-id', self.turns[0])  # opened fresh, not resumed

    def test_turn_failure_returns_plain_text_without_internals(self):
        self.store.ingest('c2', [self.event(text='hello')])
        class Bad:
            returncode, stdout, stderr = 1, b'', b"error: --session-id opens the session carrying a lowercase UUID, or starts one under it\n"
        with patch.object(relay.subprocess, 'run', lambda *a, **k: Bad()):
            relay.handle(self.store, self.store.next_pending())
        sent = relay.CLIENT.sent[0][2]
        self.assertEqual(sent, 'That request failed. Resend if you still want it.')
        self.assertNotIn('UUID', sent)
        self.assertNotIn('session', sent)

    def test_stale_resume_self_heals_into_fresh_session(self):
        self.store.ingest('c2', [self.event(text='hello')])
        old_sid = str(__import__('uuid').uuid4())
        self.store.set('session', old_sid)
        self.store.set('session_started', '1')
        self.store.set('last_turn', str(time.time()))
        lease = ['omp', 'session', 'lease']
        def fake(args, capture_output, timeout):
            self.turns.append(args)
            if list(args[:3]) == lease:
                return subprocess.CompletedProcess(args, 0, b'{"held": []}', b'')
            if '-r' in args and args[-1] == old_sid:
                return subprocess.CompletedProcess(args, 1, b'', f"error: session not found: {old_sid}\n".encode())
            return subprocess.CompletedProcess(args, 0, b'healed reply', b'')
        with patch.object(relay.subprocess, 'run', fake):
            relay.handle(self.store, self.store.next_pending())
        self.assertEqual(relay.CLIENT.sent[0][2], 'healed reply')
        self.assertEqual(self.turns[0][-1], old_sid)                    # first: resume of old
        self.assertEqual(self.turns[-1][-1], self.store.get('session'))  # retry: fresh sid
        self.assertNotEqual(self.turns[-1][-1], old_sid)
        self.assertEqual(self.store.get('session_started'), '1')

    def test_mid_run_crash_never_reruns(self):
        self.store.ingest('c2', [self.event(text='do a thing')])
        self.store.set('session_started', '1')
        class Crash:
            returncode, stdout, stderr = 1, b'', b'Traceback (most recent call last):\nRuntimeError\n'
        def crash(args, capture_output, timeout):
            relay.CLIENT.turn_calls.append(args)
            return Crash()
        with patch.object(relay.subprocess, 'run', crash):
            relay.handle(self.store, self.store.next_pending())
        self.assertEqual(relay.CLIENT.sent[0][2], 'That request failed. Resend if you still want it.')
        self.assertEqual(len(relay.CLIENT.turn_calls), 1)

    def test_idle_gap_rotates_session(self):
        self.store.ingest('c2', [self.event(text='morning!')])
        old_sid = str(__import__('uuid').uuid4())
        self.store.set('session', old_sid)
        self.store.set('session_started', '1')
        self.store.set('last_turn', str(time.time() - relay.IDLE_ROTATE - 60))
        with patch.object(relay.subprocess, 'run', self.turn()):
            relay.handle(self.store, self.store.next_pending())
        fresh = self.store.get('session')
        self.assertNotEqual(fresh, old_sid)
        self.assertEqual(self.turns[0][-1], fresh)
        self.assertIn('--session-id', self.turns[0])

    def test_new_topic_after_long_gap_rotates(self):
        self.store.ingest('c2', [self.event(text='book a flight to tokyo')])
        old_sid = str(__import__('uuid').uuid4())
        self.store.set('session', old_sid)
        self.store.set('session_started', '1')
        self.store.set('last_turn', str(time.time() - relay.CLASSIFY_GAP - 60))
        self.store.set('last_text', 'we were debugging the kodi skin')
        def classify_then_turn(args, capture_output, timeout):
            if 'NEW or SAME' in args[args.index('-p') + 1]:
                return subprocess.CompletedProcess(args, 0, b'NEW\n', b'')
            return subprocess.CompletedProcess(args, 0, b'ok done', b'')
        with patch.object(relay.subprocess, 'run', classify_then_turn):
            relay.handle(self.store, self.store.next_pending())
        fresh = self.store.get('session')
        self.assertNotEqual(fresh, old_sid)
        self.assertEqual(relay.CLIENT.sent[0][2], 'ok done')

    def test_same_topic_keeps_session(self):
        self.store.ingest('c2', [self.event(text='continue')])
        old_sid = str(__import__('uuid').uuid4())
        self.store.set('session', old_sid)
        self.store.set('session_started', '1')
        self.store.set('last_turn', str(time.time() - relay.CLASSIFY_GAP - 60))
        self.store.set('last_text', 'about the kodi skin')
        def classify_then_turn(args, capture_output, timeout):
            if 'NEW or SAME' in args[args.index('-p') + 1]:
                return subprocess.CompletedProcess(args, 0, b'SAME\n', b'')
            return subprocess.CompletedProcess(args, 0, b'continued answer', b'')
        with patch.object(relay.subprocess, 'run', classify_then_turn):
            relay.handle(self.store, self.store.next_pending())
        self.assertEqual(self.store.get('session'), old_sid)
        self.assertEqual(relay.CLIENT.sent[0][2], 'continued answer')

    def test_long_reply_chunks_under_cap(self):
        self.store.ingest('c2', [self.event(text='hello')])
        reply = ('line\n' * 1200)
        with patch.object(relay.subprocess, 'run', self.turn(reply)):
            relay.handle(self.store, self.store.next_pending())
        texts = [s[2] for s in relay.CLIENT.sent]
        self.assertTrue(len(texts) > 1)
        self.assertTrue(all(len(t.encode()) <= 4000 for t in texts))
        self.assertEqual(len(''.join(texts).encode()), len(reply.strip().encode()))


class TestVoice(Base):
    def wav(self, seconds=1, freq=440):
        import math, struct
        rate = 16000
        frames = b''.join(struct.pack('<h', int(3000 * math.sin(2 * math.pi * freq * i / rate)))
                          for i in range(rate * seconds))
        header = b'RIFF' + (36 + len(frames)).to_bytes(4, 'little') + b'WAVEfmt ' + (
            16).to_bytes(4, 'little') + (1).to_bytes(2, 'little') + (1).to_bytes(2, 'little') + \
            rate.to_bytes(4, 'little') + (rate * 2).to_bytes(4, 'little') + (2).to_bytes(2, 'little') + \
            (16).to_bytes(2, 'little') + b'data' + len(frames).to_bytes(4, 'little')
        return header + frames

    DECODE = (['-f', 's16le', '-ar', '16000', '-ac', '1', '-i', 'pcm'], 1.0)

    def decode_patched(self, run_fake):
        return [patch.object(relay.voice_bridge.att, '_recording', return_value=self.DECODE),
                patch.object(relay.voice_bridge.att, '_run', lambda *a, **k: b''),
                patch.object(relay.voice_bridge.subprocess, 'run', run_fake)]

    def test_transcribe_streams_wav_and_returns_text(self):
        calls = []
        payloads = []
        def fake_ffmpeg(args, data=None, timeout=60, **kwargs):
            open(args[-1], 'wb').write(self.wav())  # produce the wav att._run would
            return b''
        def fake_run(args, capture_output=None, timeout=None, input=None, **kwargs):
            calls.append(args)
            payloads.append(input)
            if args[0] == 'ssh':
                return subprocess.CompletedProcess(args, 0, b'hello from the voice note', b'')
            return subprocess.CompletedProcess(args, 0, b'', b'')
        with patch.object(relay.voice_bridge.att, '_recording', return_value=self.DECODE), \
                patch.object(relay.voice_bridge.att, '_run', fake_ffmpeg), \
                patch.object(relay.voice_bridge.subprocess, 'run', fake_run):
            text = relay.voice_bridge.transcribe('voice.wav', self.wav())
        self.assertEqual(text, 'hello from the voice note')
        self.assertFalse(any(a[0] == 'scp' for a in calls))
        ssh_calls = [a for a in calls if a[0] == 'ssh']
        self.assertEqual(len(ssh_calls), 1)
        self.assertIn(relay.voice_bridge.HOST, ssh_calls[0])
        self.assertIn('-', ssh_calls[0])
        self.assertEqual(payloads[-1], self.wav())  # full wav streamed on stdin

    def test_ssh_failure_is_plain_valueerror(self):
        def fail_ssh(args, capture_output=None, timeout=None, input=None, **kwargs):
            if args[0] == 'ssh':
                return subprocess.CompletedProcess(args, 255, b'', b'connection refused')
            return subprocess.CompletedProcess(args, 0, b'', b'')
        with patch.object(relay.voice_bridge.att, '_recording', return_value=self.DECODE), \
                patch.object(relay.voice_bridge.att, '_run',
                             lambda a, **k: (open(a[-1], 'wb').write(self.wav()), b'')[1]), \
                patch.object(relay.voice_bridge.subprocess, 'run', fail_ssh):
            with self.assertRaises(ValueError) as caught:
                relay.voice_bridge.transcribe('voice.wav', self.wav())
        self.assertIn('failed', str(caught.exception))

    def test_remote_failure_carries_reason(self):
        def decode_then_fail(args, capture_output=None, timeout=None, input=None, **kwargs):
            if args[0] == 'ssh':
                return subprocess.CompletedProcess(args, 1, b'', b'transcribe failed: empty transcript (silence)')
            return subprocess.CompletedProcess(args, 0, b'', b'')
        with patch.object(relay.voice_bridge.att, '_recording', return_value=self.DECODE), \
                patch.object(relay.voice_bridge.att, '_run',
                             lambda a, **k: (open(a[-1], 'wb').write(self.wav()), b'')[1]), \
                patch.object(relay.voice_bridge.subprocess, 'run', decode_then_fail):
            with self.assertRaises(ValueError) as caught:
                relay.voice_bridge.transcribe('voice.wav', self.wav())
        self.assertIn('silence', str(caught.exception))

    def voice_event(self, data=None):
        descriptor = [{'type': 3, 'item': {'media': {'aes_key': 'x'}}}]
        self.store.ingest('c2', [self.event(text='', files=descriptor)])
        relay.CLIENT.downloads[json.dumps(descriptor[0], sort_keys=True)] = ('voice.silk', data or self.wav())

    def test_voice_native_attachment_feeds_turn(self):
        self.voice_event()
        with patch.object(relay.att, '_recording', return_value=self.DECODE), \
                patch.object(relay.att, '_run', lambda *a, **k: b''), \
                patch.object(relay.subprocess, 'run', self.turn('heard the request')):
            relay.handle(self.store, self.store.next_pending())
        self.assertEqual(relay.CLIENT.sent[0][2], 'heard the request')
        prompt = self.turns[0][6]
        self.assertIn('@', prompt)
        self.assertIn('voice.wav', prompt)
        self.assertNotIn('transcript', prompt)

    def test_voice_failed_turn_returns_transcript_not_second_turn(self):
        self.voice_event()
        def native_fails(args, capture_output, timeout):
            self.turns.append(args)
            class Crash:
                returncode, stdout, stderr = 1, b'', b'Traceback\nRuntimeError\n'
            return Crash()
        with patch.object(relay.att, '_recording', return_value=self.DECODE), \
                patch.object(relay.att, '_run', lambda *a, **k: b''), \
                patch.object(relay.voice_bridge, 'transcribe', return_value='remind me about bread'), \
                patch.object(relay.subprocess, 'run', native_fails):
            relay.handle(self.store, self.store.next_pending())
        sent = relay.CLIENT.sent[0][2]
        self.assertIn('remind me about bread', sent)
        self.assertIn("didn't finish", sent)
        self.assertEqual(len(self.turns), 1)  # no second agent turn, ever

    def test_voice_all_paths_down_replies_honest(self):
        self.voice_event()
        def native_fails(args, capture_output, timeout):
            self.turns.append(args)
            class Crash:
                returncode, stdout, stderr = 1, b'', b'Traceback\nRuntimeError\n'
            return Crash()
        with patch.object(relay.att, '_recording', return_value=self.DECODE), \
                patch.object(relay.att, '_run', lambda *a, **k: b''), \
                patch.object(relay.voice_bridge, 'transcribe',
                             side_effect=ValueError('Voice bridge could not reach the transcription host.')), \
                patch.object(relay.subprocess, 'run', native_fails):
            relay.handle(self.store, self.store.next_pending())
        sent = relay.CLIENT.sent[0][2]
        self.assertIn("didn't finish", sent)
        self.assertIn('check before re-sending', sent)
        self.assertEqual(len(self.turns), 1)

    def test_voice_message_replies_with_turn(self):
        self.voice_event()
        with patch.object(relay.att, '_recording', return_value=self.DECODE), \
                patch.object(relay.att, '_run', lambda *a, **k: b''), \
                patch.object(relay.subprocess, 'run', self.turn('reminder set')):
            relay.handle(self.store, self.store.next_pending())
        self.assertEqual(relay.CLIENT.sent[0][2], 'reminder set')
        self.assertIn('attached as audio', self.turns[0][6])

    def test_bridge_failure_replies_honest(self):
        self.voice_event()
        with patch.object(relay.voice_bridge, 'transcribe',
                          side_effect=ValueError('Voice bridge could not reach the transcription host.')):
            relay.handle(self.store, self.store.next_pending())
        sent = relay.CLIENT.sent[0][2]
        self.assertIn("didn't finish", sent)
        self.assertIn('check before re-sending', sent)
        self.assertNotIn('scp', sent)


class TestMedia(Base):
    def test_link_message_downloads_and_sends_file_then_caption(self):
        self.store.ingest('c2', [self.event(text='https://www.instagram.com/reel/abc123/')])
        with patch.object(relay.media_v1, 'retrieve',
                          return_value=('Instagram.mp4', b'video-bytes', '@poster\nCaption text')):
            relay.handle(self.store, self.store.next_pending())
        self.assertEqual([(s[3], s[4]) for s in relay.CLIENT.sent],
                         [('Instagram.mp4', b'video-bytes'), (None, None)])
        self.assertEqual(relay.CLIENT.sent[1][2], '@poster\nCaption text')

    def test_failed_link_sends_plain_status(self):
        self.store.ingest('c2', [self.event(text='https://www.instagram.com/reel/abc123/')])
        with patch.object(relay.media_v1, 'retrieve',
                          return_value=(None, None, 'This video has no audio track. No video was sent.')):
            relay.handle(self.store, self.store.next_pending())
        self.assertEqual(relay.CLIENT.sent[0][2], 'This video has no audio track. No video was sent.')

    def test_unknown_url_falls_through_to_turn(self):
        self.store.ingest('c2', [self.event(text='read https://example.com/page and summarize')])
        with patch.object(relay.subprocess, 'run', self.turn('summary')):
            relay.handle(self.store, self.store.next_pending())
        self.assertEqual(relay.CLIENT.sent[0][2], 'summary')


class TestUploads(Base):
    def test_video_upload_is_converted_and_sent_back(self):
        descriptor = [{'type': 5, 'item': {'media': {'aes_key': 'x'}, 'file_name': 'clip.mov'}}]
        self.store.ingest('c2', [self.event(files=descriptor)])
        relay.CLIENT.downloads[json.dumps(descriptor[0], sort_keys=True)] = ('clip.mov', b'rawvideo')
        with tempfile.TemporaryDirectory() as tmp, patch.object(relay.media_links, '_encode',
                                                               return_value=b'converted') as enc:
            source = Path(tmp) / 'clip.mov'
            source.write_bytes(b'rawvideo')
            with patch.object(relay.att, 'is_audio', return_value=False):
                relay.handle(self.store, self.store.next_pending())
        self.assertEqual(relay.CLIENT.sent[0][3], 'clip.mp4')
        self.assertEqual(relay.CLIENT.sent[0][4], b'converted')

    def test_document_upload_feeds_the_turn(self):
        descriptor = [{'type': 4, 'item': {'media': {'aes_key': 'x'}, 'file_name': 'notes.txt'}}]
        self.store.ingest('c2', [self.event(files=descriptor)])
        relay.CLIENT.downloads[json.dumps(descriptor[0], sort_keys=True)] = ('notes.txt', b'note body')
        with patch.object(relay.att, 'extract', return_value='note body'), \
                patch.object(relay.subprocess, 'run', self.turn('summarized notes')):
            relay.handle(self.store, self.store.next_pending())
        self.assertEqual(relay.CLIENT.sent[0][2], 'summarized notes')
        prompt = self.turns[0][self.turns[0].index('-p') + 1]
        self.assertIn('notes.txt', prompt)
        self.assertIn('note body', prompt)

    def test_voice_bridge_down_reply_is_honest(self):
        descriptor = [{'type': 3, 'item': {'media': {'aes_key': 'x'}}}]
        self.store.ingest('c2', [self.event(files=descriptor)])
        relay.CLIENT.downloads[json.dumps(descriptor[0], sort_keys=True)] = ('voice.silk', b'#!SILK_V3audio')
        with patch.object(relay.att, 'is_audio', return_value=True), \
                patch.object(relay.att, '_silk', return_value=1.0), \
                patch.object(relay.voice_bridge.subprocess, 'run',
                             side_effect=subprocess.TimeoutExpired('scp', 30)):
            relay.handle(self.store, self.store.next_pending())
        sent = relay.CLIENT.sent[0][2]
        self.assertIn("didn't finish", sent)
        self.assertIn('check before re-sending', sent)
        self.assertNotIn('transcribe config', sent)


class TestDelivery(Base):
    def test_crash_between_send_and_ack_resends_only_unsent(self):
        self.store.ingest('c2', [self.event(text='hello')])
        row = self.store.next_pending()
        with patch.object(relay.subprocess, 'run', self.turn('part one\npart two\npart three')):
            relay.handle(self.store, row)
        ids = [s[1] for s in relay.CLIENT.sent]
        self.assertTrue(len(ids) >= 1)
        # Simulate crash: reset the later row(s) to ready, keep first done.
        first_outbox = self.store.outbox_ids('m1')[0]
        for oid in self.store.outbox_ids('m1')[1:]:
            self.store.mark('outbox', oid, 'ready')
        relay.CLIENT.sent.clear()
        self.store.mark('inbox', 'm1', 'pending')  # crash before the inbox done-mark
        relay.handle(self.store, self.store.next_pending())
        self.assertEqual([s[1] for s in relay.CLIENT.sent], [oid for oid in ids if oid != first_outbox]
                         if len(ids) > 1 else [])
        self.assertEqual(self.store.db.execute(
            "SELECT state FROM inbox WHERE id='m1'").fetchone()[0], 'done')

    def test_send_failure_leaves_row_ready_and_inbox_pending(self):
        self.store.ingest('c2', [self.event(text='hello')])
        class Flaky(FakeClient):
            def send(self, *a):
                raise relay.ilink.Retryable('transport down')
        relay.CLIENT = Flaky()
        with patch.object(relay.subprocess, 'run', self.turn('reply')), \
                patch.object(relay.time, 'sleep'):
            with self.assertRaises(RuntimeError):
                relay.handle(self.store, self.store.next_pending())
        self.assertEqual(self.store.db.execute(
            "SELECT state FROM inbox WHERE id='m1'").fetchone()[0], 'pending')
        self.assertEqual(self.store.db.execute(
            "SELECT state FROM outbox WHERE inbox='m1'").fetchone()[0], 'ready')

    def test_crash_during_send_is_terminal_unknown_and_blocks_caption(self):
        # Media file + caption staged; the file send crashes after the 'sending'
        # mark (process death before ack). Boot sweep: terminal unknown; the
        # caption never releases; a restart never blind-resends the file.
        self.store.ingest('c2', [self.event(text='https://www.instagram.com/reel/abc123/')])
        with patch.object(relay.media_v1, 'retrieve',
                          return_value=('Instagram.mp4', b'video-bytes', '@poster\nCaption')):
            relay.handle(self.store, self.store.next_pending())
        self.assertEqual(len(relay.CLIENT.sent), 2)
        oid_file, oid_caption = self.store.outbox_ids('m1')
        self.store.mark('outbox', oid_file, 'sending')  # crashed mid-send
        self.store.mark('outbox', oid_caption, 'ready')
        self.store.mark('inbox', 'm1', 'pending')
        relay.CLIENT.sent.clear()
        with patch.object(relay.subprocess, 'run', side_effect=AssertionError('no re-run')):
            relay.handle(self.store, self.store.next_pending())
        states = dict(self.store.db.execute(
            "SELECT id,state FROM outbox WHERE inbox='m1'").fetchall())
        self.assertEqual(states[oid_file], 'unknown')
        self.assertEqual(states[oid_caption], 'ready')  # never released
        self.assertEqual(relay.CLIENT.sent, [])  # nothing blind-resent
        self.assertEqual(self.store.db.execute(
            "SELECT state FROM inbox WHERE id='m1'").fetchone()[0], 'done')

    def test_boot_sweep_terminals_in_flight_sends(self):
        self.store.stage('m9', 'ctx', [('text', 'half-sent', None, None)])
        self.store.mark('outbox', 'm9:1', 'sending')
        self.store.sweep_sending()
        self.assertEqual(self.store.db.execute(
            "SELECT state FROM outbox WHERE id='m9:1'").fetchone()[0], 'unknown')

    def test_uncertain_send_stops_chain_without_caption(self):
        self.store.ingest('c2', [self.event(text='https://www.instagram.com/reel/abc123/')])
        with patch.object(relay.media_v1, 'retrieve',
                          return_value=('Instagram.mp4', b'video-bytes', '@poster\nCaption')):
            class Ambiguous(FakeClient):
                def send(self, *a, **k):
                    raise relay.ilink.Uncertain('response too large')
            relay.CLIENT = Ambiguous()
            with patch.object(relay.time, 'sleep'), patch.object(relay.subprocess, 'run',
                                                                side_effect=AssertionError('no re-run')):
                relay.handle(self.store, self.store.next_pending())
        states = dict(self.store.db.execute(
            "SELECT id,state FROM outbox WHERE inbox='m1'").fetchall())
        self.assertEqual(list(states.values()), ['unknown', 'ready'])  # caption held
        self.assertEqual(self.store.db.execute(
            "SELECT state FROM inbox WHERE id='m1'").fetchone()[0], 'done')

    def test_stage_is_atomic(self):
        replies = [('text', 'one', None, None), ('text', 'two', None, None)]
        real_commit = self.store.db.execute
        calls = []
        import sqlite3 as sq3
        class Guarded:
            def __init__(self, inner):
                self.inner = inner
            def execute(self, sql, *a):
                calls.append(sql)
                return self.inner.execute(sql, *a)
            def __getattr__(self, name):
                return getattr(self.inner, name)
        with patch.object(relay, 'sqlite3') as fake_mod:
            fake_mod.Row = sq3.Row
            fake_mod.connect = lambda *a, **k: Guarded(sq3.connect(*a, **k))
            store = relay.Store(Path(relay.STATE) / 'atomic.sqlite')
            store.stage('m5', 'ctx', replies)
        self.assertEqual(calls[0], 'BEGIN IMMEDIATE')
        self.assertEqual(calls[-1], 'COMMIT')
        self.assertEqual(len(store.outbox_ids('m5')), 2)

    def test_rebuild_skipped_when_outbox_exists(self):
        self.store.ingest('c2', [self.event(text='hello')])
        self.store.stage('m1', 'ctx', [('text', 'staged reply', None, None)])
        row = self.store.next_pending()
        with patch.object(relay.subprocess, 'run', side_effect=AssertionError('turn must not rerun')):
            relay.handle(self.store, row)
        self.assertEqual(relay.CLIENT.sent[0][2], 'staged reply')


class TestCommands(Base):
    def test_plain_text_is_not_a_command(self):
        self.assertIsNone(relay.command_reply(self.store, 'hello there'))
        self.assertIsNone(relay.command_reply(self.store, ''))

    def test_remind_in_relative_time(self):
        reply = relay.command_reply(self.store, '/remind in 30m check the oven')
        self.assertIn('Reminder set for', reply[0][1])
        row = self.store.db.execute('SELECT due,repeat,text,state FROM reminders').fetchone()
        self.assertEqual(row['repeat'], 'once')
        self.assertEqual(row['state'], 'active')
        self.assertGreater(row['due'], time.time() + 29 * 60)
        self.assertEqual(row['text'], 'check the oven')

    def test_remind_daily_recurring(self):
        reply = relay.command_reply(self.store, '/remind daily 9:00 take meds')
        self.assertIn('Daily reminder set for 09:00', reply[0][1])
        row = self.store.db.execute('SELECT due,repeat FROM reminders').fetchone()
        self.assertEqual(row['repeat'], 'daily')
        self.assertGreater(row['due'], time.time())

    def test_remind_tomorrow_never_fires_today(self):
        relay.command_reply(self.store, '/remind tomorrow 9:30 call back')
        due = self.store.db.execute('SELECT due FROM reminders').fetchone()[0]
        self.assertGreater(due, time.time() + 12 * 3600)  # strictly tomorrow-ish

    def test_remind_bad_usage(self):
        reply = relay.command_reply(self.store, '/remind sometime maybe')
        self.assertIn('Usage', reply[0][1])
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM reminders').fetchone()[0], 0)

    def test_fire_reminders_delivers_once_and_daily_rearms(self):
        past = int(time.time()) - 60
        self.store.db.execute("INSERT INTO reminders VALUES('r1',?,,'once','active')".replace(',,', ", 'feed cat',"),
                              (past,))
        self.store.db.execute("INSERT INTO reminders VALUES('r2',?,'stretch','daily','active')", (past,))
        relay.fire_reminders(self.store)
        states = dict(self.store.db.execute('SELECT id,state FROM reminders').fetchall())
        self.assertEqual(states['r1'], 'sent')
        self.assertEqual(states['r2'], 'active')  # daily stays active
        due2 = self.store.db.execute("SELECT due FROM reminders WHERE id='r2'").fetchone()[0]
        self.assertGreater(due2, time.time() + 12 * 3600)

    def test_proactive_rows_deliver_to_owner(self):
        # No inbound message yet: rows stay ready, nothing sends.
        self.store.stage_sys([('text', 'Reminder: stretch')])
        relay.deliver_sys(self.store)
        self.assertEqual(relay.CLIENT.sent, [])
        # After a real inbound message, its opaque context token is used.
        self.store.ingest('c2', [self.event(text='hello')])
        self.store.stage_sys([('text', 'Reminder: stretch')])
        relay.deliver_sys(self.store)
        sent = relay.CLIENT.sent
        # Both queued items deliver now (the early one waited for a context).
        self.assertEqual(len(sent), 2)
        self.assertEqual({s[0] for s in sent}, {'ctx-token'})
        self.assertIn('Reminder: stretch', sent[-1][2])
        # Second pass: nothing re-sends.
        relay.deliver_sys(self.store)
        self.assertEqual(len(relay.CLIENT.sent), 2)

    def test_send_file_roundtrip_and_guards(self):
        pdf = Path(self.tmp.name) / 'doc.pdf'
        pdf.write_bytes(b'%PDF-fake')
        reply = relay.command_reply(self.store, f'/send {pdf}')
        self.assertEqual(reply[0][0], 'media')
        self.assertEqual(reply[0][2], 'doc.pdf')
        self.assertEqual(reply[0][3], b'%PDF-fake')
        missing = relay.command_reply(self.store, '/send /nonexistent/file.pdf')
        self.assertIn('No file at', missing[0][1])
        blocked = relay.command_reply(self.store, f'/send {Path(self.tmp.name)}')
        self.assertIn('No file at', blocked[0][1])  # directories are not files
        exe = Path(self.tmp.name) / 'evil.exe'
        exe.write_bytes(b'x')
        self.assertIn('Unsupported type', relay.command_reply(self.store, f'/send {exe}')[0][1])

    def test_spawn_bg_runs_detached_and_reports(self):
        class Proc:
            pid = 987654
        with patch.object(relay.subprocess, 'Popen', return_value=Proc()) as popen:
            reply = relay.command_reply(self.store, '/bg count the stars')
        self.assertIn("I'll message you", reply[0][1])
        popen.assert_called_once()
        args = popen.call_args[0][0]
        self.assertIn('--session-id', args)
        self.assertNotIn('-r', args)
        row = self.store.db.execute('SELECT pid,state FROM jobs').fetchone()
        self.assertEqual(row['state'], 'running')
        # A real conversation must exist before proactive sends have a context.
        self.store.ingest('c2', [self.event(text='hi')])
        # Job process gone, output file present -> proactive report.
        out = relay.STATE / 'jobs'
        (out / f"{self.store.db.execute('SELECT id FROM jobs').fetchone()[0]}.txt").write_text('42 stars')
        relay.poll_jobs(self.store)
        state = self.store.db.execute('SELECT state FROM jobs').fetchone()[0]
        self.assertEqual(state, 'done')
        relay.deliver_sys(self.store)
        sent = relay.CLIENT.sent[-1][2]
        self.assertIn('Background job finished', sent)
        self.assertIn('42 stars', sent)

    def test_bg_limit_two(self):
        class Proc:
            pid = 1
        with patch.object(relay.subprocess, 'Popen', return_value=Proc()):
            relay.command_reply(self.store, '/bg one')
            relay.command_reply(self.store, '/bg two')
            reply = relay.command_reply(self.store, '/bg three')
        self.assertIn('Two background jobs', reply[0][1])

    def test_push_packs_sends_unpins(self):
        sid = str(uuid.uuid4())
        self.store.set('session', sid)
        self.store.set('session_started', '1')
        calls = []
        def fake_run(args, **kwargs):
            calls.append(args)
            if 'pack' in args:
                Path(args[4]).write_bytes(b'tar')  # omp session pack SID tarpath
            class Done:
                returncode = 0
                stdout = b'{"held": []}'
                stderr = b''
            return Done()
        with patch.object(relay, 'PUSH_HOSTS', ('gpu-host',)), \
             patch.object(relay.subprocess, 'run', side_effect=fake_run):
            reply = relay.command_reply(self.store, '/push gpu-host')
        self.assertIn(f'Pushed to gpu-host', reply[0][1])
        self.assertIn(f'omp --resume {sid}', reply[0][1])
        self.assertTrue(any('pack' in c for c in calls))  # omp session pack SID tar
        scps = [c for c in calls if c[0] == 'scp']
        self.assertEqual(len(scps), 1)
        self.assertIn('gpu-host:/tmp/session-', scps[0][5])
        sshs = [c for c in calls if c[0] == 'ssh']
        self.assertEqual(len(sshs), 1)
        self.assertIn('gpu-host', sshs[0])  # host position after -o flags
        self.assertIn('unpack', sshs[0][-1])  # unpack lives in the bash -lc string
        self.assertEqual(self.store.get('pushed'), 'gpu-host')

    def test_push_requires_existing_conversation(self):
        with patch.object(relay, 'PUSH_HOSTS', ('gpu-host',)):
            reply = relay.command_reply(self.store, '/push')
        self.assertIn('No conversation to push', reply[0][1])

    def test_push_rejects_unknown_host(self):
        self.store.set('session', str(uuid.uuid4()))
        self.store.set('session_started', '1')
        reply = relay.command_reply(self.store, '/push venus')
        self.assertIn('Push target must be one of', reply[0][1])

    def test_tab_requires_existing_conversation(self):
        self.assertEqual(relay.command_reply(self.store, '/tab')[0][1],
                         'No conversation to open yet — send a message first.')
        sid = str(uuid.uuid4())
        self.store.set('session', sid)
        self.store.set('session_started', '1')
        calls = []
        with patch.object(relay.subprocess, 'run',
                          lambda args, **k: calls.append(args) or type('D', (), {
                              'returncode': 0, 'stdout': b'{}', 'stderr': b''})()), \
             patch.object(relay, 'session_bridge',
                          return_value=(Path('/ipc/pane.sock'), {'sid': sid, 'instance': 'i'})):
            reply = relay.command_reply(self.store, '/tab')
        self.assertIn('Opened in a Tern tab on Somnambulist', reply[0][1])
        tab = [c for c in calls if c[0] == 'tern'][0]
        self.assertIn('new', tab)
        self.assertIn('tab', tab)
        self.assertIn('--session-id', tab)  # opens-or-starts the live session
        self.assertIn(sid, tab)

    def _bridge_hit(self, sid):
        return (Path('/ipc/pane.sock'),
                {'sid': sid, 'instance': 'inst-1', 'model': 'openai-codex/gpt-6.3-astra',
                 'cwd': str(relay.TURN_CWD), 'auth': True})

    def test_pane_turn_routes_through_bridge(self):
        sid = '11111111-1111-4111-8111-111111111111'
        self.store.set('session', sid)
        self.store.set('session_started', '1')
        self.store.set('last_turn', str(time.time()))
        self.store.ingest('c2', [self.event(text='hello pane')])
        exchanges = []
        def exchange(path, req, timeout):
            exchanges.append(req)
            return 'done', 'pane reply'
        with patch.object(relay, 'session_bridge', return_value=self._bridge_hit(sid)), \
             patch.object(relay, '_pane_exchange', side_effect=exchange), \
             patch.object(relay.subprocess, 'run',
                          side_effect=AssertionError('headless must not run')):
            relay.handle(self.store, self.store.next_pending())
        self.assertEqual(relay.CLIENT.sent[0][2], 'pane reply')
        self.assertEqual(exchanges[0]['sid'], sid)
        self.assertTrue(exchanges[0]['text'].startswith('WeChat owner:\n'))

    def test_pane_refusal_falls_back_headless(self):
        sid = '11111111-1111-4111-8111-111111111111'
        self.store.set('session', sid)
        self.store.set('session_started', '1')
        self.store.set('last_turn', str(time.time()))
        with patch.object(relay, 'session_bridge', return_value=self._bridge_hit(sid)), \
             patch.object(relay, '_pane_exchange', return_value=('refused', None)), \
             patch.object(relay.subprocess, 'run', self.turn('headless reply')):
            reply = relay.turn(self.store, 'hello pane')
        self.assertEqual(reply, 'headless reply')  # refusal = nothing submitted

    def test_pane_unknown_status_is_terminal_no_headless(self):
        sid = '11111111-1111-4111-8111-111111111111'
        self.store.set('session', sid)
        self.store.set('session_started', '1')
        self.store.set('last_turn', str(time.time()))
        self.store.ingest('c2', [self.event(text='hello pane')])
        with patch.object(relay, 'session_bridge', return_value=self._bridge_hit(sid)), \
             patch.object(relay, '_pane_exchange', return_value=('unknown', None)), \
             patch.object(relay.subprocess, 'run',
                          side_effect=AssertionError('headless must not re-run')):
            relay.handle(self.store, self.store.next_pending())
        sent = relay.CLIENT.sent[0][2]
        self.assertIn('outcome is unknown', sent)
        self.assertIn('Check the tab', sent)

    def test_pane_socket_drop_is_terminal_no_headless(self):
        sid = '11111111-1111-4111-8111-111111111111'
        self.store.set('session', sid)
        self.store.set('session_started', '1')
        self.store.set('last_turn', str(time.time()))
        self.store.ingest('c2', [self.event(text='hello pane')])
        with patch.object(relay, 'session_bridge', return_value=self._bridge_hit(sid)), \
             patch.object(relay, '_pane_exchange', return_value=('unknown', None)), \
             patch.object(relay.subprocess, 'run',
                          side_effect=AssertionError('headless must not re-run')):
            relay.handle(self.store, self.store.next_pending())
        self.assertIn('outcome is unknown', relay.CLIENT.sent[0][2])

    def test_tab_reports_once_bridge_is_up(self):
        sid = str(uuid.uuid4())
        self.store.set('session', sid)
        self.store.set('session_started', '1')
        calls = []
        with patch.object(relay.subprocess, 'run',
                          lambda args, **k: calls.append(args) or type('D', (), {
                              'returncode': 0, 'stdout': b'{}', 'stderr': b''})()), \
             patch.object(relay, 'session_bridge', side_effect=[None, ('p', {'sid': sid})]):
            reply = relay.command_reply(self.store, '/tab')
        self.assertIn('Opened in a Tern tab on Somnambulist', reply[0][1])
        tern = [c for c in calls if c[0] == 'tern'][0]
        self.assertIn('--mode', tern)
        self.assertIn('rpc', tern)
        self.assertIn('--trusted-extension', tern)
        self.assertIn(str(relay.ROOT / 'bridge.ts'), tern)
        self.assertIn(sid, tern)

    def test_tab_bridge_never_comes_up(self):
        sid = str(uuid.uuid4())
        self.store.set('session', sid)
        self.store.set('session_started', '1')
        with patch.object(relay.subprocess, 'run',
                          lambda args, **k: type('D', (), {
                              'returncode': 0, 'stdout': b'{}', 'stderr': b''})()), \
             patch.object(relay, 'session_bridge', return_value=None), \
             patch.object(relay.time, 'monotonic', side_effect=[0, 0] + [100] * 100), \
             patch.object(relay.time, 'sleep'):
            reply = relay.command_reply(self.store, '/tab')
        self.assertIn('bridge never came up', reply[0][1])

    def test_turn_rotates_when_lease_held_even_without_push(self):
        sid = str(uuid.uuid4())
        self.store.set('session', sid)
        self.store.set('session_started', '1')
        self.store.set('last_turn', str(time.time()))
        lease = ['omp', 'session', 'lease']
        def runner(args, capture_output=None, timeout=None):
            class Done:
                def __init__(self):
                    self.returncode = 0
                    self.stdout = (b'{"held": ["%s"]}' % sid.encode()) if list(args[:3]) == lease else b'fresh reply'
                    self.stderr = b''
            return Done()
        with patch.object(relay.subprocess, 'run', runner):
            reply = relay.turn(self.store, 'hello again')
        self.assertEqual(reply, 'fresh reply')
        self.assertNotEqual(self.store.get('session'), sid)

    def test_turn_rotates_when_pushed_session_held(self):
        sid = str(uuid.uuid4())
        self.store.set('session', sid)
        self.store.set('session_started', '1')
        self.store.set('pushed', 'gpu-host')
        self.store.set('last_turn', str(time.time()))  # otherwise idle-rotate fires first
        def fake_run(args, capture_output, timeout):
            class Done:
                returncode = 0
                stdout = b'hi from fresh'
                stderr = b''
            return Done()
        lease = ['omp', 'session', 'lease']
        def runner(args, capture_output=None, timeout=None):
            class Done:
                def __init__(self):
                    self.returncode = 0
                    self.stdout = (b'{"held": ["%s"]}' % sid.encode()) if list(args[:3]) == lease else b'fresh reply'
                    self.stderr = b''
            return Done()
        with patch.object(relay.subprocess, 'run', runner):
            reply = relay.turn(self.store, 'hello again')
        self.assertEqual(reply, 'fresh reply')
        self.assertNotEqual(self.store.get('session'), sid)  # rotated away
        self.assertEqual(self.store.get('pushed'), '')


if __name__ == '__main__':
    unittest.main()
