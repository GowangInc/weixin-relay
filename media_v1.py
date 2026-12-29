"""Single-result adapter for the installed schema 1 work lane only."""
import hashlib
import http.client
import json
from pathlib import Path
import shutil
import sys
import tempfile
import time
from urllib.parse import urlsplit
from urllib.request import getproxies


def _instagram_product(yt, url):
    # Use the worker's standalone yt-dlp, not the older distro package. Intercept
    # logged-out metadata before playlist processing can drop photo positions.
    sys.path.insert(0, yt)
    from yt_dlp import YoutubeDL
    from yt_dlp.extractor.instagram import InstagramIE, _id_to_pk

    class ProductFound(Exception):
        pass

    class PublicPost(InstagramIE):
        def _extract_product(self, product_info, *args, **kwargs):
            raise ProductFound(product_info)

    code = urlsplit(url).path.rstrip('/').split('/')[-1]
    with YoutubeDL(dict(quiet=True, no_warnings=True, socket_timeout=10, geo_bypass=False,
                        extract_flat=True, cachedir=False), auto_init=False) as ydl:
        try:
            PublicPost(ydl).extract(url)
        except ProductFound as found:
            post = found.args[0]
            if not isinstance(post, dict) or str(post.get('pk')) != str(_id_to_pk(code)):
                raise ValueError('wrong post')
            post.setdefault('code', code)
            return post
    raise ValueError('no public post')


if __name__ == '__main__':
    # Isolated, time-limited metadata child. Never write the response to the journal.
    sys.stdout.write(json.dumps(_instagram_product(sys.argv[1], sys.argv[2])))
    sys.exit(0)

import media_links as media


def _proxy_connection(host, *, timeout, context):
    proxy = urlsplit(getproxies().get('https', ''))
    if (proxy.scheme != 'http' or proxy.hostname not in ('localhost', '127.0.0.1', '::1')
            or not proxy.port or '@' in proxy.netloc):
        raise ValueError('local work proxy unavailable')
    conn = http.client.HTTPSConnection(proxy.hostname, proxy.port, timeout=timeout, context=context)
    conn.set_tunnel(host, 443)
    return conn


def _instagram_fetch(url, platform, kind, stream, *, hosts):
    # Exactly the selected HTTPS CDN origin, with the existing work-lane route.
    media._fetch(url, platform, kind, stream, hosts=[urlsplit(url).hostname], connect=_proxy_connection)


def _instagram(link, mode, path, folder, product):
    post, fields, items, count = product
    selected = media.selected_slide(link)
    index = selected or 1
    if type(count) != int or count < len(items) or index > len(items):
        return None, None, f'Instagram item {index} is unavailable.'
    item = items[index - 1]
    if (not media._public(item) or item.get('playlist_index', index) != index
            or (count > 1 and not (item.get('id') or item.get('pk') or item.get('shortcode')))):
        return media._UNAVAILABLE
    # Old cache keys discarded img_index. A parent MP4 cannot identify a carousel slide.
    carousel = count > 1 or 'carousel_media' in post or 'edge_sidecar_to_children' in post
    if (selected or not carousel) and item.get('is_video', item.get('media_type') == 2) is True:
        if local := _local(path, folder):
            return 'Instagram.mp4', local, media._caption('Instagram', json.dumps(fields))
    return media._item('Instagram', mode, post, fields, item, (), fetch=_instagram_fetch)


def _extract(yt, link, folder, mode, local):
    url, extractor, platform = link
    base = [yt, '--ignore-config', '--no-plugin-dirs', '--no-cookies', '--no-cookies-from-browser',
            '--use-extractors', extractor, '--no-playlist', '--playlist-items', '1', '--no-warnings',
            '--no-progress', '--socket-timeout', '10', '--retries', '1', '--fragment-retries', '1',
            '--no-download-archive', '--abort-on-unavailable-fragments']
    raw = media.run([*base, '--simulate', '--ignore-no-formats-error', '--dump-single-json', '--', url], 45).stdout
    info = json.loads(raw)
    if not media._public(info) or info.get('_type', 'video') != 'video':
        return media._UNAVAILABLE
    caption = media._caption(platform, raw)
    if local:
        return platform + '.mp4', local, caption
    # Reuse the exact inspected formats, not a second extraction of a changing post.
    metadata = folder / 'post.json'
    metadata.write_bytes(raw)
    base += ['--load-info-json', str(metadata)]
    if mode == 'preview':
        media.run([*base, '--skip-download', '--write-thumbnail', '--convert-thumbnails', 'jpg',
                   '-o', str(folder / 'preview.%(ext)s')], 45)
        pic = folder / 'preview.jpg'
        if 0 < pic.stat().st_size <= media.MAX_OUTPUT:
            data = pic.read_bytes()
            if data.startswith(b'\xff\xd8\xff'):
                return platform + '-preview.jpg', data, 'Public preview only.'
        return media._UNAVAILABLE
    if not info.get('formats') or not 0 < float(info.get('duration') or 0) <= 600:
        return media._UNAVAILABLE
    visual = mode == 'visual'
    fmt = ('bv[acodec=none][vcodec!=none][height<=1280]' if visual else
           'bv[height<=1280]+ba/b[height<=1280][acodec!=none]')
    media.run([*base, '-f', fmt, '--merge-output-format', 'mp4', '--max-filesize', '64M',
               '--no-part', '-o', str(folder / 'source.%(ext)s')], 120)
    sources = list(folder.glob('source.*'))
    if len(sources) != 1:
        return media._UNAVAILABLE
    try:
        data = media._encode(sources[0], folder, visual=visual)
    except media.ERRORS as error:
        if not visual and isinstance(error, ValueError) and str(error) == 'missing track':
            return media._NO_SOUND
        return media._UNAVAILABLE if visual else media._UNVERIFIED
    if visual:
        return platform + '-muted.mp4', data, 'Muted copy · ' + caption
    return platform + '.mp4', data, caption


def _local(path, folder):
    if path and path.is_file() and not path.is_symlink():
        try:
            return media._encode(path, folder)
        except media.ERRORS:
            pass
    return None


def retrieve(link, mode, library):
    if link != media.parse_link(link[0]) or mode not in ('full', 'speech', 'preview', 'visual'):
        return media._UNAVAILABLE
    path = None
    if library and mode in ('full', 'speech'):
        path = library / (hashlib.sha256(link[0].encode()).hexdigest() + '.mp4')
    yt = shutil.which('yt-dlp')
    with tempfile.TemporaryDirectory(prefix='fleet-media-') as tmp:
        folder = Path(tmp)
        if yt and link[2] == 'Instagram':
            page_url = link[0].partition('?')[0]
            # Logged-out extraction and CDN fetches fail transiently; bounded retries cover
            # both the metadata child and the item assembly before reporting unavailable.
            for attempt in range(3):
                try:
                    raw = media.run([sys.executable, '-I', '-B', __file__, yt, page_url], 60).stdout
                    product = media._post(raw.decode(), page_url, 'Instagram')
                    return _instagram(link, mode, path, folder, product)
                except (*media.ERRORS, AttributeError) as error:
                    detail = str(getattr(error, 'stderr', b'') or '')[-300:] or repr(error)
                    print(f'media attempt {attempt + 1}/3 failed: {type(error).__name__}: {detail}',
                          file=sys.stderr)
                    if attempt < 2:
                        time.sleep(2)
        if link[2] == 'Instagram' and '/p/' in link[0] and not media.selected_slide(link):
            # With no post metadata we cannot rule out a legacy carousel key.
            return media._UNAVAILABLE
        local = _local(path, folder)
        if yt and link[2] != 'Instagram':
            try:
                result = _extract(yt, link, folder, mode, local)
                if not local or result[1]:
                    return result
            except (*media.ERRORS, AttributeError):
                pass
        if local:
            return link[2] + '.mp4', local, media._caption(link[2], b'')
        return media._UNAVAILABLE if yt else (None, None, 'The downloader is unavailable.')
