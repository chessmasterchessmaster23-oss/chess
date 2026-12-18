"""Hosted control plane for one approved episode per Istanbul day."""
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import sys
import time
from datetime import datetime, timedelta
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

from check_connections import cloudinary_credentials
from cloud_protocol import (BRANCH, CHANNELS, FIRST, REPO, TR, b64, can_launch, check_url, decrypt,
                            dump, encrypt, require, un64, validate_manifest, when, wrap)

API = 'https://api.github.com/repos/' + REPO
RUN = os.getenv('GITHUB_RUN_ID', 'local')


def now():
    return datetime.now(TR)


def github(path, data=None, method='GET', optional=False):
    headers = {'Authorization': 'Bearer ' + os.environ['GH_TOKEN'],
               'Accept': 'application/vnd.github+json', 'Content-Type': 'application/json'}
    req = Request(API + path, data=None if data is None else dump(data), headers=headers, method=method)
    try:
        with urlopen(req, timeout=18) as res:
            return json.load(res)
    except HTTPError as err:
        if optional and err.code == 404:
            return None
        raise RuntimeError('github ' + str(err.code)) from None


def init_branch():
    if not github('/git/ref/heads/' + BRANCH, optional=True):
        github('/git/refs', {'ref': 'refs/heads/' + BRANCH, 'sha': os.environ['GITHUB_SHA']}, 'POST')


def entry(path):
    item = github('/contents/' + path + '?ref=' + BRANCH, optional=True)
    if item is None:
        return None, None
    return json.loads(un64(''.join(item['content'].split()))), item['sha']


def save(path, obj, previous=None):
    # Without a sha, GitHub atomically rejects an existing file. Never update a claim.
    require(re.fullmatch(r'ledger/[0-9a-z./-]+\.json', path) and '..' not in path, 'ledger path')
    body = {'message': 'Record chess delivery ' + path.split('/')[-1], 'branch': BRANCH,
            'content': b64(dump(obj) + b'\n')}
    if previous:
        body['sha'] = previous
    github('/contents/' + path, body, 'PUT')


def context(day, probe=False):
    cloud, key, secret = cloudinary_credentials()
    prefix = 'check' if probe else 'reel'
    label = prefix + '-' + str(day)
    root = 'ledger/' + label + '/'
    def derive(usage):
        return hmac.new(secret.encode(), ('chess-cloud-v1/' + label + '/' + usage).encode(),
                        hashlib.sha256).digest()
    slug = str(day) + '-' + prefix + '-' + derive('folder').hex()[:32]
    return {'cloud': cloud, 'slug': slug, 'root': root, 'key': derive('sealed-record'),
            'api': key, 'secret': secret, 'label': label}


def ticket(ctx, instant, probe):
    items = {}
    files = [('ready', 'raw', 'ready.json')]
    if not probe:
        files += [('reel', 'video', 'reel'), ('cover', 'image', 'cover')]
    for name, resource, stem in files:
        fields = {'overwrite': 'false', 'public_id': 'chess-daily/' + ctx['slug'] + '/' + stem,
                  'timestamp': str(int(instant.timestamp()))}
        payload = '&'.join(k + '=' + fields[k] for k in sorted(fields))
        sig = hashlib.sha256((payload + ctx['secret']).encode()).hexdigest()
        items[name] = {**fields, 'signature': sig, 'api_key': ctx['api'], 'resource': resource}
    return wrap({'cloud': ctx['cloud'], 'storage': ctx['slug'], 'label': ctx['label'],
                 'key': b64(ctx['key']), 'items': items, 'issued': int(instant.timestamp())})


def download(url, maximum):
    with urlopen(Request(url, headers={'Accept-Encoding': 'identity'}), timeout=65) as res:
        content = res.read(maximum + 1)
    require(0 < len(content) <= maximum, 'invalid content size')
    return content


def read_ready(ctx):
    public_id = 'chess-daily/' + ctx['slug'] + '/ready.json'
    url = ('https://api.cloudinary.com/v1_1/' + ctx['cloud'] +
           '/resources/raw/upload/' + quote(public_id, safe=''))
    auth = b64((ctx['api'] + ':' + ctx['secret']).encode())
    try:
        with urlopen(Request(url, headers={'Authorization': 'Basic ' + auth}), timeout=25) as res:
            item = json.load(res)
    except HTTPError as exc:
        if exc.code == 404:
            return None
        raise RuntimeError('cloud metadata ' + str(exc.code)) from None
    require(item['public_id'] == public_id, 'unexpected manifest')
    check_url(item['secure_url'], ctx['cloud'], 'raw', public_id)
    envelope = json.loads(download(item['secure_url'], 80000))
    return decrypt(ctx['key'], envelope['box'], 'manifest/' + ctx['label'])


def verify_files(obj, day, ctx):
    validate_manifest(obj, day, ctx['slug'], ctx['cloud'])
    for key, cap in [('cover', 10*1024*1024), ('reel', 95*1024*1024)]:
        require(hashlib.sha256(download(obj['urls'][key], cap)).hexdigest() == obj['hashes'][key],
                'remote digest mismatch')


def store_result(ctx, name, data):
    path = ctx['root'] + name + '.json'
    saved = {'at': now().isoformat(timespec='seconds'), 'run': RUN,
             'box': encrypt(ctx['key'], data, ctx['label'] + '/' + name)}
    save(path, saved)


def open_result(ctx, name):
    item, _ = entry(ctx['root'] + name + '.json')
    if item is None:
        return None
    return decrypt(ctx['key'], item['box'], ctx['label'] + '/' + name)


def intake(probe):
    day = now().date()
    if not probe and (day < FIRST or now() >= when(day)):
        print('Outside staging window.')
        return
    init_branch()
    ctx = context(day, probe)
    if open_result(ctx, 'accepted'):
        print('Existing receipt verified.')
        if not probe and not open_result(ctx, 'prepared'):
            from cloud_release import prepare
            prepare(day, ctx)
        return
    obj = read_ready(ctx)
    if obj is not None:
        if probe:
            require(obj == {'purpose': 'connection-test', 'day': str(day)}, 'invalid test')
        else:
            verify_files(obj, day, ctx)
        store_result(ctx, 'accepted', {'status': 'probe_ok' if probe else 'accepted',
                                       'hashes': obj.get('hashes', {}), 'day': str(day)})
        print('Non-publishing round trip confirmed.' if probe else 'Verified both files and sealed record.')
        if not probe:
            from cloud_release import prepare
            prepare(day, ctx)
        return
    path = ctx['root'] + 'ticket.json'
    _, previous = entry(path)
    save(path, ticket(ctx, now(), probe), previous)
    print('Encrypted workstation grant issued. Test only.' if probe else 'Encrypted upload window ready.')


def report_error(exc):
    # Do not surface provider payloads, media addresses, tokens, or private keys.
    if isinstance(exc, RuntimeError) and re.fullmatch(r'(?:github|cloud metadata) [0-9]{3}', str(exc)):
        return str(exc)
    return type(exc).__name__


def main():
    require(os.environ['GITHUB_REPOSITORY'] == REPO and os.environ['GITHUB_REF'] == 'refs/heads/main',
            'wrong repository or branch')
    mode = sys.argv[1]
    event = os.environ['GITHUB_EVENT_NAME']
    if mode == 'probe' and event in ('push', 'workflow_dispatch'):
        intake(True)
    elif event == 'schedule' and (now().date() < FIRST or os.environ['GITHUB_RUN_ATTEMPT'] != '1'):
        print('Excluded date or repeated run.')
    elif mode == 'intake' and event == 'schedule':
        intake(False)
    elif mode == 'release' and event == 'schedule':
        require(os.environ['GITHUB_RUN_ATTEMPT'] == '1', 'rerun blocked')
        from cloud_release import release
        release()
    elif mode == 'audit' and event == 'schedule':
        from cloud_release import audit
        audit()
    else:
        raise ValueError('invalid workflow mode')


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        raise SystemExit('Chess control error: ' + report_error(exc)) from None

