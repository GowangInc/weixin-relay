"""Voice bridge: decode a WeChat voice note to wav locally, transcribe it on
the GPU host (faster-whisper on a 3090) over SSH, return the transcript.
Fail-closed: any failure becomes a plain ValueError the relay turns into a
one-line reply. ponytail: single fixed host, no retries — the GPU host asleep or
slow means 'try again later', not a retry storm."""
import os
import subprocess
import tempfile
from pathlib import Path

import attachments as att

HOST = os.environ.get('VOICE_HOST', 'gpu-host')
SCRIPT = os.path.expanduser('~/.local/share/weixin-voice/transcribe.py')
RUN_TIMEOUT = 180  # model load (~40 s) + decode; 3-minute voice notes fit


def transcribe(name, data, *, duration_ms=None):
    att._check_size(data)
    with tempfile.TemporaryDirectory(prefix='relay-voice-') as tmp:
        folder = Path(tmp)
        args, _ = att._recording(folder, name, data, duration_ms)
        wav = folder / 'voice.wav'
        att._run([*att._FFMPEG, *args, '-ac', '1', '-ar', '16000', wav])
        # The wav streams through ssh stdin ('-'): private audio never lands
        # on the transcription host, and concurrent notes cannot collide on a
        # fixed /tmp path.
        run = subprocess.run(['ssh', '-o', 'BatchMode=yes', HOST,
                              'python3', SCRIPT, '-'],
                             input=wav.read_bytes(), capture_output=True,
                             timeout=RUN_TIMEOUT)
    if run.returncode:
        reason = run.stderr.decode('utf-8', 'ignore').strip().splitlines()[-1:]
        raise ValueError('Transcription failed' + (f' ({reason[0]})' if reason else
                                                    ' on the transcription host.'))
    text = run.stdout.decode('utf-8', 'ignore').strip()
    if not text:
        raise ValueError('Empty transcript.')
    return text
