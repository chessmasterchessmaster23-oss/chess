"""Read-only checks. Do not log account addresses, tokens, captions or provider payloads."""
from datetime import datetime, time, timedelta, timezone
import hashlib
import json
import os
from urllib.parse import urlsplit

from check_connections import check_cloudinary, graphql
from publish_episode import meta_request

TR = timezone(timedelta(hours=3))
UTC = timezone.utc
CHANNELS = ('tiktok', 'youtube', 'pinterest', 'facebook', 'instagram')
# Pin identifiers without putting the account or the internal channel IDs in a public repo.
PINS = {
    'account': 'b1d6a25ceb45a32c77d0f860b8ebdde8c6d64c2376b37f6fb7db3f5ade2facf2',
    'tiktok': '4886406111da3fcea0310dbe261381ea5b58fa7cc77bb8b89e3c03bedee63e5f',
    'youtube': 'ff0ede5b154e220720bca8a7512caae688e36e8c452d73afca6fc5de1cedf69f',
    'pinterest': '9b94a5960a632748762d6970bcd16e03cee0253295d90db9971aa7ef9085b587',
    'facebook': '499e4f8b75975ab3315f8e699b7c2543a1af52ac8af942befefbe40dae2d1d64',
    'instagram': 'c333e60f37ac418c970b9cffa7d9628e9b51f43453126af887d904e9c84225f2',
    'youtube_id': '53e4ba1b7f471a352cc38328b9a55c3929d9bd28ea5e9d43595c09291524d2ef',
    'tiktok_name': '4244a6748f1d3efb1af9f202558693847fa2153225f6695516015b13e8d5ba8c',
    'pinterest_name': '7d3061e816962ca0b1f27512dd3213833ce3d899d56039b849c4b1263b1a8a24',
}


def matches(key, value):
    return hashlib.sha256(str(value).encode()).hexdigest() == PINS[key]


def board(token, channel):
    data = graphql('{ channel(input:{id:' + json.dumps(channel) +
                   '}){metadata{... on PinterestMetadata{boards{serviceId name}}}}}', token)
    pinned = os.getenv('PINTEREST_BOARD_ID', '').strip()
    candidates = [b['serviceId'] for b in data['channel']['metadata']['boards']
                  if b['name'] == 'Chess Reels' and (not pinned or b['serviceId'] == pinned)]
    if len(candidates) != 1 or not candidates[0]:
        raise ValueError('board')
    return candidates[0]


def buffer_ids(report):
    token = os.environ['BUFFER_API_KEY']
    account = graphql('{account{email organizations{id}}}', token)['account']
    email = account['email'].strip().lower()
    if not matches('account', email) or email != os.environ['CHESS_ACCOUNT_EMAIL'].lower().strip():
        raise ValueError('account')
    report['buffer_account'] = 'ok'
    result = {}
    for group in account['organizations']:
        org = group['id']
        query = ('{channels(input:{organizationId:' + json.dumps(org) +
                 '}){id service name serviceId externalLink isQueuePaused isDisconnected isLocked}}')
        for c in graphql(query, token)['channels']:
            k = c['service'].lower()
            if k not in CHANNELS[:3] or not matches(k, c['id']):
                continue
            if any(c[field] for field in ('isQueuePaused', 'isDisconnected', 'isLocked')):
                report[k] = 'paused or disconnected'
                continue
            if k == 'youtube':
                ok = matches('youtube_id', c['serviceId'])
            else:
                names = [c['name'], urlsplit(c.get('externalLink') or '').path.strip('/')]
                ok = any(matches(k + '_name', n.strip().lstrip('@').lower()) for n in names)
            if not ok:
                report[k] = 'identity mismatch'
                continue
            if k == 'pinterest':
                try:
                    board(token, c['id'])
                except Exception:
                    report[k] = 'board unavailable'
                    continue
            report[k] = 'ok'
            result[k] = (org, c['id'])
    return result


def meta_ids(report):
    token = os.environ['META_PAGE_ACCESS_TOKEN']
    page = meta_request(token, 'me', query={'fields': 'id'})
    if not matches('facebook', page['id']):
        raise ValueError('page')
    result = {'facebook': page['id']}
    report['facebook'] = 'ok'
    try:
        ig = meta_request(token, 'me', query={'fields': 'instagram_business_account{id,username}'})
        ig = ig['instagram_business_account']
        if not matches('instagram', ig['username'].casefold()):
            raise ValueError('instagram')
        quota = meta_request(token, ig['id'] + '/content_publishing_limit')
        if isinstance(quota.get('data'), list):
            report['instagram'] = 'ok'
            result['instagram'] = ig['id']
    except Exception:
        report['instagram'] = 'link or quota unavailable'
    return result


def identities():
    report = {k: 'unverified' for k in CHANNELS}
    result = {}
    for name, func in [('buffer', buffer_ids), ('meta', meta_ids)]:
        try:
            result.update(func(report))
        except Exception as err:
            report[name] = type(err).__name__
    return result, report


def day_bounds(day):
    start = datetime.combine(day, time(), TR)
    return start, start + timedelta(days=1)


def stamp(value):
    return value.astimezone(UTC).strftime('%Y-%m-%dT%H:%M:%SZ')


def buffer_posts(dest, day):
    org, channel = dest
    start, end = day_bounds(day)
    fields = 'id channelId dueAt sentAt status text externalLink'
    def selection(alias, criteria):
        return (alias + ':posts(first:50,input:{organizationId:' + json.dumps(org) +
                ',filter:{channelIds:[' + json.dumps(channel) + '],' + criteria +
                '}}){edges{node{' + fields + '}} pageInfo{hasNextPage}}')
    # Inspect the full pending queue separately from the time-filtered history.
    query = ('{' + selection('pending', 'status:[scheduled,sending,needs_approval]') +
             selection('history', 'status:[sent,error],startDate:"' + stamp(start) +
                       '",endDate:"' + stamp(end) + '"') + '}')
    data = graphql(query, os.environ['BUFFER_API_KEY'])
    items = {}
    for key in ('pending', 'history'):
        page = data[key]
        if page['pageInfo']['hasNextPage']:
            raise ValueError('more posts')
        for edge in page['edges']:
            row = edge['node']
            if row['channelId'] == channel:
                items[row['id']] = row
    return list(items.values())


def buffer_post(dest, identifier):
    data = graphql('{post(input:{id:' + json.dumps(identifier) +
                   '}){id channelId dueAt sentAt status text externalLink}}', os.environ['BUFFER_API_KEY'])
    item = data.get('post')
    if item and item['id'] == identifier and item['channelId'] == dest[1]:
        return item
    return None


def meta_posts(service, target, day):
    start, end = day_bounds(day)
    token = os.environ['META_PAGE_ACCESS_TOKEN']
    def fetch(edge, fields, scheduled=False):
        args = {'fields': fields, 'limit': '50'}
        if not scheduled:
            args.update(since=int(start.timestamp()), until=int(end.timestamp()))
        data = meta_request(token, target + '/' + edge, query=args)
        if (data.get('paging') or {}).get('next'):
            raise ValueError('more posts')
        return data['data']
    if service == 'instagram':
        return fetch('media', 'id,timestamp,caption,permalink')
    return (fetch('published_posts', 'id,created_time,message,permalink_url') +
            fetch('scheduled_posts', 'id,scheduled_publish_time,message', True))


def inventory(k, dest, day):
    return buffer_posts(dest, day) if k in CHANNELS[:3] else meta_posts(k, dest, day)


def probe():
    targets, report = identities()
    report['day'] = str(datetime.now(TR).date())
    try:
        report['cloudinary'] = 'ok' if check_cloudinary()['authenticated'] else 'unavailable'
    except Exception:
        report['cloudinary'] = 'unavailable'
    for k, dest in targets.items():
        try:
            rows = inventory(k, dest, datetime.now(TR).date())
            report[k + '_read'] = 'ok'
            report[k + '_existing'] = bool(rows)
            if k in CHANNELS[:3] and rows:
                try:
                    report[k + '_post_lookup'] = bool(buffer_post(dest, rows[0]['id']))
                except Exception:
                    report[k + '_post_lookup'] = False
        except Exception as err:
            report[k + '_read'] = type(err).__name__
    message = json.dumps(report, sort_keys=True)
    print('Chess preflight ' + message)
    if 'GITHUB_STEP_SUMMARY' in os.environ:
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a') as file:
            file.write('### Connection and identity checks\n\n' + message + '\n')
    return report


if __name__ == '__main__':
    probe()
