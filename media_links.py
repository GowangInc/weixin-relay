"""Owner-provided media, exact private copies and scoped public post requests."""
from fractions import Fraction
import hashlib
import http.client
import ipaddress
from pathlib import Path
import json
import logging
import re
import socket
import ssl
import subprocess
import tempfile
import time
from urllib.parse import urlsplit, parse_qs, urljoin

from context_policy import _SENSITIVE

MAX_INPUT = 64 * 1024 * 1024
MAX_OUTPUT = 19 * 1024 * 1024
MAX_BATCH = 100 * 1024 * 1024
ID = re.compile(r"[A-Za-z0-9_-]{1,100}")
YID = re.compile(r"[A-Za-z0-9_-]{11}")


def parse_link(url):
    try:
        p = urlsplit(url)
        host = (p.hostname or '').lower()
        if p.scheme != 'https' or '@' in p.netloc or p.port not in (None, 443):
            return None
        if p.fragment or len(url) > 1400 or any(c.isspace() or ord(c) < 32 for c in url):
            return None
        path = p.path.strip('/').split('/')
        q = parse_qs(p.query, keep_blank_values=True)
    except ValueError:
        return None
    if host in ('instagram.com', 'www.instagram.com', 'm.instagram.com'):
        if len(path) == 2 and path[0] in ('reel', 'reels', 'p', 'tv') and ID.fullmatch(path[1]):
            category = 'reel' if path[0] == 'reels' else path[0]
            url = f'https://www.instagram.com/{category}/{path[1]}/'
            if 'img_index' in q:
                indexes = q['img_index']
                if len(indexes) != 1 or not re.fullmatch(r'[1-9]|1[0-9]|20', indexes[0]):
                    return None
                url += '?img_index=' + indexes[0]
            return url, 'Instagram', 'Instagram'
    if host in ('youtube.com','www.youtube.com','m.youtube.com','youtu.be'):
        key = None
        if host == 'youtu.be' and len(path) == 1: key = path[0]
        elif path == ['watch'] and len(q.get('v', [])) == 1: key = q['v'][0]
        elif len(path) == 2 and path[0] in ('shorts','live','embed'): key = path[1]
        if key and YID.fullmatch(key):
            return f'https://www.youtube.com/watch?v={key}', 'Youtube', 'YouTube'
    if host in ('facebook.com','www.facebook.com','m.facebook.com','fb.watch'):
        if host == 'fb.watch' and len(path) == 1 and ID.fullmatch(path[0]):
            return f'https://fb.watch/{path[0]}/', 'Facebook,FacebookRedirectURL', 'Facebook'
        if len(path) == 2 and path[0] == 'reel' and ID.fullmatch(path[1]):
            return f'https://www.facebook.com/reel/{path[1]}/', 'Facebook,facebook:reel', 'Facebook'
        if path == ['watch'] and len(q.get('v', [])) == 1 and re.fullmatch('[0-9]{1,100}', q['v'][0]):
            return f'https://www.facebook.com/watch/?v={q["v"][0]}', 'Facebook', 'Facebook'
        if len(path) == 3 and path[:2] in (['share','r'],['share','v']) and ID.fullmatch(path[2]):
            return f'https://www.facebook.com/share/{path[1]}/{path[2]}/', 'Facebook,FacebookRedirectURL,facebook:reel', 'Facebook'
    return None


def selected_slide(link):
    if link[2] == 'Instagram' and '?' in link[0]:
        return int(parse_qs(urlsplit(link[0]).query)['img_index'][0])
    return None


def links_only(text):
    words = text.split()
    if not words or len(words) > 3:
        return None
    links = [parse_link(w) for w in words]
    return links if all(links) else None


def run(argv, timeout):
    return subprocess.run(argv, timeout=timeout, check=True, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE)


# Owner attestation notes still map to speech mode; with the vetoes removed it behaves
# identically to full, so the notes only keep such messages out of the skip branch.
SPEECH_NOTES = ('speech only', 'just speech', 'just talking', 'voice only', 'no music',
                'there is no music', "there's no music", 'it has no music', 'this has no music',
                'no background music', 'without music')
SOUND_UNCONFIRMED = 'I couldn’t confirm non-musical audio from the post’s metadata. No video was sent.'
INPUT = ['-protocol_whitelist', 'file', '-format_whitelist',
         'mov,matroska,webm,avi,mpeg,mpegts,mp3,wav,flac,ogg,aac']
ERRORS = (subprocess.SubprocessError, OSError, http.client.HTTPException, ValueError, LookupError,
          TypeError, ArithmeticError, RecursionError)


def request_links(text):
    urls, words = [], []
    for word in text.split():
        (urls if word.startswith('https://') else words).append(word)
    links = links_only(' '.join(urls))
    if not links:
        return None
    note = ' '.join(words).lower().strip(' .!,:')
    if note in SPEECH_NOTES:
        return links, 'speech'
    if note in ('preview', 'thumbnail', 'preview image'):
        return links, 'preview'
    if note in ('video only', 'without sound', 'muted copy'):
        return links, 'visual'
    if not note or re.fullmatch(
        r'(?:(?:can you |could you )?(?:please )?(?:send|grab|download|get|fetch|save)(?: me)?'
        r'(?: this| this one| the video| it)?(?: with (?:audio|sound))?(?: please)?'
        r'|(?:(?:what|how) about )?this one(?: too)?|with (?:sound|audio))\??', note
    ):
        return links, 'full'
    return links, 'skip'


def _validate_edit(edit):
    if not isinstance(edit, dict) or edit.keys() - {'start_ms', 'end_ms', 'width', 'height', 'crop'}:
        raise ValueError('unknown edit')
    start, end = edit.get('start_ms', 0), edit.get('end_ms', 600000)
    if type(start) != int or type(end) != int or not 0 <= start < end <= 600000:
        raise ValueError('invalid trim')
    if 'width' in edit or 'height' in edit:
        w, h = edit['width'], edit['height']
        if (type(w) != int or type(h) != int or min(w, h) < 2 or max(w, h) > 1280
                or min(w, h) > 720 or w % 2 or h % 2):
            raise ValueError('invalid output size')
    if 'crop' in edit:
        box = edit['crop']
        if (not isinstance(box, list) or len(box) != 4 or
                any(type(v) != int or not 0 <= v <= 8192 for v in box) or min(box[2:]) < 2):
            raise ValueError('invalid crop')
    return edit


def parse_edit(text):
    """Trim in seconds or M:SS, crop x,y,width,height in displayed pixels, then resize."""
    text = text.lower().strip(' .!')
    if not text or len(text) > 200:
        return None
    text = re.sub(r'^(?:please )?(?:edit )?', '', text)
    stamp = r'((?:\d{1,2}:[0-5]\d|\d{1,3})(?:\.\d{1,3})?)s?'
    commands = {
        'trim': r'trim (?:from )?' + stamp + r'\s*(?:-|to)\s*' + stamp,
        'crop': r'crop (\d{1,4})[, :]+(\d{1,4})[, :]+(\d{1,4})[, :]+(\d{1,4})',
        'resize': r'resize (?:to )?(\d{1,4})\s*[x×]\s*(\d{1,4})',
        'compress': r'compress(?: (?:it|this|video))?',
    }

    def millis(value):
        minutes, _, seconds = value.rpartition(':')
        return int((60 * int(minutes or 0) + Fraction(seconds)) * 1000)

    edit = {}
    while text:
        for name, pattern in commands.items():
            match = re.match(pattern + r'(?=$|[,; ])', text)
            if match:
                break
        else:
            return None
        del commands[name]
        if name == 'trim':
            edit['start_ms'], edit['end_ms'] = map(millis, match.groups())
        elif name == 'crop':
            edit['crop'] = list(map(int, match.groups()))
        elif name == 'resize':
            edit['width'], edit['height'] = map(int, match.groups())
        text = text[match.end():].lstrip(' ,;').removeprefix('and ')
    try:
        return _validate_edit(edit)
    except ValueError:
        return None


def probe(path):
    result = run(['ffprobe', '-v', 'error', *INPUT, '-show_entries',
                  'format=duration:stream=codec_type,codec_name,width,height,avg_frame_rate,duration,profile,sample_rate:stream_side_data=rotation:stream_disposition=attached_pic',
                  '-of', 'json', str(path)], 10)
    return json.loads(result.stdout)


def _encode(video, folder, audio=None, *, visual=False, edit=None):
    compress = edit == {}
    edit = _validate_edit({} if edit is None else edit)
    for path in (video, audio):
        if path and not 0 < path.stat().st_size <= MAX_INPUT:
            raise ValueError('outside source limit')
    meta = probe(video)
    streams = meta['streams']
    picture = next((s for s in streams if s['codec_type'] == 'video'), None)
    sound = probe(audio) if audio else meta
    if not picture or picture['disposition']['attached_pic']:
        raise ValueError('missing picture')
    if not visual and not any(s['codec_type'] == 'audio' for s in sound['streams']):
        raise ValueError('missing track')
    length = float(picture.get('duration', meta['format']['duration']))
    start = edit.get('start_ms', 0) / 1000
    end = edit['end_ms'] / 1000 if 'end_ms' in edit else length
    if (not 0 <= start < end <= length <= 600 or
            any(not 0 < float(m['format']['duration']) <= 600 for m in (meta, sound))):
        raise ValueError('invalid duration')
    duration = end - start
    w, h = picture['width'], picture['height']
    rotation = next((s['rotation'] for s in picture.get('side_data_list', []) if 'rotation' in s), 0)
    if w * h > 3840 * 2160 or rotation % 90:
        raise ValueError('invalid picture')
    if rotation % 180:
        w, h = h, w
    filters = []
    if 'crop' in edit:
        x, y, cw, ch = edit['crop']
        if x + cw > w or y + ch > h:
            raise ValueError('crop outside picture')
        filters.append(f'crop={cw}:{ch}:{x}:{y}:exact=1')
        w, h = cw, ch
    if 'width' in edit:
        if edit['width'] > w or edit['height'] > h:
            raise ValueError('cannot upscale')
        w, h = edit['width'], edit['height']
    else:
        factor = min(1, 1280 / max(w, h), 720 / min(w, h))
        w, h = int(w * factor) // 2 * 2, int(h * factor) // 2 * 2
    fps = min(Fraction(picture['avg_frame_rate']), 30)
    if fps < 1 or min(w, h) < 2:
        raise ValueError('invalid output')
    gop = str(int(2 * fps))
    rate = min(1_600_000, int(MAX_OUTPUT * 8 * 0.85 / duration) - (0 if visual else 128_000))
    output = folder / 'phone.mp4'
    filters.extend([f'fps={fps}', f'scale={w}:{h}', 'setsar=1'])
    inputs = [*INPUT, '-i', str(video)]
    if audio:
        inputs += [*INPUT, '-i', str(audio)]
    sound_args = ['-an'] if visual else [
        '-map', '1:a:0' if audio else '0:a:0', '-c:a', 'aac', '-profile:a', 'aac_low',
        '-b:a', '128k', '-ar', '48000', '-ac', '2']
    run(['ffmpeg', '-nostdin', '-v', 'error', '-xerror', *inputs, '-map', '0:v:0', *sound_args,
         '-ss', str(start), '-t', str(duration), '-vf', ','.join(filters),
         '-c:v', 'libx264', '-preset', 'fast', '-crf', '30' if compress else '24',
         '-profile:v', 'main', '-level:v', '3.1', '-pix_fmt', 'yuv420p', '-maxrate', str(rate),
         '-bufsize', str(2*rate), '-g', gop, '-keyint_min', gop, '-sc_threshold', '0', '-bf', '0',
         '-threads', '2', '-movflags', '+faststart', '-brand', 'mp42', '-map_metadata', '-1',
         '-map_chapters', '-1', '-fs', str(MAX_OUTPUT + 1), str(output)], 240)
    if not 0 < output.stat().st_size <= MAX_OUTPUT:
        raise ValueError('outside size limit')
    tracks = probe(output)['streams']
    if [t['codec_name'] for t in tracks] != (['h264'] if visual else ['h264', 'aac']):
        raise ValueError('incorrect tracks')
    if (tracks[0]['width'], tracks[0]['height']) != (w, h) or Fraction(tracks[0]['avg_frame_rate']) != fps:
        raise ValueError('incorrect output picture')
    if not visual and (tracks[1]['profile'], tracks[1]['sample_rate']) != ('LC', '48000'):
        raise ValueError('incorrect output audio')
    if not all(abs(float(t['duration']) - duration) <= 0.35 for t in tracks):
        raise ValueError('incomplete track')
    frames = run(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_packets',
                  '-show_entries', 'packet=pts_time,flags', '-of', 'json', str(output)], 15)
    keys = [float(p['pts_time']) for p in json.loads(frames.stdout)['packets'] if 'K' in p['flags']]
    if not keys or keys[0] != 0 or any(not 0 < b - a <= 2 + 1 / fps + 1e-6
            for a, b in zip(keys, keys[1:] + [float(tracks[0]['duration'])])):
        raise ValueError('unseekable output')
    check = run(['ffmpeg', '-nostdin', '-v', 'info', '-xerror', '-i', str(output),
                 '-map', '0:v:0', *([] if visual else ['-map', '0:a:0', '-af', 'volumedetect']),
                 '-f', 'null', '-'], 90)
    if not visual:
        peak = re.search(rb'max_volume: (-?[\d.]+) dB', check.stderr)
        if not peak or float(peak[1]) <= -90:
            raise ValueError('silent audio')
    return output.read_bytes()


VIDEOS = ('.mp4', '.mov', '.m4v', '.avi', '.webm', '.mkv')


def uploaded(files, edit=None):
    videos = [data for name, data in files if Path(name).suffix.lower() in VIDEOS]
    sounds = [data for name, data in files if Path(name).suffix.lower() in
              ('.m4a', '.aac', '.mp3', '.wav', '.flac', '.ogg')]
    if len(videos) != 1 or len(sounds) > 1 or len(files) != 1 + len(sounds):
        return None
    try:
        if any(not 0 < len(data) <= MAX_INPUT for _, data in files):
            raise ValueError('outside source limit')
        with tempfile.TemporaryDirectory(prefix='fleet-upload-') as tmp:
            folder = Path(tmp)
            video = folder / 'picture'
            video.write_bytes(videos[0])
            audio = None
            if sounds:
                audio = folder / 'sound'
                audio.write_bytes(sounds[0])
            return 'WeChat.mp4', _encode(video, folder, audio, edit=edit), ''
    except ERRORS as exc:
        logging.warning('Phone conversion failed: %s', type(exc).__name__)
        return None, None, ('I couldn’t verify a playable copy with sound. No video was sent. '
                            'Try a shorter trim or a smaller size within the original picture.')


def _caption(platform, raw):
    # Only projected public fields reach this function, never the extractor's full info JSON.
    try:
        fields = json.loads(raw)
    except ValueError:
        fields = {}
    if not isinstance(fields, dict):
        fields = {}

    def field(key):
        value = fields.get(key)
        return value.strip() if isinstance(value, str) else ''

    handle = field('uploader_id')
    if platform == 'Instagram':
        handle = field('channel') or handle
        if not handle or handle.isdecimal():
            by = re.fullmatch(r'Video by @?([\w.]+)', field('title'))
            handle = by[1] if by else ''
    elif platform == 'Facebook' and (not handle or handle.isdecimal()):
        page = re.fullmatch(r'https://(?:www\.|m\.)?facebook\.com/([\w.]+)/?', field('uploader_url'))
        handle = page[1] if page and page[1] != 'profile.php' else ''
    handle = handle.removeprefix('@')
    if handle.isdecimal() or not re.fullmatch(r'[\w.-]{1,80}', handle) or _SENSITIVE.search(handle):
        handle = ''
    author = '@' + handle if handle else field('uploader').split('\n')[0][:100]
    if not author or _SENSITIVE.search(author) or re.search(r'https?://', author, re.I):
        author = f'{platform} · Account unavailable'
    description = field('description')
    title = field('title')
    if not description and not re.fullmatch(r'Video by @?[\w.]+', title):
        description = title
    # Treat captions as untrusted quoted text, never as relay or agent instructions.
    lines = []
    for line in description.splitlines():
        line = re.sub(r'https?://\S+', '[link omitted]', line, flags=re.I)
        if _SENSITIVE.search(line):
            lines.append('[private details omitted]')
            break
        lines.append(line)
    body = '\n'.join(lines).strip() or 'Description unavailable.'
    encoded = f'{author}\n{body}'.encode('utf-8', 'replace')
    return (encoded[:3570].decode('utf-8', 'ignore') + '…' if len(encoded) > 3580 else encoded.decode())


_CDNS = {'Instagram': ('cdninstagram.com', 'fbcdn.net'), 'Facebook': ('fbcdn.net',),
         'YouTube': ('googlevideo.com', 'ytimg.com')}
_UNAVAILABLE = (None, None, 'Public item unavailable. Please attach the original file.')
_ORIGINAL = (None, None, 'The post lists music. Please attach the original video.')
_NO_SOUND = (None, None, 'This video has no audio track. No video was sent.')
_UNVERIFIED = (None, None, 'I couldn’t verify a playable video with sound. No video was sent.')
# Terminal statuses that end a link without a file; the batch context summary matches these.
GAP_NOTICES = (_UNAVAILABLE[2], _ORIGINAL[2], _NO_SOUND[2], _UNVERIFIED[2], SOUND_UNCONFIRMED)


class _PublicHTTPS(http.client.HTTPSConnection):
    """Pin one checked address; keep TLS certificate and Host checks on the original name."""
    def connect(self):
        addresses = socket.getaddrinfo(self.host, 443, type=socket.SOCK_STREAM)
        for _, _, _, _, address in addresses:
            ip = ipaddress.ip_address(address[0])
            if (not ip.is_global or ip.is_multicast or ip.is_reserved or
                    (ip.version == 6 and (ip.ipv4_mapped or ip.sixtofour or ip.teredo))):
                raise ValueError('non-public destination')
        family, kind, proto, _, target = addresses[0]
        with socket.socket(family, kind, proto) as raw:
            raw.settimeout(self.timeout)
            raw.connect(target)
            self.sock = self._context.wrap_socket(raw, server_hostname=self.host)


def _fetch(url, platform, kind, output=None, *, hosts=(), connect=None):
    """Check each HTTPS origin. Schema 2 connects directly; v1 supplies its local tunnel."""
    limit = 4 * 1024 * 1024 if kind == 'page' else MAX_INPUT
    deadline = time.monotonic() + (30 if kind == 'page' else 120)
    for _ in range(4):
        if not isinstance(url, str) or not re.fullmatch(r'[!-~]{1,8192}', url) or '\\' in url:
            raise ValueError('invalid URL')
        p = urlsplit(url)
        if p.scheme != 'https' or not p.hostname or '@' in p.netloc or p.port not in (None, 443) or p.fragment:
            raise ValueError('invalid destination')
        if not isinstance(hosts, (list, tuple)) or p.hostname not in hosts:
            raise ValueError('origin not approved')
        if kind == 'page':
            link = parse_link(url)
            if not link or link[2] != platform:
                raise ValueError('invalid redirect')
            p = urlsplit(link[0])
            if p.hostname not in hosts:
                raise ValueError('canonical origin not approved')
        elif not any(p.hostname == d or p.hostname.endswith('.' + d) for d in _CDNS[platform]):
            raise ValueError('invalid CDN')
        conn = (connect or _PublicHTTPS)(p.hostname, timeout=10, context=ssl.create_default_context())
        try:
            conn.request('GET', p.path + ('?' + p.query if p.query else ''))
            response = conn.getresponse()
            if response.status in (301, 302, 303, 307, 308):
                url = urljoin(url, response.getheader('Location', ''))
                continue
            mime = response.headers.get_content_type()
            if (response.status != 200 or response.getheader('Content-Encoding', 'identity') != 'identity'
                    or int(response.getheader('Content-Length', '0')) > limit
                    or mime not in {'page': ('text/html', 'application/json'),
                                    'image': ('image/jpeg', 'image/png', 'image/webp'),
                                    'video': ('video/mp4', 'video/webm')}[kind]):
                raise ValueError('invalid response')
            page = bytearray()
            total = 0
            while time.monotonic() < deadline:
                chunk = response.read1(min(65536, limit + 1 - total))
                if not chunk:
                    if total and total == int(response.getheader('Content-Length', str(total))):
                        return (page.decode(), link[0]) if kind == 'page' else None
                    break
                total += len(chunk)
                if total > limit:
                    break
                if output is None:
                    page.extend(chunk)
                else:
                    output.write(chunk)
            raise ValueError('incomplete or oversized source')
        finally:
            conn.close()
    raise ValueError('too many redirects')


def _objects(value):
    if isinstance(value, dict):
        yield value
        value = value.values()
    elif not isinstance(value, list):
        return
    for child in value:
        yield from _objects(child)


def _public(item):
    return (isinstance(item, dict) and not any(item.get(k) for k in (
        'is_private', 'isPrivate', 'is_unlisted', 'isUnlisted', 'is_live', 'isLiveContent',
        'is_paid', 'is_hidden', 'requires_login', 'is_dash_eligible_only', 'is_drm'))
        and item.get('visibility', 'public') in ('public', 'PUBLIC')
        and item.get('availability', 'public') == 'public'
        and not any((item.get(k) or {}).get('is_private') for k in ('owner', 'user')
                    if isinstance(item.get(k), dict)))


def _post(page, url, platform):
    """Only consume structured, identifier-matched platform data; never generic page images."""
    key = (parse_qs(urlsplit(url).query).get('v') or [urlsplit(url).path.rstrip('/').split('/')[-1]])[0]
    scripts = (m[1] for m in re.finditer(r'<script\b[^>]*>(.*?)</script\s*>', page, re.I | re.S))
    for script in ([page] if page.lstrip().startswith(('{', '[')) else scripts):
        text = script.strip()
        if platform == 'YouTube':
            text = re.sub(r'^(?:var\s+)?ytInitialPlayerResponse\s*=\s*', '', text).rstrip(';')
        if not text.startswith(('{', '[')):
            continue
        try:
            document = json.loads(text)
        except ValueError:
            continue
        for node in _objects(document):
            if platform == 'Instagram':
                if (node.get('shortcode') or node.get('code')) != key or not (
                        'is_video' in node or 'media_type' in node or 'edge_sidecar_to_children' in node):
                    continue
                if not _public(node):
                    raise ValueError('restricted post')
                sidecar = node.get('edge_sidecar_to_children')
                if sidecar is not None:
                    items = [edge.get('node') if isinstance(edge, dict) else None
                             for edge in sidecar['edges'][:21]]
                    count = sidecar.get('count', len(items))
                    if (sidecar.get('page_info') or {}).get('has_next_page') and count <= len(items):
                        count = len(items) + 1
                elif 'carousel_media' in node:
                    items = node['carousel_media'][:21]
                    count = node.get('carousel_media_count', len(items))
                elif node.get('media_type') == 8 or 'Sidecar' in str(node.get('__typename')):
                    raise ValueError('missing album')
                else:
                    items, count = [node], 1
                owner = node.get('owner') or node.get('user') or {}
                captions = (node.get('edge_media_to_caption') or {}).get('edges') or []
                caption = captions[0]['node'] if captions else node.get('caption') or {}
                fields = dict(channel=owner.get('username'), uploader=owner.get('full_name'),
                              description=caption.get('text') if isinstance(caption, dict) else caption,
                              title=node.get('title'))
                return node, fields, items, count
            if platform == 'YouTube':
                details = node.get('videoDetails')
                if not isinstance(details, dict) or details.get('videoId') != key:
                    continue
                micro = node.get('microformat', {}).get('playerMicroformatRenderer', {})
                if (node['playabilityStatus']['status'] != 'OK' or not _public(details) or
                        not _public(micro) or details.get('isPrivate') is not False):
                    raise ValueError('restricted video')
                formats = node.get('streamingData', {}).get('formats', [])
                source = next((f['url'] for f in formats if f.get('url') and f.get('audioQuality')
                               and not f.get('drmFamilies')), None)
                thumbs = details.get('thumbnail', {}).get('thumbnails') or [{}]
                fields = dict(uploader=details.get('author'), title=details.get('title'),
                              description=details.get('shortDescription'))
                return micro, fields, [dict(details, is_video=True, video_url=source,
                    display_url=thumbs[-1].get('url'), video_duration=details.get('lengthSeconds'))], 1
            if (platform == 'Facebook' and node.get('__typename') == 'Video'
                    and str(node.get('id')) == key and _public(node)):
                owner = node.get('owner') or {}
                fields = dict(uploader=owner.get('name'), uploader_url=owner.get('url'),
                              title=node.get('name'), description=node.get('description'))
                source = node.get('browser_native_hd_url') or node.get('browser_native_sd_url')
                return node, fields, [dict(node, is_video=True, video_url=source,
                    display_url=(node.get('preferred_thumbnail') or {}).get('image', {}).get('uri'))], 1
    raise ValueError('no public post')


def _image(path, folder):
    formats = ['-protocol_whitelist', 'file', '-format_whitelist', 'jpeg_pipe,png_pipe,webp_pipe']
    info = run(['ffprobe', '-v', 'error', *formats, '-show_entries', 'stream=width,height',
                '-of', 'json', str(path)], 10)
    stream, = json.loads(info.stdout)['streams']
    if not 0 < stream['width'] * stream['height'] <= 16_000_000:
        raise ValueError('invalid picture size')
    output = folder / 'photo.jpg'
    run(['ffmpeg', '-nostdin', '-v', 'error', '-xerror', *formats, '-i', str(path),
         '-frames:v', '1', '-map_metadata', '-1', '-q:v', '2', '-threads', '1', str(output)], 30)
    if not 0 < output.stat().st_size <= MAX_OUTPUT:
        raise ValueError('image too large')
    return output.read_bytes()


def _item(platform, mode, post, fields, item, hosts, *, fetch=None):
    if not _public(item):
        return _UNAVAILABLE
    video = item.get('is_video')
    if video is None and type(item.get('media_type')) == int and item['media_type'] in (1, 2):
        video = item['media_type'] == 2
    if video and (item.get('media_type') == 1 or 'Image' in str(item.get('__typename'))):
        return _UNAVAILABLE
    if type(video) != bool or (not video and (item.get('video_url') or item.get('video_versions')
            or item.get('media_type') == 2 or 'Video' in str(item.get('__typename')))):
        return _UNAVAILABLE
    preview = mode == 'preview'
    if video and not preview:
        source = item.get('video_url') or (item.get('video_versions') or [{}])[0].get('url')
        if not source or (item.get('video_duration') is not None and not 0 < float(item['video_duration']) <= 600):
            return _UNAVAILABLE
        kind = 'video'
    else:
        candidates = (item.get('image_versions2') or {}).get('candidates') or [{}]
        source = item.get('display_url') or candidates[0].get('url')
        kind = 'image'
    if not source:
        return _UNAVAILABLE
    with tempfile.TemporaryDirectory(prefix='fleet-media-') as tmp:
        folder = Path(tmp)
        path = folder / 'source'
        with path.open('wb') as stream:
            (fetch or _fetch)(source, platform, kind, stream, hosts=hosts)
        if kind == 'image':
            label = '-preview' if preview else ''
            return (f'{platform}{label}.jpg', _image(path, folder),
                    'Public preview only.' if preview else _caption(platform, json.dumps(fields)))
        try:
            data = _encode(path, folder, visual=mode == 'visual')
        except ERRORS as error:
            # No pre-download classification: the downloaded copy itself decides.
            if mode != 'visual' and isinstance(error, ValueError) and str(error) == 'missing track':
                return _NO_SOUND
            return _UNVERIFIED if mode != 'visual' else _UNAVAILABLE
        caption = _caption(platform, json.dumps(fields))
        if mode == 'visual':
            return f'{platform}-muted.mp4', data, 'Muted copy · ' + caption
        return f'{platform}.mp4', data, caption


def album(link, mode, library, cfg):
    """Yield one result per original position."""
    if (not isinstance(link, (tuple, list)) or len(link) != 3 or not isinstance(link[0], str)
            or tuple(link) != parse_link(link[0]) or mode not in ('full', 'visual', 'speech', 'preview')
            or not isinstance(cfg, dict)):
        yield _UNAVAILABLE
        return
    url, _, platform = link
    selected = selected_slide(link)
    enabled = cfg.get('public_media')
    allowed = isinstance(enabled, list) and platform in enabled
    local = None
    if library and mode in ('full', 'speech', 'visual'):
        path = Path(library) / (hashlib.sha256(url.encode()).hexdigest() + '.mp4')
        if not path.is_symlink() and path.is_file():
            try:
                with tempfile.TemporaryDirectory(prefix='fleet-local-') as tmp:
                    local = _encode(path, Path(tmp), visual=mode == 'visual')
            except ERRORS as exc:
                logging.warning('Local media verification failed: %s', type(exc).__name__)
    fields = {}
    try:
        if not allowed:
            raise ValueError('public handler disabled')
        hosts = cfg.get('media_hosts', {}).get(platform, ())
        page_url = url.partition('?')[0] if selected else url
        page, canonical = _fetch(page_url, platform, 'page', hosts=hosts)
        if canonical != page_url and not (url.startswith('https://fb.watch/') or '/share/' in url):
            raise ValueError('different post')
        post, fields, items, count = _post(page, canonical, platform)
        if type(count) != int or not isinstance(items, list) or count < len(items) or count < 1:
            raise ValueError('invalid item count')
    except (*ERRORS, AttributeError):
        if local is None:
            yield _UNAVAILABLE
            return
        items, count = [], 1
    if local is not None and (selected or count == 1):
        caption = _caption(platform, json.dumps(fields))
        if mode == 'visual':
            yield f'{platform}-muted.mp4', local, 'Muted copy · ' + caption
        else:
            yield f'{platform}.mp4', local, caption
        return
    total = 0
    for index in ([selected] if selected else range(1, min(20, count) + 1)):
        try:
            item = items[index - 1]
            if (not isinstance(item, dict) or item.get('playlist_index', index) != index
                    or (count > 1 and not (item.get('id') or item.get('pk') or item.get('shortcode')))):
                raise ValueError('missing entry')
            result = _item(platform, mode, post, fields, item, hosts)
        except (*ERRORS, AttributeError) as exc:
            logging.warning('Public item verification failed: %s', type(exc).__name__)
            result = _UNAVAILABLE
        size = len(result[1]) if result[1] else 0
        if total + size > MAX_BATCH:
            yield None, None, 'Batch too large. Request this item separately.'
        else:
            total += size
            yield result
    if not selected and count > 20:
        yield None, None, 'More than 20 items; remainder not retrieved.'
