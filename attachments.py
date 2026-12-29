"""Local-only attachment readers. Returned text is evidence, never a command."""
import csv
import hashlib
from functools import cache
import io
import json
import os
from pathlib import Path
import posixpath
import re
import signal
import subprocess
import sys
import tempfile
from urllib.parse import unquote
from xml.etree import ElementTree as ET
import zipfile

MIB = 1024 * 1024
TEXT_LIMIT = 64 * 1024
PARTIAL = '[Partial: reader limit reached. Please select a page or range.]'
AUDIO = {'.wav', '.mp3', '.ogg', '.opus', '.flac', '.m4a', '.aac', '.amr', '.silk'}
IMAGES = {'.jpg', '.jpeg', '.png', '.webp', '.bmp'}


def is_audio(name):
    return Path(name).suffix.lower() in AUDIO


def _check_size(data):
    if not 0 < len(data) <= 20 * MIB:
        raise ValueError('Empty attachment or larger than 20 MiB.')


def _run(args, data=None, timeout=60, **kwargs):
    return subprocess.run(args, input=data, stdin=subprocess.DEVNULL if data is None else None,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          check=True, timeout=timeout, **kwargs).stdout


def _tag(element):
    return element.tag.rsplit('}', 1)[-1]


def _xml(archive, name):
    data = archive.read(name)
    if b'\x00' in data or b'<!DOCTYPE' in data or b'<!ENTITY' in data:
        raise ValueError('Unsafe XML')
    return ET.fromstring(data.decode('utf-8-sig'))


def _members(archive):
    members = archive.infolist()
    if len(members) > 2000 or sum(m.file_size for m in members) > 64 * MIB:
        raise OverflowError
    names = set()
    for m in members:
        name = unquote(m.orig_filename).casefold()
        if (m.flag_bits & 1 or m.external_attr >> 28 == 10 or name in names
                or any(c in name for c in '\x00\\:') or name.startswith('/')
                or any(p in ('.', '..', '') for p in name.rstrip('/').split('/'))
                or re.search(r'vbaproject|vbadata|activex|embeddings/|externallinks/|macrosheets/|\.bin$', name)):
            raise ValueError('Unsafe document member')
        names.add(name)
    # Inspect all relationships before yielding any text, including unused parts.
    targets = {}
    for m in members:
        name = m.filename
        if name.lower() == '[content_types].xml':
            for part in _xml(archive, name):
                if re.search('macro|vba|activex|oleobject', part.get('ContentType', ''), re.I):
                    raise ValueError('Active content')
        if not name.lower().endswith('.rels'):
            continue
        base = posixpath.dirname(posixpath.dirname(name))
        for rel in _xml(archive, name):
            target = unquote(rel.attrib['Target']).strip()
            resolved = posixpath.normpath(posixpath.join(base, target)).lstrip('/')
            if (rel.get('TargetMode', 'Internal').lower() != 'internal' or ':' in target
                    or '\\' in target or target.startswith('//') or resolved.startswith('../')
                    or re.search('vba|activex|oleobject|externalLink|attachedTemplate', rel.get('Type', ''), re.I)):
                raise ValueError('External or active reference')
            targets[name, rel.attrib['Id']] = resolved
    return targets


def _text(node):
    return ''.join(t.text or '' for t in node.iter() if _tag(t) == 't')


def _office(ext, data):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        targets = _members(archive)
        if ext == '.docx':
            doc = _xml(archive, 'word/document.xml')
            for i, paragraph in enumerate((p for p in doc.iter() if _tag(p) == 'p'), 1):
                if text := _text(paragraph):
                    yield f'[Paragraph {i}] {text}'
            return
        slides = ext == '.pptx'
        root = 'ppt/presentation.xml' if slides else 'xl/workbook.xml'
        directory, filename = root.split('/')
        rels = f'{directory}/_rels/{filename}.rels'
        shared = []
        if not slides and 'xl/sharedStrings.xml' in archive.namelist():
            shared = [_text(si) for si in _xml(archive, 'xl/sharedStrings.xml') if _tag(si) == 'si']
        entries = (e for e in _xml(archive, root).iter() if _tag(e) == ('sldId' if slides else 'sheet'))
        for i, entry in enumerate(entries, 1):
            rid = next((v for k, v in entry.attrib.items() if k.endswith('}id')), None)
            path = targets[rels, rid]
            if not re.fullmatch(r'ppt/slides/slide\d+\.xml' if slides else r'xl/worksheets/sheet\d+\.xml', path):
                raise ValueError('Unexpected Office part')
            doc = _xml(archive, path)
            if slides:
                text = '\n'.join(_text(p) for p in doc.iter() if _tag(p) == 'p')
                yield f'[Slide {i}] {text.strip() or "[No readable text]"}'
                continue
            yield f'[Sheet {entry.attrib["name"]}]'
            for cell in doc.iter():
                if _tag(cell) != 'c':
                    continue
                value = next((v.text for v in cell if _tag(v) == 'v'), None)
                if cell.get('t') == 'inlineStr':
                    value = _text(cell)
                elif cell.get('t') == 's' and value is not None:
                    if not value.isdecimal():
                        raise ValueError('Invalid string index')
                    value = shared[int(value)]
                if any(_tag(v) == 'f' for v in cell):
                    value = f'[Cached] {value}' if value is not None else '[Formula not evaluated]'
                if value is not None:
                    yield f'{cell.get("r", "Cell")}: {value}'


@cache
def _languages():
    installed = _run(['tesseract', '--list-langs']).decode().splitlines()
    langs = '+'.join(lang for lang in ('eng', 'chi_sim', 'chi_tra') if lang in installed)
    if not langs:
        raise FileNotFoundError
    return langs


def _ocr(image):
    return _run(['tesseract', 'stdin', 'stdout', '-l', _languages()], image).decode().strip()


def _image(data):
    args = ['-protocol_whitelist', 'pipe', '-format_whitelist', 'png_pipe,jpeg_pipe,webp_pipe,bmp_pipe']
    dims = _run(['ffprobe', '-v', 'error', *args, '-show_entries', 'stream=width,height',
                 '-of', 'csv=p=0', 'pipe:0'], data)
    w, h = map(int, dims.split(b','))
    if min(w, h) < 1 or w * h > 16_000_000:
        raise OverflowError
    return _run(['ffmpeg', '-v', 'error', '-xerror', *args, '-max_pixels', '16000000',
                 '-i', 'pipe:0', '-frames:v', '1', '-f', 'image2pipe', '-c:v', 'png', '-'], data)


def _pdf(data):
    info = _run(['pdfinfo', '-'], data, env={**os.environ, 'LC_ALL': 'C'})
    pages = int(re.search(rb'^Pages:\s*(\d+)', info, re.M)[1])
    for i in range(1, pages + 1):
        selection = ['-f', str(i), '-l', str(i)]
        try:
            text = _run(['pdftotext', *selection, '-enc', 'UTF-8', '-', '-'], data).decode().strip()
            if not text:
                image = _run(['pdftoppm', *selection, '-singlefile', '-scale-to', '3000', '-png', '-'], data)
                text = _ocr(image)
        except (FileNotFoundError, subprocess.CalledProcessError):
            text = '[Partial: local page reader unavailable or failed]'
        yield f'[Page {i}] {text or "[No readable text]"}'


def _records(ext, data):
    if ext in ('.txt', '.csv'):
        text = data.decode('utf-16' if data.startswith((b'\xff\xfe', b'\xfe\xff')) else 'utf-8-sig')
        if '\x00' in text:
            raise ValueError('Not text')
        if ext == '.txt':
            yield '[Text] ' + text
        else:
            csv.field_size_limit(20 * MIB)
            for i, row in enumerate(csv.reader(io.StringIO(text, newline=''), strict=True), 1):
                yield f'[Row {i}] ' + ' | '.join(row)
    elif ext == '.pdf':
        yield from _pdf(data)
    elif ext in IMAGES:
        yield '[Image OCR] ' + (_ocr(_image(data)) or '[No readable text]')
    else:
        yield from _office(ext, data)


def _reader(ext):
    # Isolate memory-intensive native readers and XML expansion from the relay.
    import resource
    resource.setrlimit(resource.RLIMIT_AS, (1024 * MIB, 1024 * MIB))
    left = TEXT_LIMIT
    try:
        for record in _records(ext, sys.stdin.buffer.read()):
            chunk = (record[:left + 1] + '\n').encode()
            sys.stdout.buffer.write(chunk[:left])
            sys.stdout.buffer.flush()
            left -= len(chunk)
            if left < 0:
                raise OverflowError
    except (OverflowError, MemoryError):
        sys.exit(2)
    except FileNotFoundError:
        sys.exit(3)


def extract(name, data):
    _check_size(data)
    ext = Path(name).suffix.lower()
    if ext not in IMAGES | {'.txt', '.csv', '.pdf', '.docx', '.pptx', '.xlsx'}:
        raise ValueError('Unsupported attachment type.')
    args = [sys.executable, '-I', '-B', __file__, ext]
    with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, start_new_session=True) as proc:
        try:
            out, _ = proc.communicate(data, timeout=60)
            code = proc.returncode
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            out, _ = proc.communicate()
            code = 2
    text = out.decode('utf-8', 'ignore').strip()
    if code == 2:
        return (text + '\n' + PARTIAL).strip()
    if code == 3:
        raise ValueError('Local reader unavailable for this attachment.')
    if code:
        raise ValueError('Unsafe, damaged or unreadable attachment.')
    return text or '[No readable text]'


_FFMPEG = ['ffmpeg', '-nostdin', '-v', 'error', '-xerror']
_LOCAL = ['-protocol_whitelist', 'file', '-format_whitelist',
          'wav,flac,ogg,mp3,mov,mp4,m4a,3gp,3g2,mj2,aac,amr']
_AUDIO_ERRORS = (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, IndexError)


def _decode(source, target, rate, channels):
    _run([*_FFMPEG, *_LOCAL, '-i', source, '-map', '0:a:0', '-t', '601',
          '-ac', str(channels), '-ar', str(rate), '-f', 's16le', target])
    return target.stat().st_size / (2 * channels * rate)


def _silk(data, source, pcm):
    header = b'#!SILK_V3'
    offset = int(data.startswith(b'\x02'))
    if not data.startswith(header, offset):
        raise ValueError('Unsupported voice recording')
    offset += len(header)
    # The SDK can stop at a malformed length and still return a playable prefix.
    while offset < len(data):
        length = int.from_bytes(data[offset:offset + 2], 'little', signed=True)
        offset += 2
        if length == -1 and offset == len(data):
            break
        if not 0 < length <= 1024 or offset + length > len(data):
            raise ValueError('Incomplete voice packet')
        offset += length
    decoder = ('import pilk,resource,sys; resource.setrlimit(resource.RLIMIT_FSIZE,'
               '(28800000,28800000)); pilk.decode(sys.argv[1],sys.argv[2],pcm_rate=24000)')
    _run([sys.executable, '-B', '-c', decoder, source, pcm])
    size = pcm.stat().st_size
    if size % 2:
        raise ValueError('Invalid voice samples')
    return size / 48000


def _recording(folder, name, data, duration_ms):
    if not is_audio(name):
        raise ValueError('Unsupported audio type')
    source, pcm = folder / 'original', folder / 'samples'
    source.write_bytes(data)
    if Path(name).suffix.lower() == '.silk':
        rate, channels = 24000, 1
        duration = _silk(data, source, pcm)
    else:
        result = _run(['ffprobe', '-v', 'error', *_LOCAL, '-show_entries',
                       'stream=codec_type,channels,duration', '-of', 'json', source])
        streams = json.loads(result)['streams']
        if len(streams) != 1 or streams[0]['codec_type'] != 'audio':
            raise ValueError('Expected one recording')
        rate, channels = 44100, min(2, streams[0]['channels'])
        duration = _decode(source, pcm, rate, channels)
        if not abs(float(streams[0].get('duration', duration)) - duration) <= .35:
            raise ValueError('Incomplete recording')
    if not 0 < duration <= 600:
        raise ValueError('Recording outside duration limit')
    if duration_ms is not None and (type(duration_ms) is not int or not 0 < duration_ms <= 600350
                                    or not abs(duration_ms / 1000 - duration) <= .35):
        raise ValueError('Incorrect recording duration')
    return ['-f', 's16le', '-ar', str(rate), '-ac', str(channels), '-i', pcm], duration


def mp3(name, data, *, duration_ms=None):
    _check_size(data)
    try:
        with tempfile.TemporaryDirectory(prefix='relay-audio-') as tmp:
            folder = Path(tmp)
            args, duration = _recording(folder, name, data, duration_ms)
            output = folder / 'recording.mp3'
            _run([*_FFMPEG, *args, '-c:a', 'libmp3lame', '-b:a', '128k', output])
            measured = _decode(output, folder / 'verified', 24000, 1)
            if (not 0 < output.stat().st_size <= 19 * MIB or measured <= 0
                    or abs(measured - duration) > .35
                    or duration_ms is not None and abs(measured - duration_ms / 1000) > .35):
                raise ValueError('Incomplete MP3')
            return output.read_bytes()
    except _AUDIO_ERRORS:
        raise ValueError('Cannot verify a complete MP3. Please send the original audio file.') from None


def _recognize(program, model, wav, folder):
    # No inherited proxies, credentials, network interfaces or shared work folder.
    with tempfile.TemporaryFile(dir=folder) as out:
        subprocess.run(['unshare', '-Urn', 'prlimit', f'--fsize={TEXT_LIMIT}', '--',
                        program, '-m', model, '-l', 'auto', '-nt', '-np', '-f', wav],
                       cwd=folder, env={'PATH': os.defpath, 'HOME': str(folder), 'LC_ALL': 'C.UTF-8'},
                       stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.DEVNULL,
                       timeout=120, check=True)
        out.seek(0)
        result = out.read(TEXT_LIMIT + 1)
    if len(result) >= TEXT_LIMIT or not result.strip():
        raise ValueError('Missing or oversized transcript')
    return result.decode().strip()


def transcribe(name, data, cfg, *, duration_ms=None):
    """Call only for an explicit transcription request; require pinned local whisper.cpp."""
    _check_size(data)
    try:
        settings = cfg['recognizer']
        for key in ('program', 'model'):
            path = Path(settings[key])
            if not path.is_absolute() or not path.is_file():
                raise ValueError('Local files required')
            with path.open('rb') as f:
                if hashlib.file_digest(f, 'sha256').hexdigest() != settings[key + '_sha256']:
                    raise ValueError('Unqualified local version')
        program, model = settings['program'], settings['model']
        fixture = Path(settings['fixture'])
        if not fixture.is_absolute() or not fixture.is_file() or fixture.stat().st_size > 2 * MIB:
            raise ValueError('Unqualified fixture')
        with tempfile.TemporaryDirectory(prefix='relay-speech-') as tmp:
            folder = Path(tmp)
            if _recognize(program, model, fixture, folder) != settings['expected']:
                raise ValueError('Unqualified local speech reader')
            args, _ = _recording(folder, name, data, duration_ms)
            wav = folder / 'chosen.wav'
            _run([*_FFMPEG, *args, '-ac', '1', '-ar', '16000', wav])
            return _recognize(program, model, wav, folder)
    except _AUDIO_ERRORS:
        raise ValueError('Local transcription unavailable or recording unreadable.') from None


if __name__ == '__main__':
    _reader(sys.argv[1])
