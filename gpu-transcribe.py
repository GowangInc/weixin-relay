"""GPU voice bridge: faster-whisper on the 3090, driven over SSH by the
WeChat relay. Reads a wav from stdin ('-') or a path, prints the
transcript to stdout. Fails nonzero with a short stderr reason when the audio
is unusable. Stdin mode leaves no private audio on this host."""
import io
import os
import sys

# The model is cached locally; never touch the hub or any inherited proxy.
os.environ['HF_HUB_OFFLINE'] = '1'
os.environ['TRANSFORMERS_OFFLINE'] = '1'
for key in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'http_proxy', 'https_proxy', 'all_proxy',
            'NO_PROXY', 'no_proxy'):
    os.environ.pop(key, None)

from faster_whisper import WhisperModel

LIMIT = 16 * 1024  # chars; a voice note is never a document
# Pin the exact cached snapshot: offline mode cannot resolve the 'main' tag.
REPO = os.path.expanduser(
    '~/.cache/huggingface/hub/models--dropbox-dash--faster-whisper-large-v3-turbo/snapshots')


def main(source):
    snapshots = sorted(os.listdir(REPO))
    if not snapshots:
        raise ValueError('large-v3-turbo is not cached on this host')
    model = WhisperModel(os.path.join(REPO, snapshots[-1]), device='cuda', compute_type='float16')
    # '-' reads the wav from stdin: no private audio is ever written to disk.
    audio = io.BytesIO(sys.stdin.buffer.read()) if source == '-' else source
    segments, _ = model.transcribe(audio, vad_filter=True)
    text = ' '.join(s.text.strip() for s in segments).strip()
    if not text:
        raise ValueError('empty transcript (silence or unrecognizable audio)')
    if len(text) >= LIMIT:
        raise ValueError('transcript exceeds the size limit')
    print(text)


if __name__ == '__main__':
    try:
        main(sys.argv[1])
    except Exception as error:
        print(f'transcribe failed: {error}', file=sys.stderr)
        sys.exit(1)
