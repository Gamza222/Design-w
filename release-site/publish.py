"""Publish the known public files on the studio's REG.RU account."""
import ftplib
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import ssl
import time
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import build_opener, HTTPRedirectHandler, Request

SITE = 'https://designseichas.ru'
RUN_DIR = Path(__file__).parent
FILES = RUN_DIR / 'files'
EXPECTED = json.loads((RUN_DIR / 'expected.json').read_text())
RUN = os.environ['GITHUB_RUN_ID']
DESTINATION = os.environ['DEPLOY_PATH']
RETIRED_ROUTES = {
    'about/': 'about', 'services/': 'services', 'contact/': 'contacts',
    'blog/': 'blog', 'blog/natural-light/': 'blog',
    'planirovka-kvartiry/': 'service-planning',
    'eskiznyj-dizajn-proekt/': 'service-full',
    '3d-vizualizaciya-interera/': 'service-viz3d',
}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def get(path):
    request = Request(SITE + path, headers={'Cache-Control': 'no-cache'})
    return build_opener(NoRedirect()).open(request, timeout=16)


def get_json(path):
    with get(path) as response:
        return json.load(response)


def version():
    return get_json('/content-version.json?run=' + RUN)['version']


def check_leads_and_documents():
    leads = get_json('/api/lead.php?health=1')
    if leads.get('ok') is not True or leads.get('storage') != 'ready':
        raise RuntimeError('Lead backend is not healthy')
    docs = get_json('/legal/documents.json?run=' + RUN)
    if {key: value['checksum'] for key, value in docs.items()} != EXPECTED['checksums']:
        raise RuntimeError('The active legal documents changed since build')


def allowed(path):
    return (
        re.fullmatch(r'(?:(?:en|by)/)?(?:index\.html|404\.html|__spa-fallback\.html|(?:[a-z0-9-]+/)+index\.html)', path)
        or re.fullmatch(r'(?:assets|realimages|images|fonts)/[A-Za-z0-9_./-]+\.[A-Za-z0-9]+', path)
        or path in {'sitemap.xml', 'llms.txt', 'typography.css', 'metrika.js'}
    ) and all(not part.startswith('.') for part in PurePosixPath(path).parts)


def connect():
    if not re.fullmatch(r'(?:\.|/?[a-zA-Z0-9_-]+(?:/[a-zA-Z0-9_.-]+)*)', DESTINATION):
        raise RuntimeError('Unexpected deployment root')
    client = ftplib.FTP_TLS(context=ssl.create_default_context(), timeout=20)
    client.connect(os.environ['DEPLOY_HOST'], int(os.environ.get('DEPLOY_PORT') or '21'))
    client.auth()
    fingerprint = hashlib.sha1(client.sock.getpeercert(binary_form=True)).hexdigest().upper()
    if fingerprint != os.environ['DEPLOY_FTP_CERT_SHA1'].replace(':', '').upper():
        client.close()
        raise RuntimeError('REG.RU certificate fingerprint does not match')
    client.login(os.environ['DEPLOY_USER'], os.environ['DEPLOY_FTP_PASSWORD'])
    client.prot_p()
    client.cwd(DESTINATION)
    return client


def download(client, path, *, missing=False):
    data = io.BytesIO()
    try:
        client.retrbinary('RETR ' + path, data.write)
    except ftplib.error_perm as error:
        if missing and str(error).startswith('550') and any(
            message in str(error).lower() for message in ('no such file', 'not found', 'does not exist')
        ):
            return None
        raise
    return data.getvalue()


def make_directories(client, path):
    for folder in reversed(PurePosixPath(path).parents):
        if str(folder) == '.':
            continue
        try:
            client.mkd(str(folder))
        except ftplib.error_perm:
            previous = client.pwd()
            client.cwd(str(folder))
            client.cwd(previous)


def staging_path(path):
    file = PurePosixPath(path)
    return str(file.with_name('.ds-' + RUN + '-' + file.name.lstrip('.')))


def stage(client, path, content):
    make_directories(client, path)
    temp = staging_path(path)
    client.storbinary('STOR ' + temp, io.BytesIO(content))
    if download(client, temp) != content:
        raise RuntimeError('Upload checksum failed for ' + path)


def verify_http(files):
    for path in ('index.html', 'en/index.html', 'by/index.html', 'portfolio/index.html', 'sitemap.xml'):
        resource = '/' + (path.removesuffix('index.html') if path.endswith('index.html') else path)
        with get(resource + '?release=' + RUN) as response:
            if response.read() != files[path]:
                raise RuntimeError('Public HTML differs for ' + resource)
    for locale in ('', 'en/', 'by/'):
        for old, anchor in RETIRED_ROUTES.items():
            query = '?utm_source=release-check&yclid=42'
            try:
                get('/' + locale + old + query).close()
            except HTTPError as error:
                if error.code == 301 and error.headers['Location'] == SITE + '/' + locale + query + '#' + anchor:
                    continue
                raise RuntimeError('Unexpected redirect for /' + locale + old) from error
            raise RuntimeError('Missing redirect for /' + locale + old)
    check_leads_and_documents()
    if version() != EXPECTED['version']:
        raise RuntimeError('Live CMS content version changed')


def main():
    check_leads_and_documents()
    if version() != EXPECTED['version']:
        raise RuntimeError('Production content advanced after build')
    files = {}
    for path, digest in EXPECTED['hashes'].items():
        if not allowed(path):
            raise RuntimeError('Unexpected release file: ' + path)
        files[path] = (FILES / path).read_bytes()
        if hashlib.sha256(files[path]).hexdigest() != digest:
            raise RuntimeError('Invalid payload checksum: ' + path)
    with connect() as client:
        if json.loads(download(client, 'content-version.json'))['version'] != EXPECTED['version']:
            raise RuntimeError('FTP account does not point to the expected frontend')
        old_rules = download(client, '.htaccess')
        if b'RewriteEngine On' not in old_rules or b'# BEGIN Studio Section Redirects' in old_rules:
            raise RuntimeError('Review the active rewrite configuration')
        block = (
            b'# BEGIN Studio Section Redirects\n<IfModule mod_rewrite.c>\n  RewriteEngine On\n'
            + (RUN_DIR / 'redirects.txt').read_bytes()
            + b'</IfModule>\n# END Studio Section Redirects\n\n'
        )
        files['.htaccess'] = block + old_rules
        changes = sorted(files, key=lambda path: (path == '.htaccess', path.endswith('.html'), path))
        originals = {}
        for path in changes:
            original = download(client, path, missing=True)
            if original != files[path]:
                originals[path] = original
        if not originals:
            raise RuntimeError('No changes were found')
        print(f'{len(originals)} changed files backed up before writes', flush=True)
        changed = []
        staged = []
        try:
            for path in originals:
                staged.append(path)
                stage(client, path, files[path])
            for path in originals:
                changed.append(path)
                client.rename(staging_path(path), path)
            for attempt in range(4):
                try:
                    verify_http(files)
                    break
                except (OSError, RuntimeError):
                    if attempt == 3:
                        raise
                    time.sleep(2)
            print('Published HTML, 24 redirects with campaign parameters, and backend health verified', flush=True)
        except Exception:
            if changed:
                with connect() as recovery:
                    for path in reversed(changed):
                        old = originals[path]
                        if old is None:
                            if download(recovery, path, missing=True) is not None:
                                recovery.delete(path)
                        else:
                            stage(recovery, path, old)
                            recovery.rename(staging_path(path), path)
                print(f'Restored {len(changed)} files after publication failure', flush=True)
            raise
        finally:
            for path in staged:
                try:
                    client.delete(staging_path(path))
                except ftplib.all_errors:
                    pass


if __name__ == '__main__':
    main()
