"""Install only the managed block, preserving live CMS and redirect rules."""
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from publish import SITE, RUN_DIR, RUN, connect, download, stage, staging_path, check_leads_and_documents


def merge(original):
    block = (RUN_DIR / 'bots.conf').read_bytes()
    start, end = block.splitlines()[0], block.splitlines()[-1]
    if start in original or end in original:
        if original.count(start) != 1 or original.count(end) != 1 or not original.startswith(start):
            raise RuntimeError('Unexpected managed block')
        original = original.split(end, 1)[1].lstrip(b'\r\n')
    if b'RewriteEngine On' not in original:
        raise RuntimeError('Unexpected production configuration')
    return block + b'\n' + original


def check(path, expected, agent='Mozilla/5.0', post=False, **headers):
    request = Request(SITE + path + '?botcheck=' + RUN, headers={
        'User-Agent': agent, 'Content-Type': 'application/json', **headers
    }, data=b'{}' if post else None)
    for attempt in range(3):
        try:
            response = urlopen(request, timeout=15)
            break
        except HTTPError as error:
            response = error
            break
        except OSError:
            if attempt == 2:
                raise
            time.sleep(2)
    with response:
        print(path, agent, response.status, flush=True)
        if response.status != expected:
            raise RuntimeError(f'Expected {expected} for {path}')


def verify():
    check('/', 200)
    check('/portfolio/', 200, 'Googlebot/2.1')
    check('/by/', 200, 'YandexBot/3.0')
    check('/en/', 200, 'TelegramBot')
    check('/', 403, 'Scrapy/2.0')
    check('/portfolio/', 403, 'HTTrack/3.0')
    check('/api/lead.php', 403, post=True)
    check('/api/lead.php', 403, post=True, Origin=SITE, **{'Sec-Fetch-Site': 'cross-site'})
    check('/api/lead.php', 422, post=True, Origin=SITE, **{'Sec-Fetch-Site': 'same-origin'})
    check_leads_and_documents()


def main():
    check_leads_and_documents()
    path = '.htaccess'
    with connect() as client:
        old = download(client, path)
        new = merge(old)
        if old == new:
            return verify()
        stage(client, path, new)
        if download(client, path) != old:
            client.delete(staging_path(path))
            raise RuntimeError('Concurrent configuration change')
        client.rename(staging_path(path), path)
    try:
        verify()
    except Exception:
        with connect() as client:
            if download(client, path) != new:
                raise RuntimeError('Production configuration changed during verification')
            stage(client, path, old)
            client.rename(staging_path(path), path)
            print('Restored previous configuration', flush=True)
        raise


if __name__ == '__main__':
    main()
