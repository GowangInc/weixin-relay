"""Owner-only WeChat iLink transport. One send = one sendmessage attempt."""

import base64
import hashlib
from http.client import HTTPException, HTTPSConnection
import json
import re
import secrets
from urllib.parse import urlencode

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

_API = 'ilinkai.weixin.qq.com'
_CDN = 'novac2c.cdn.weixin.qq.com'
MAX_BYTES = 20 * 1024 * 1024
MAX_TEXT_BYTES = 4000


class Error(Exception):
    """Safe to report: never include remote text, tokens, URLs or keys."""


class Expired(Error):
    """Session no longer authorized."""


class Retryable(Error):
    """No message submitted, or explicitly throttled."""


class Uncertain(Error):
    """Submission possible; do not automatically resend."""


class Rejected(Error):
    """Invalid input or definite refusal."""


def _request(host, path, body, headers, timeout, limit, *, submitting=False):
    # Direct TLS only: no environment proxies, redirects, cookies or retries.
    conn = HTTPSConnection(host, timeout=timeout)
    failure = Retryable
    try:
        conn.connect()
        if submitting:
            failure = Uncertain
        conn.request('GET' if body is None else 'POST', path, body, headers)
        with conn.getresponse() as response:
            status = response.status
            if host == _API and status in (401, 403):
                raise Expired('iLink authorization refused')
            if status == 429:
                raise Retryable('rate limited')
            if status == 408 or status >= 500:
                raise failure('upstream unavailable')
            if not 200 <= status < 300:
                raise Rejected('HTTP request refused')
            size = response.length
            if size is not None and size > limit:
                raise (Uncertain if submitting else Rejected)('response too large')
            raw = response.read(limit + 1)
            if len(raw) > limit:
                raise (Uncertain if submitting else Rejected)('response too large')
            if size is not None and len(raw) != size:
                raise failure('incomplete response')
            return raw, response.getheader('x-encrypted-param')
    except (OSError, HTTPException, ValueError):
        raise failure('iLink transport interrupted') from None
    finally:
        conn.close()


def _cdn_path(action, param, full, **extra):
    path = '/c2c/' + action
    if _opaque(param):
        return path + '?' + urlencode({'encrypted_query_param': param, **extra})
    # Newer APIs may supply only a signed URL. Keep its query verbatim, never
    # accept a different origin, path, fragment or control character.
    prefix = 'https://' + _CDN + path + '?'
    if _opaque(full) and full.startswith(prefix) and len(full) > len(prefix) and '#' not in full:
        return path + '?' + full[len(prefix):]
    raise Rejected('invalid CDN location')


def _opaque(value):
    return isinstance(value, str) and re.fullmatch(r'[!-~]{1,16384}', value) is not None


def _filename(name):
    leaf = re.split(r'[/\\]', name)[-1] if isinstance(name, str) else ''
    safe = re.sub(r'[^\w. -]', '_', leaf).strip(' .-')
    return safe if safe and len(safe.encode()) <= 180 else 'attachment.bin'


def _identifier(value):
    if type(value) is int and value > 0:
        return str(value)
    if isinstance(value, str) and value != '0' and re.fullmatch(r'[\w.:@-]{1,256}', value):
        return value
    return ''


def _inbound(msg, owner):
    if (not isinstance(msg, dict) or msg.get('from_user_id') != owner
            or type(msg.get('message_type')) is not int or msg['message_type'] != 1):
        return None
    if any(msg.get(k) for k in ('group_id', 'group_user_id', 'room_id', 'chatroom_id',
                                'chat_room_id', 'is_group', 'group_name', 'is_chatroom',
                                'group_chat_id', 'is_group_chat', 'chatroom_user_id')):
        return None
    if any('@chatroom' in str(msg.get(k, '')) for k in ('to_user_id', 'session_id')):
        return None
    if msg.get('chat_type', 'direct') not in ('direct', 'private', 'dm', 1):
        return None
    context = msg.get('context_token')
    items = msg.get('item_list')
    if not _opaque(context) or not isinstance(items, list):
        return None
    parts, attachments, origins = [], [], []
    for ordinal, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        kind = item.get('type')
        if type(kind) is not int:
            continue
        if kind == 1:
            part = item.get('text_item')
            if isinstance(part, dict) and isinstance(part.get('text'), str):
                quoted = any(k in src for src in (item, part, msg)
                             for k in ('ref_msg', 'quote', 'quoted_msg', 'forwarded', 'refer_msg'))
                origins.append([ordinal, 'quote' if quoted else 'typed', len(parts)])
                if not quoted:
                    parts.append(part['text'])
        elif kind in (2, 3, 4, 5):
            field = {2: 'image_item', 3: 'voice_item', 4: 'file_item', 5: 'video_item'}[kind]
            part = item.get(field)
            # Automatic speech text is neither an instruction nor a requested transcript.
            if kind == 3 and isinstance(part, dict):
                part = {k: v for k, v in part.items() if k != 'text'}
            origins.append([ordinal, field, len(attachments)])
            attachments.append({'type': kind, 'item': part})
    text = '\n'.join(parts)
    if not text and not attachments:
        return None
    identity = _identifier(msg.get('message_id'))
    if not identity:
        fields = [owner, msg.get('client_id'), msg.get('seq'), msg.get('create_time_ms'), items]
        identity = 'hash:' + hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()
    stamp = msg.get('create_time_ms')
    created = int(stamp) if re.fullmatch(r'[1-9][0-9]{12}', str(stamp)) else 0
    return dict(id=identity, sender=owner, context=context, text=text, attachments=attachments,
                created=created, origins=origins)


def _media_key(item, media):
    try:
        direct = item.get('aeskey')
        if isinstance(direct, str) and re.fullmatch(r'[0-9a-fA-F]{32}', direct):
            return bytes.fromhex(direct)
        encoded = media.get('aes_key')
        if isinstance(encoded, str) and len(encoded) <= 44:
            raw = base64.b64decode(encoded, validate=True)
            if len(raw) == 16:
                return raw
            if re.fullmatch(rb'[0-9a-fA-F]{32}', raw):
                return bytes.fromhex(raw.decode())
    except ValueError:
        pass
    raise Rejected('invalid media key')


def _image_name(data):
    for magic, suffix in ((b'\xff\xd8\xff', 'jpg'), (b'\x89PNG', 'png'), (b'GIF8', 'gif'), (b'BM', 'bmp')):
        if data.startswith(magic):
            return 'image.' + suffix
    if data.startswith(b'RIFF') and data[8:12] == b'WEBP':
        return 'image.webp'
    return 'image.bin'


class Client:
    def __init__(self, token: str, owner: str):
        if not _opaque(token) or not _opaque(owner) or '@chatroom' in owner:
            raise Rejected('invalid iLink configuration')
        self._token = token
        self._owner = owner

    def _api(self, endpoint, **packet):
        packet['base_info'] = {'channel_version': '2.2.0', 'bot_agent': 'pi-connect/1.0'}
        headers = {
            'Content-Type': 'application/json', 'AuthorizationType': 'ilink_bot_token',
            'Authorization': 'Bearer ' + self._token,
            'X-WECHAT-UIN': base64.b64encode(str(secrets.randbits(32)).encode()).decode(),
        }
        sending = endpoint == 'sendmessage'
        failure = Uncertain if sending else Retryable
        raw, _ = _request(_API, '/ilink/bot/' + endpoint, json.dumps(packet).encode(), headers,
                          35 if endpoint == 'getupdates' else 15, 4 * 1024 * 1024, submitting=sending)
        try:
            reply = json.loads(raw)
        except (ValueError, RecursionError):
            raise failure('invalid iLink response') from None
        if not isinstance(reply, dict):
            raise failure('invalid iLink response')
        codes = [reply[key] for key in ('ret', 'errcode') if key in reply]
        if any(type(code) is not int for code in codes):
            raise failure('invalid iLink status')
        if -14 in codes:
            raise Expired('iLink session expired')
        if -2 in codes:
            reason = reply.get('errmsg') or reply.get('msg')
            if sending and isinstance(reason, str) and reason.lower() in ('prepare failed', 'unknown error'):
                raise Expired('owner must send a new message')
            raise Retryable('iLink frequency limit')
        if any(codes):
            raise Rejected('iLink declined request')
        if sending and not codes and not _identifier(reply.get('message_id')):
            raise Uncertain('missing send acknowledgement')
        return reply

    def poll(self, cursor: str) -> tuple[str, list[dict]]:
        reply = self._api('getupdates', get_updates_buf=cursor)
        messages = reply.get('msgs', [])
        next_cursor = reply.get('get_updates_buf') or cursor
        if not isinstance(messages, list) or not isinstance(next_cursor, str):
            raise Retryable('invalid updates response')
        return next_cursor, [event for msg in messages if (event := _inbound(msg, self._owner))]

    @staticmethod
    def download(attachment: dict) -> tuple[str, bytes]:
        kind, item = attachment.get('type'), attachment.get('item')
        if kind not in (2, 3, 4, 5) or not isinstance(item, dict) or not isinstance(item.get('media'), dict):
            raise Rejected('invalid attachment')
        media = item['media']
        key = _media_key(item, media)
        path = _cdn_path('download', media.get('encrypt_query_param'), media.get('full_url'))
        length = item.get('len') if kind == 4 else None
        if length is not None and (not re.fullmatch(r'[0-9]{1,12}', str(length)) or int(length) > MAX_BYTES):
            raise Rejected('invalid file size')
        encrypted, _ = _request(_CDN, path, None, {}, 60, MAX_BYTES + 16)
        # iLink mandates AES-128-ECB and PKCS#7. It does not authenticate media.
        try:
            cipher = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
            unpad = padding.PKCS7(128).unpadder()
            data = unpad.update(cipher.update(encrypted) + cipher.finalize()) + unpad.finalize()
        except ValueError:
            raise Rejected('invalid encrypted attachment') from None
        if not 0 < len(data) <= MAX_BYTES or (length is not None and len(data) != int(length)):
            raise Rejected('attachment size mismatch')
        if kind == 2:
            return _image_name(data), data
        if kind == 3:
            if not data.startswith((b'#!SILK_V3', b'\x02#!SILK_V3')):
                raise Rejected('unsupported voice recording')
            return 'voice.silk', data
        return ('video.mp4' if kind == 5 else _filename(item.get('file_name'))), data

    def _upload(self, name, data):
        suffix = name.lower().rpartition('.')[2]
        if suffix in ('jpg', 'jpeg', 'png', 'webp', 'gif', 'bmp'):
            kind = 1
        elif suffix in ('mp4', 'mov', 'm4v', 'webm', 'mkv', 'avi'):
            kind = 2
        else:
            kind = 3
        filekey = secrets.token_hex(16)
        key = secrets.token_bytes(16)
        size = len(data) + 16 - len(data) % 16
        reply = self._api('getuploadurl', filekey=filekey, media_type=kind, to_user_id=self._owner,
                          rawsize=len(data), rawfilemd5=hashlib.md5(data, usedforsecurity=False).hexdigest(),
                          filesize=size, no_need_thumb=True, aeskey=key.hex())
        path = _cdn_path('upload', reply.get('upload_param'), reply.get('upload_full_url'), filekey=filekey)
        cipher = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
        pad = padding.PKCS7(128).padder()
        encrypted = cipher.update(pad.update(data) + pad.finalize()) + cipher.finalize()
        _, param = _request(_CDN, path, encrypted, {'Content-Type': 'application/octet-stream'}, 60, 65536)
        if not _opaque(param):
            raise Retryable('missing upload acknowledgement')
        media = dict(encrypt_query_param=param, aes_key=base64.b64encode(key.hex().encode()).decode(),
                     encrypt_type=1)
        if kind == 1:
            return dict(type=2, image_item=dict(media=media, mid_size=size))
        if kind == 2:
            return dict(type=5, video_item=dict(media=media, video_size=size))
        return dict(type=4, file_item=dict(media=media, file_name=name, len=str(len(data))))

    def send(self, context: str, delivery_id: str, text: str, filename: str | None = None,
             data: bytes | None = None) -> str:
        """Return a server ID or acknowledged client ID, never a read receipt."""
        if not _opaque(context) or not isinstance(delivery_id, str) or not delivery_id or not isinstance(text, str):
            raise Rejected('missing context or invalid delivery')
        client_id = hashlib.sha256(delivery_id.encode()).hexdigest()[:32]
        if filename is None and data is None:
            if not text or len(text.encode()) > MAX_TEXT_BYTES:
                raise Rejected('invalid text size')
            item = dict(type=1, text_item=dict(text=text))
        else:
            if (text or not isinstance(filename, str) or not filename
                    or not isinstance(data, bytes) or not 0 < len(data) <= MAX_BYTES):
                raise Rejected('expected a single nonempty attachment')
            item = self._upload(_filename(filename), data)
        reply = self._api('sendmessage', msg=dict(from_user_id='', to_user_id=self._owner,
                          client_id=client_id, message_type=2, message_state=2,
                          item_list=[item], context_token=context))
        return _identifier(reply.get('message_id')) or 'client:' + client_id
