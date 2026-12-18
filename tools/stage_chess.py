"""Windows hand-off to the chess-only cloud worker. Never calls social APIs."""
from datetime import datetime, date, timedelta
from pathlib import Path
from contextlib import contextmanager
import hashlib
import json
import os
import re
import sys
import time
import warnings

with warnings.catch_warnings():
    warnings.simplefilter('ignore', Warning)
    import requests
from cryptography.hazmat.primitives import serialization
from cloud_protocol import (BRANCH, CHANNELS, FIRST, REPO, TR, check_url, decrypt, dump, eligible,
                            encrypt, require, un64, unwrap, validate, validate_manifest, when)
from daily_delivery import atomic_json, file_hash, verified_assets

ROOT = Path(__file__).resolve().parents[2] / 'Chess-Daily'
OTHER = Path.home() / 'Documents' / 'ComfyUI-Projects' / 'Chess-Daily'
DEVICE = ROOT / '.device' / 'transfer-v1.dpapi'
BASE = 'https://api.github.com/repos/' + REPO + '/contents/ledger/'
SESSION = requests.Session()
SESSION.headers.update({'User-Agent': 'ChessDaily/1', 'Cache-Control': 'no-cache'})


def now():
    return datetime.now(TR)


def local(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def keypair():
    import win32crypt
    raw = win32crypt.CryptUnprotectData(DEVICE.read_bytes(), None, None, None, 0)[1]
    return serialization.load_der_private_key(raw, None)


def fetch(label, name):
    require(re.fullmatch(r'(reel|check)-\d{4}-\d\d-\d\d', label), 'bad ledger path')
    require(name in {'ticket', 'accepted', 'claim', 'final', 'ig-published', 'audit', 'followup'} | set(CHANNELS), 'bad ledger entry')
    r = SESSION.get(BASE + label + '/' + name + '.json', params={'ref': BRANCH},
                    timeout=(15, 25), allow_redirects=False)
    if r.status_code == 404:
        return None
    require(r.status_code == 200, 'GitHub read unavailable ' + str(r.status_code))
    return json.loads(un64(''.join(r.json()['content'].split())))


def read_grant(day, probe=False, fresh=False, wait=0):
    label = ('check-' if probe else 'reel-') + str(day)
    until = time.monotonic() + wait
    while True:
        package = fetch(label, 'ticket')
        if package:
            grant = unwrap(package, keypair())
            require(grant['label'] == label and re.fullmatch(r'[a-zA-Z0-9_-]+', grant['cloud'])
                    and re.fullmatch(str(day) + ('-check-' if probe else '-reel-') + '[0-9a-f]{32}',
                                     grant['storage']), 'ticket mismatch')
            if not fresh or -90 < now().timestamp()-grant['issued'] < 3100:
                return grant
        if time.monotonic() >= until or now() > when(day) and not probe:
            raise ValueError('waiting for a fresh daily upload window')
        time.sleep(min(125, max(0, until-time.monotonic())))


def ledger(grant, name):
    rec = fetch(grant['label'], name)
    if not rec:
        return None
    obj = decrypt(un64(grant['key']), rec['box'], grant['label'] + '/' + name)
    require(str(rec['run']).isdigit(), 'bad run id')
    return {**obj, 'logged': rec['at'], 'run': rec['run']}


def sealed(grant, data):
    return dump({'box': encrypt(un64(grant['key']), data, 'manifest/' + grant['label'])})


def upload(grant, key, data):
    typ, fn, mime = {'reel': ('video', 'reel.mp4', 'video/mp4'), 'cover': ('image', 'cover.jpg', 'image/jpeg'),
                     'ready': ('raw', 'ready.json', 'application/json')}[key]
    item = grant['items'][key]
    stem = 'chess-daily/' + grant['storage'] + '/' + (fn if key == 'ready' else key)
    require(item['resource'] == typ and item['public_id'] == stem and item['overwrite'] == 'false'
            and -90 < now().timestamp()-int(item['timestamp']) < 3300, 'expired or invalid upload slot')
    fields = {k: item[k] for k in ('timestamp', 'signature', 'public_id', 'overwrite', 'api_key')}
    endpoint = 'https://api.cloudinary.com/v1_1/' + grant['cloud'] + '/' + typ + '/upload'
    res = SESSION.post(endpoint, data=fields, files={'file': (fn, data, mime)},
                       timeout=(30, 240), allow_redirects=False)
    require(res.status_code == 200, 'Cloudinary upload status ' + str(res.status_code))
    obj = res.json()
    require(obj['public_id'] == stem and obj['resource_type'] == typ and obj['bytes'] == len(data),
            'upload response mismatch')
    url = obj['secure_url']
    check_url(url, grant['cloud'], typ, stem)
    return url


def verify_url(url, digest):
    for attempt in range(3):
        try:
            res = SESSION.get(url, headers={'Accept-Encoding': 'identity'}, timeout=(20, 90), allow_redirects=False)
            if res.status_code == 200:
                require(hashlib.sha256(res.content).hexdigest() == digest, 'remote file hash mismatch')
                return
        except requests.RequestException:
            pass
        if attempt < 2:
            time.sleep(6)
    raise RuntimeError('delivery content not yet readable')


@contextmanager
def locked(folder):
    lock = folder / '.delivery.lock'
    os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    try:
        yield
    finally:
        lock.unlink(missing_ok=True)


def test():
    day = now().date()
    g = read_grant(day, probe=True, fresh=True)
    require(set(g['items']) == {'ready'}, 'test scope')
    marker = DEVICE.parent / ('probe-' + str(day) + '.json')
    with locked(DEVICE.parent):
        if marker.exists():
            print('Test already attempted. Use check only.')
            return
        data = sealed(g, {'purpose': 'connection-test', 'day': str(day)})
        atomic_json(marker, {'status': 'attempted'})
        url = upload(g, 'ready', data)
        atomic_json(marker, {'status': 'uploaded'})
        verify_url(url, hashlib.sha256(data).hexdigest())
        atomic_json(marker, {'status': 'verified'})
        print('Test marker verified on Cloudinary. No social action.')


def check():
    record = ledger(read_grant(now().date(), probe=True), 'accepted')
    print('Test round trip:', record['status'] if record else 'awaiting GitHub receipt')


def check_unique(manifest, day, hashes):
    for base in (ROOT, OTHER):
        if not base.exists():
            continue
        for folder in base.iterdir():
            if not folder.is_dir() or folder.resolve() == manifest.parent or folder.name.startswith('.'):
                continue
            if folder.name.startswith(str(day)) and any((folder / f).exists() for f in
                    ('episode.json', 'delivery.json', '.delivery.lock')):
                raise ValueError('conflicting same-day episode')
            path = folder / 'delivery.json'
            if path.is_file():
                prior = local(path)
                require(not str(prior.get('episode', '')).startswith(str(day)), 'duplicate day')
                require(prior.get('hashes', {}).get('reel') != hashes['reel'], 'repeated video')


def handoff(path, wait):
    day = now().date()
    record = local(path)
    validate(record, day)
    require(path.parent.name == record['episode'], 'episode folder must match the dated slug')
    require(now() < when(day)-timedelta(minutes=5), 'staging window closed')
    statefile = path.parent / 'delivery.json'
    with locked(path.parent):
        files = dict(zip(('reel', 'cover'), verified_assets(record, path)))
        hashes = {k: file_hash(v) for k, v in files.items()}
        check_unique(path, day, hashes)
        state = local(statefile) if statefile.exists() else {
            'episode': record['episode'], 'hashes': hashes, 'channels': {}, 'urls': {}}
        require(state.get('episode') == record['episode'] and state.get('hashes') == hashes,
                'version conflict')
        if state.get('cloud', {}).get('marker') or state.get('cloud', {}).get('pending'):
            print('Previous hand-off detected. Sync only, no repeat.')
            return
        wanted = eligible(state)
        if not wanted:
            print('No eligible destinations.')
            return
        require('targets' not in state or set(state['targets']) <= set(CHANNELS), 'unapproved target')
        if state.get('targets'):
            wanted = [k for k in wanted if k in state['targets']]
        require(wanted, 'empty destination set')
        grant = read_grant(day, fresh=True, wait=wait)
        require(set(grant['items']) == {'reel', 'cover', 'ready'}, 'unexpected upload scope')
        require(not ledger(grant, 'accepted'), 'previous cloud receipt, use sync')
        cloud = state.setdefault('cloud', {'label': grant['label'], 'files': {}})
        require(grant['label'] == cloud['label'] and (not state.get('urls') or cloud['files']),
                'conflicting prior delivery')
        state['publish_at'], state['targets'] = record['publish_at'], wanted
        state.setdefault('channels', {})
        state.setdefault('urls', {})
        obj = {k: record[k] for k in ('episode', 'publish_at', 'qc_passed', 'title', 'caption')}
        obj.update(platform_copy={k: {field: data[field] for field in ('title', 'caption')}
                                  for k, data in record.get('platform_copy', {}).items() if k in wanted},
                   targets=wanted, hashes=hashes, storage=grant['storage'], urls={})
        for k, file in files.items():
            if k not in cloud['files']:
                data = file.read_bytes()
                require(hashlib.sha256(data).hexdigest() == hashes[k], 'asset changed')
                cloud['pending'] = k
                atomic_json(statefile, state)
                cloud['files'][k] = upload(grant, k, data)
                cloud.pop('pending')
                atomic_json(statefile, state)
            url = cloud['files'][k]
            check_url(url, grant['cloud'], 'image' if k == 'cover' else 'video',
                      'chess-daily/' + grant['storage'] + '/' + k)
            verify_url(url, hashes[k])
            obj['urls'][k] = url
        validate_manifest(obj, day, grant['storage'], grant['cloud'])
        require(local(path) == record and now() < when(day)-timedelta(minutes=5), 'cutoff or metadata changed')
        check_unique(path, day, hashes)
        for k in wanted:
            state['channels'][k] = {'status': 'uncertain', 'provider': 'GitHub Actions',
                                    'at': now().isoformat(timespec='seconds')}
        state['urls'] = obj['urls']
        cloud['pending'] = 'ready'
        atomic_json(statefile, state)
        envelope = sealed(grant, obj)
        url = upload(grant, 'ready', envelope)
        cloud['marker'] = 'uploaded'
        cloud.pop('pending')
        atomic_json(statefile, state)
        verify_url(url, hashlib.sha256(envelope).hexdigest())
        cloud.update(marker='verified', staged_at=now().isoformat(timespec='seconds'))
        for k in wanted:
            state['channels'][k].update(status='submitted', phase='staged', publish_at=record['publish_at'])
        atomic_json(statefile, state)
        print('Cloudinary verified. Awaiting GitHub intake.', ', '.join(wanted))


def sync(path):
    record = local(path)
    day = date.fromisoformat(record['episode'][:10])
    validate(record, day)
    require(day <= now().date(), 'cannot check a future date')
    statefile = path.parent / 'delivery.json'
    state = local(statefile)
    require(state['episode'] == record['episode'], 'episode mismatch')
    grant = read_grant(day)
    receipt = ledger(grant, 'accepted')
    if not receipt:
        print('No intake receipt yet. Do not resubmit.')
        return
    require(receipt['hashes'] == state['hashes'], 'hash mismatch')
    audit = ledger(grant, 'followup') if now() >= when(day)+timedelta(minutes=35) else None
    if not audit and now() >= when(day):
        audit = ledger(grant, 'audit')
    details = dict(audit['channels']) if audit else {}
    if not audit:
        for k in state['targets']:
            result = ledger(grant, k)
            if k == 'instagram' and now() >= when(day):
                result = ledger(grant, 'ig-published') or result
            if result:
                details[k] = result
    with locked(path.parent):
        require(state == local(statefile), 'local state changed')
        cloud = state.setdefault('cloud', {})
        cloud['receipt'] = receipt
        if audit:
            cloud['audit'] = audit
        for k, info in details.items():
            require(k in state['targets'], 'unexpected provider record')
            if state['channels'].get(k, {}).get('status') not in ('published', 'sent'):
                state['channels'][k] = info
        atomic_json(statefile, state)
        print('Receipt confirmed', receipt['run'], 'audit', audit['run'] if audit else 'pending')
        for k in state['targets']:
            info = state['channels'][k]
            print(k, info.get('status'), info.get('reason', ''), info.get('id', ''), info.get('url', ''))


def main():
    import argparse
    arg = argparse.ArgumentParser()
    arg.add_argument('mode', choices=('stage', 'sync', 'test', 'check'))
    arg.add_argument('episode', nargs='?', type=Path)
    arg.add_argument('--wait', default=0, type=int, help='Maximum seconds to await a fresh upload window')
    args = arg.parse_args()
    if args.mode in ('test', 'check'):
        return test() if args.mode == 'test' else check()
    path = args.episode.resolve(strict=True)
    require(path.name == 'episode.json' and path.parent.parent in (ROOT.resolve(), OTHER.resolve()),
            'use an episode.json in a Chess-Daily folder')
    if args.mode == 'stage':
        return handoff(path, min(7200, max(0, args.wait)))
    return sync(path)


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        detail = str(exc) if type(exc) in (ValueError, RuntimeError) and re.fullmatch(
            r'[ a-zA-Z0-9,.×/-]{1,110}', str(exc)) else type(exc).__name__
        raise SystemExit('Chess hand-off stopped. ' + detail) from None
