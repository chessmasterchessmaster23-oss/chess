"""Exchange a dated upload grant and a sealed manifest. No account credentials on disk."""
import base64
from datetime import date, datetime, timedelta
import hashlib
import json
import os
import re
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cloud_check import CHANNELS, TR

REPO = 'chessmasterchessmaster23-oss/chess'
BRANCH = 'chess-delivery-state'
FIRST = date(2026, 12, 19)
DEVICE_PUBLIC = 'MIIBojANBgkqhkiG9w0BAQEFAAOCAY8AMIIBigKCAYEAoj6tmlHCQ65JY1cIcE0X3y2DjQW0roo9tzFpSBUHfKM610HGfHzcbBbPNOAgsRSetm6FFVOIeuVrVhS5RaMFbUuIPp3lCDF+oOd1lDFscVYuTpceGJHv8sVp0MvLbFkG7XG0fF2Be25rrhBz6F75bOUeiyVD4O8f5+1N6nx9vrwqt3hJWvFAi1IFOjU5rw/WcnLyS3VseS3T4oi2SUU1m1nS3EwmKiHNoE01El0AQ1wDOdG6t9+uJad5YG+me6s7jSWviAnFiaccE2IIgHIqcKsDY9UEuRgrHHBQnsVQCF+WB/lssVkUBtYYxGTciOl+9g6rtHHZ/g+Ecl4Ddozmqjqd14n6JYL4r+SnC6C3ydPu8pF6WUy4AJfn9wm/ATLRV17bm6T91CDlvFzMxW4np+oMMob6fAy3Wo6yfEWRntmv3aL7c3ZFXjILr8C/v3I2RVDHFsNUP+FpoDBOJZ4D6j00eP00ded8PbjU9QpnB8/4Ifjl4urkA4srrGKNnQi5AgMBAAE='
OAEP = padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(),
                    label=b'chess-transfer-v1')


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def dump(obj):
    return json.dumps(obj, separators=(',', ':'), sort_keys=True, ensure_ascii=False).encode()


def b64(data):
    return base64.b64encode(data).decode()


def un64(data):
    return base64.b64decode(data, validate=True)


def when(day):
    return datetime(day.year, day.month, day.day, 19, tzinfo=TR)


def can_launch(now, day):
    return day >= FIRST and when(day) <= now < when(day) + timedelta(minutes=1)


def encrypt(key, obj, purpose):
    iv = os.urandom(12)
    return b64(iv + AESGCM(key).encrypt(iv, dump(obj), purpose.encode()))


def decrypt(key, blob, purpose):
    raw = un64(blob)
    return json.loads(AESGCM(key).decrypt(raw[:12], raw[12:], purpose.encode()))


def wrap(obj):
    key = AESGCM.generate_key(256)
    public = serialization.load_der_public_key(un64(DEVICE_PUBLIC))
    return {'box': encrypt(key, obj, 'ticket'), 'key': b64(public.encrypt(key, OAEP))}


def unwrap(box, private):
    return decrypt(private.decrypt(un64(box['key']), OAEP), box['box'], 'ticket')


def validate_copy(data):
    title, caption = data['title'].strip(), data['caption'].strip()
    require(0 < len(title) <= 100 and 0 < len(caption) <= 460, 'copy outside limits')
    require('?' in caption[:150] and 3 <= len(re.findall(r'(?<!\S)#\w+', caption)) <= 5,
            'caption must open with a question and contain 3 to 5 hashtags')
    require(re.search(r'\bfollow\b', caption, re.I), 'missing follow prompt')
    return {'title': title, 'caption': caption}


def validate(record, day):
    require(day >= FIRST and record.get('qc_passed') is True, 'unapproved or excluded day')
    require(re.fullmatch(str(day) + r'-[a-z0-9][a-z0-9-]{0,53}', record['episode']),
            'wrong day or slug')
    require(record.get('publish_at') == when(day).isoformat(), 'wrong publication timestamp')
    validate_copy(record)
    for k, copy in record.get('platform_copy', {}).items():
        require(k in CHANNELS, 'unknown platform')
        validate_copy(copy)


def check_url(url, cloud, resource, public_id):
    parts = urlsplit(url)
    suffix = {'video': '.mp4', 'image': '.jpg', 'raw': ''}[resource]
    pattern = '/' + re.escape(cloud) + '/' + resource + r'/upload/v[0-9]+/' + re.escape(public_id + suffix)
    require(parts.scheme == 'https' and parts.netloc == 'res.cloudinary.com' and
            not parts.query and not parts.fragment and re.fullmatch(pattern, parts.path),
            'unexpected asset address')


def validate_manifest(obj, day, slug, cloud):
    validate(obj, day)
    require(obj['storage'] == slug and obj['targets'] and
            set(obj['targets']) <= set(CHANNELS) and len(set(obj['targets'])) == len(obj['targets']),
            'unapproved destinations')
    for k, resource in [('reel', 'video'), ('cover', 'image')]:
        require(re.fullmatch('[0-9a-f]{64}', obj['hashes'][k]), 'invalid content digest')
        check_url(obj['urls'][k], cloud, resource, 'chess-daily/' + slug + '/' + k)


def eligible(state):
    require('dispatch' not in state and not state.get('uncertain'), 'unresolved delivery')
    return [k for k in CHANNELS if state.get('channels', {}).get(k, {}).get('status', 'pending')
            in ('pending', 'ready', 'unattempted', 'blocked')]

