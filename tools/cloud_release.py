"""Schedule at the platforms, with a separate time gate for Instagram."""
from datetime import datetime, timedelta
import hashlib
import hmac
import os
import re
import time
from urllib.parse import urlsplit

import cloud_check as check
import cloud_queue as q
import publish_episode as post
from cloud_protocol import (FIRST, CHANNELS, TR, can_launch, require, when, validate_copy,
                            validate_manifest)


def stamp():
    return q.now().isoformat(timespec='seconds')


def moment(value):
    if isinstance(value, int) or str(value).isdigit():
        return datetime.fromtimestamp(int(value), TR)
    text = re.sub(r'([+-]\d\d)(\d\d)$', r'\1:\2', str(value).replace('Z', '+00:00'))
    parsed = datetime.fromisoformat(text)
    require(parsed.tzinfo is not None, 'missing timezone')
    return parsed.astimezone(TR)


def on_day(row, day):
    fields = ('dueAt', 'sentAt', 'created_time', 'scheduled_publish_time', 'timestamp')
    dates = [moment(row[k]) for k in fields if row.get(k)]
    return not dates or any(t.date() == day for t in dates)


def clean(k, dest, day):
    # Fail closed on a failed read, an unidentifiable row, or any same-day post.
    return not any(on_day(row, day) for row in check.inventory(k, dest, day))


def media_for(obj, k):
    copy = validate_copy(obj.get('platform_copy', {}).get(k, obj))
    if 'ai-generated' not in copy['caption'].casefold():
        copy['caption'] += '\n' + post.DISCLOSURE
    validate_copy(copy)
    return dict(copy, video=obj['urls']['reel'], cover=obj['urls']['cover'])


def record(ctx, target, payload):
    q.store_result(ctx, target, dict(payload, at=stamp()))
    print(target, payload['status'])


def claim(ctx, k, day):
    require(day >= FIRST and q.now().date() == day and q.now() < when(day), 'outside staging')
    q.store_result(ctx, 'claim-' + k, {'status': 'uncertain', 'publish_at': when(day).isoformat()})


def read_episode(ctx, day, verify=False):
    receipt = q.open_result(ctx, 'accepted')
    require(receipt and receipt['day'] == str(day) and receipt['status'] == 'accepted', 'missing receipt')
    obj = q.read_ready(ctx)
    validate_manifest(obj, day, ctx['slug'], ctx['cloud'])
    require(obj['hashes'] == receipt['hashes'], 'changed assets')
    if verify:
        q.verify_files(obj, day, ctx)
    return obj


def reserve_video(ctx, obj):
    # A previously accepted MP4 cannot be reused under another date.
    digest = hmac.new(ctx['secret'].encode(), ('used/' + obj['hashes']['reel']).encode(),
                      hashlib.sha256).hexdigest()
    path = 'ledger/used/' + digest + '.json'
    prior, _ = q.entry(path)
    if prior:
        require(prior.get('label') == ctx['label'], 'repeated video')
    else:
        q.save(path, {'label': ctx['label']})


def buffer_schedule(k, dest, media, asset, day):
    require(k in CHANNELS[:3] and q.now() < when(day) - timedelta(minutes=2), 'buffer cutoff')
    org, channel = dest
    token = os.environ['BUFFER_API_KEY']
    video = {'id': asset}
    if k in ('tiktok', 'pinterest'):
        video['metadata'] = {'thumbnailOffset': 50}
    if k == 'youtube':
        details = {'title': media['title'], 'categoryId': '24', 'type': 'short',
                   'madeForKids': False, 'isAiGenerated': True}
    elif k == 'pinterest':
        details = {'title': media['title'], 'boardServiceId': check.board(token, channel)}
    else:
        details = {'isAiGenerated': True}
    fields = {'channelId': channel, 'text': media['caption'], 'mode': 'customScheduled',
              'dueAt': check.stamp(when(day)), 'schedulingType': 'automatic', 'needsApproval': False,
              'aiAssisted': True, 'assets': [{'video': video}], 'metadata': {k: details}}
    mutation = ('mutation Schedule($post:CreatePostInput!){createPost(input:$post){'
                '... on PostActionSuccess{post{id channelId status dueAt}} '
                '... on MutationError{message}}}')
    result = post.graphql(mutation, token, {'post': fields})['createPost']
    item = result.get('post')
    if not item:
        return {'status': 'rejected', 'reason': 'buffer_rejected'}
    verified = (item.get('channelId') == channel and item.get('status') == 'scheduled' and
                item.get('dueAt') and moment(item['dueAt']) == when(day))
    return {'status': 'scheduled' if verified else 'uncertain', 'id': item['id'],
            'provider_status': item.get('status'), 'due': item.get('dueAt')}


def facebook_schedule(target, media, day):
    require(q.now() < when(day)-timedelta(minutes=12), 'facebook cutoff')
    token = os.environ['META_PAGE_ACCESS_TOKEN']
    edge = target + '/video_reels'
    data = post.meta_request(token, edge, form={'upload_phase': 'start'})
    url = urlsplit(data['upload_url'])
    require(url.scheme == 'https' and url.netloc == 'rupload.facebook.com', 'facebook host')
    sent = post.request_json(url.geturl(), authorization='OAuth ' + token,
                             method='POST', headers={'file_url': media['video']})
    require(sent.get('success') and q.now() < when(day)-timedelta(minutes=10), 'upload or clock')
    video_id = data['video_id']
    finish = {'upload_phase': 'finish', 'video_id': video_id, 'video_state': 'SCHEDULED',
              'scheduled_publish_time': str(int(when(day).timestamp())), 'title': media['title'],
              'description': media['caption'], 'is_ai_generated': 'true'}
    result = post.meta_request(token, edge, form=finish)
    if not result.get('success'):
        return {'status': 'rejected', 'id': video_id, 'reason': 'facebook_rejected'}
    state = 'submitted'
    try:
        for row in check.inventory('facebook', target, day):
            if row.get('message') == media['caption'] and row.get('scheduled_publish_time') and (
                    moment(row['scheduled_publish_time']) == when(day)):
                state = 'scheduled'
    except Exception:
        pass
    return {'status': state, 'id': video_id, 'due': when(day).isoformat()}


def instagram_prepare(target, media):
    token = os.environ['META_PAGE_ACCESS_TOKEN']
    data = post.meta_request(token, target + '/media',
                             form={'media_type': 'REELS', 'share_to_feed': 'true', 'video_url': media['video'],
                                   'cover_url': media['cover'], 'caption': media['caption']})
    return {'status': 'submitted', 'phase': 'container', 'container': data['id'], 'destination': target}


def ready_destinations(ctx, obj, day):
    all_dest, report = check.identities()
    ready = {}
    for k in obj['targets']:
        if q.open_result(ctx, 'claim-' + k) or q.open_result(ctx, k):
            continue
        if k not in all_dest:
            print(k, 'blocked', report.get(k, 'identity'))
            continue
        try:
            absent = clean(k, all_dest[k], day)
        except Exception:
            print(k, 'blocked by inventory check')
            continue
        if not absent:
            record(ctx, k, {'status': 'withheld', 'reason': 'existing_or_uncertain_post'})
        else:
            ready[k] = all_dest[k]
    return ready


def prepare(day, ctx):
    if day < FIRST or q.now().date() != day or q.now() >= when(day):
        return
    obj = read_episode(ctx, day)
    ready = ready_destinations(ctx, obj, day)
    if ready:
        q.verify_files(obj, day, ctx)
        reserve_video(ctx, obj)
    # Keep faults at one provider from suppressing other destinations.
    assets = {}
    for k in ('instagram', 'facebook', 'tiktok', 'youtube', 'pinterest'):
        if k not in ready:
            continue
        dest = ready[k]
        try:
            media = media_for(obj, k)
        except ValueError:
            print(k, 'copy needs correction')
            continue
        if k in CHANNELS[:3]:
            org, _ = dest
            if org not in assets:
                # One non-posting Buffer upload per organization. Never re-send an unknown upload.
                existing = q.open_result(ctx, 'asset')
                if existing:
                    assets[org] = existing['id'] if existing['org'] == org else None
                elif q.open_result(ctx, 'asset-claim'):
                    assets[org] = None
                else:
                    q.store_result(ctx, 'asset-claim', {'status': 'started'})
                    try:
                        asset = post.buffer_asset(os.environ['BUFFER_API_KEY'], org, media)
                    except Exception:
                        assets[org] = None
                    else:
                        q.store_result(ctx, 'asset', {'id': asset, 'org': org})
                        assets[org] = asset
            if not assets[org]:
                print(k, 'buffer asset unconfirmed')
                continue
        claim(ctx, k, day)
        try:
            if k == 'instagram':
                result = instagram_prepare(dest, media)
            elif k == 'facebook':
                result = facebook_schedule(dest, media, day)
            else:
                result = buffer_schedule(k, dest, media, assets[org], day)
        except Exception as exc:
            result = {'status': 'uncertain', 'reason': 'provider_' + q.report_error(exc)}
        record(ctx, k, result)
    if all(q.open_result(ctx, k) or q.open_result(ctx, 'claim-' + k) for k in obj['targets']):
        q.store_result(ctx, 'prepared', {'status': 'processed', 'targets': obj['targets']})


def publish_ig(ctx, day, target, container):
    if not can_launch(q.now(), day) or q.open_result(ctx, 'ig-claim'):
        return
    q.store_result(ctx, 'ig-claim', {'status': 'uncertain', 'at': stamp()})
    if not can_launch(q.now(), day):
        return
    try:
        data = post.meta_request(os.environ['META_PAGE_ACCESS_TOKEN'], target + '/media_publish',
                                 form={'creation_id': container})
        result = {'status': 'published', 'id': data['id']}
    except Exception as exc:
        result = {'status': 'uncertain', 'reason': 'publish_' + q.report_error(exc)}
    record(ctx, 'ig-published', result)


def release():
    day = q.now().date()
    due = when(day)
    if day < FIRST or q.now() < due-timedelta(minutes=55) or q.now() >= due+timedelta(minutes=1):
        return
    ctx = q.context(day)
    if q.open_result(ctx, 'ig-claim'):
        return
    if not q.open_result(ctx, 'prepared') and q.now() < due-timedelta(minutes=4):
        q.intake(False)
    if not q.open_result(ctx, 'accepted'):
        print('No verified episode.')
        return
    item = q.open_result(ctx, 'instagram')
    if not item or item.get('phase') != 'container':
        print('No eligible Instagram container.')
        return
    # Leave one minute to re-check the exact target, the daily inventory and the container.
    remaining = (due-q.now()).total_seconds() - 75
    if remaining > 0:
        time.sleep(remaining)
    obj = read_episode(ctx, day)
    require('instagram' in obj['targets'], 'wrong target')
    target = check.meta_ids({}).get('instagram')
    require(target and target == item['destination'], 'instagram mismatch')
    token = os.environ['META_PAGE_ACCESS_TOKEN']
    container = item['container']
    status = post.meta_request(token, container, query={'fields': 'status_code'})['status_code']
    if status != 'FINISHED' or not clean('instagram', target, day):
        print('Instagram not ready or another post is present.')
        return
    while q.now() < due:
        time.sleep(max(0, min(30, (due-q.now()).total_seconds())))
    publish_ig(ctx, day, target, container)


def confirm(k, dest, info, media, day):
    rows = []
    if k in CHANNELS[:3] and info.get('id'):
        try:
            item = check.buffer_post(dest, info['id'])
            if item:
                rows.append(item)
        except Exception:
            pass
    if not rows:
        rows = check.inventory(k, dest, day)
    for row in rows:
        if not on_day(row, day):
            continue
        if k in CHANNELS[:3]:
            if not info.get('id') or row['id'] != info['id']:
                continue
            status = row['status'].lower()
            if status in ('scheduled', 'sending', 'sent', 'error'):
                info.update(status={'error': 'failed', 'sending': 'submitted'}.get(status, status),
                            provider_status=status, url=row.get('externalLink'), sent_at=row.get('sentAt'))
        else:
            matched = (info.get('id') and row['id'] == info['id']) or (
                k == 'facebook' and row.get('message') == media['caption'])
            if matched and (row.get('timestamp') or row.get('created_time')):
                info.update(status='published', url=row.get('permalink') or row.get('permalink_url'),
                            sent_at=row.get('timestamp') or row.get('created_time'), post_id=row['id'])
    return info


def audit():
    day = q.now().date()
    if day < FIRST or q.now() < when(day) or q.now() > when(day)+timedelta(hours=3):
        return
    ctx = q.context(day)
    phase = 'audit'
    if q.open_result(ctx, 'audit'):
        if q.now() < when(day)+timedelta(minutes=35) or q.open_result(ctx, 'followup'):
            return
        phase = 'followup'
    if not q.open_result(ctx, 'accepted'):
        return
    obj = read_episode(ctx, day)
    dests, report = check.identities()
    results = {}
    for k in obj['targets']:
        info = q.open_result(ctx, k)
        if k == 'instagram':
            published = q.open_result(ctx, 'ig-published')
            if published:
                info = published
            elif q.open_result(ctx, 'ig-claim'):
                info = {'status': 'uncertain', 'reason': 'no_publish_receipt'}
            elif info and info.get('phase') == 'container':
                info = {'status': 'withheld', 'reason': 'instagram_not_released'}
        if not info:
            if q.open_result(ctx, 'claim-' + k):
                info = {'status': 'uncertain', 'reason': 'no_provider_receipt'}
            else:
                reason = report.get(k, 'connection')
                if k in dests:
                    reason = 'buffer_asset_or_preflight' if k in CHANNELS[:3] else 'preflight'
                info = {'status': 'blocked', 'reason': reason}
        if k in dests:
            try:
                confirm(k, dests[k], info, media_for(obj, k), day)
            except Exception:
                info['verification'] = 'unavailable'
        else:
            info['verification'] = 'unavailable'
        info['checked_at'] = stamp()
        results[k] = info
        print(k, info['status'])
    q.store_result(ctx, phase, {'hashes': obj['hashes'], 'channels': results})
