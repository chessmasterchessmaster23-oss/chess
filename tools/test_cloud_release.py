"""These tests cannot contact a real provider."""
from datetime import timedelta
import os
import unittest
from unittest.mock import patch

import cloud_release as p
from cloud_protocol import CHANNELS, when
from test_cloud import DAY, EXAMPLE

DUE = when(DAY)
DEST = {k: ('org', k) if k in CHANNELS[:3] else k for k in CHANNELS}
MEDIA = {'title': EXAMPLE['title'], 'caption': EXAMPLE['caption'], 'video': 'video', 'cover': 'cover'}
ITEM = {**EXAMPLE, 'targets': list(CHANNELS), 'urls': {'reel': 'video', 'cover': 'cover'}}


class Workflows(unittest.TestCase):
    def mock(self, obj, name, **kw):
        m = patch.object(obj, name, **kw)
        self.addCleanup(m.stop)
        return m.start()

    def setUp(self):
        env = patch.dict(os.environ, {'META_PAGE_ACCESS_TOKEN': 'fake', 'BUFFER_API_KEY': 'fake'})
        env.start()
        self.addCleanup(env.stop)
        self.entries = {}
        def create(ctx, name, obj):
            if name in self.entries:
                raise RuntimeError('conflict')
            self.entries[name] = obj
        self.mock(p, 'print', create=True)
        self.clock = self.mock(p.q, 'now', return_value=DUE-timedelta(hours=13))
        self.mock(p.q, 'open_result', side_effect=lambda ctx, name: self.entries.get(name))
        self.write = self.mock(p.q, 'store_result', side_effect=create)
        self.mock(p.q, 'verify_files')
        self.mock(p, 'read_episode', return_value=ITEM)
        self.mock(p, 'reserve_video')
        self.mock(p.check, 'identities', return_value=(DEST, {}))
        self.items = self.mock(p.check, 'inventory', return_value=[])
        self.mock(p.check, 'buffer_post', return_value=None)
        self.mock(p.check, 'board', return_value='expected-board')
        self.asset = self.mock(p.post, 'buffer_asset', return_value='asset')
        self.meta = self.mock(p.post, 'meta_request', return_value={'id': 'container'})
        self.binary = self.mock(p.post, 'request_json', return_value={'success': True})
        self.graph = self.mock(p.post, 'graphql', side_effect=lambda doc, token, v: {
            'createPost': {'post': {'channelId': v['post']['channelId'], 'id': 'post',
                                     'status': 'scheduled', 'dueAt': v['post']['dueAt']}}})

    def test_exact_buffer_times(self):
        for k in CHANNELS[:3]:
            result = p.buffer_schedule(k, DEST[k], MEDIA, 'asset', DAY)
            fields = self.graph.call_args.args[2]['post']
            self.assertEqual(fields['dueAt'], '2026-12-19T16:00:00Z')
            self.assertEqual(fields['mode'], 'customScheduled')
            self.assertEqual(result['status'], 'scheduled')
            self.assertEqual(fields['channelId'], k)
        self.assertEqual(fields['metadata']['pinterest']['boardServiceId'], 'expected-board')

    def test_fb_only_schedules(self):
        self.meta.side_effect = [{'upload_url': 'https://rupload.facebook.com/1', 'video_id': 'id'},
                                 {'success': True}]
        self.items.return_value = [{'message': MEDIA['caption'], 'scheduled_publish_time': int(DUE.timestamp())}]
        self.assertEqual(p.facebook_schedule('page', MEDIA, DAY)['status'], 'scheduled')
        form = self.meta.call_args.kwargs['form']
        self.assertEqual(form['video_state'], 'SCHEDULED')
        self.assertEqual(int(form['scheduled_publish_time']), int(DUE.timestamp()))

    def test_no_fb_when_late(self):
        self.clock.return_value = DUE-timedelta(minutes=8)
        self.assertRaises(ValueError, p.facebook_schedule, 'page', MEDIA, DAY)
        self.meta.assert_not_called()

    def test_ig_time_and_claim(self):
        for offset in (-1, 60):
            self.clock.return_value = DUE+timedelta(seconds=offset)
            p.publish_ig({}, DAY, 'ig', 'x')
        self.meta.assert_not_called()
        self.clock.return_value = DUE
        p.publish_ig({}, DAY, 'ig', 'x')
        p.publish_ig({}, DAY, 'ig', 'x')
        self.meta.assert_called_once()
        self.assertEqual(self.meta.call_args.args[1], 'ig/media_publish')
        self.assertEqual(self.entries['ig-published']['status'], 'published')

    def test_ig_timeout(self):
        self.clock.return_value = DUE
        self.meta.side_effect = TimeoutError
        p.publish_ig({}, DAY, 'ig', 'x')
        p.publish_ig({}, DAY, 'ig', 'x')
        self.meta.assert_called_once()
        self.assertEqual(self.entries['ig-published']['status'], 'uncertain')

    def test_lost_claim(self):
        self.clock.return_value = DUE
        self.write.side_effect = RuntimeError('claim already written')
        self.assertRaises(RuntimeError, p.publish_ig, {}, DAY, 'ig', 'x')
        self.meta.assert_not_called()

    def test_meta_outage_does_not_stop_buffer(self):
        self.meta.side_effect = TimeoutError
        p.prepare(DAY, {})
        self.assertEqual(self.entries['facebook']['status'], 'uncertain')
        self.assertEqual(self.entries['instagram']['status'], 'uncertain')
        self.assertEqual(self.graph.call_count, 3)
        self.assertEqual(self.asset.call_count, 1)
        self.entries.pop('prepared')
        p.prepare(DAY, {})
        self.assertEqual(self.meta.call_count, 2)
        self.assertEqual(self.graph.call_count, 3)

    def test_one_blocked_one_unreadable_one_claimed(self):
        def inventory(k, _, day):
            if k == 'tiktok':
                return [{'dueAt': '2026-12-19T16:00:00Z'}]
            if k == 'facebook':
                raise RuntimeError()
            return []
        self.items.side_effect = inventory
        self.entries['claim-youtube'] = {'status': 'uncertain'}
        p.prepare(DAY, {})
        self.assertEqual(self.entries['tiktok']['status'], 'withheld')
        self.assertNotIn('facebook', self.entries)
        self.assertNotIn('youtube', self.entries)
        self.assertEqual(self.entries['pinterest']['status'], 'scheduled')
        self.assertEqual(self.entries['instagram']['phase'], 'container')
        self.assertEqual(self.graph.call_count, 1)
        self.assertEqual(self.meta.call_args.args[1], 'instagram/media')

    def test_old_posts_and_timezones(self):
        self.assertFalse(p.on_day({'timestamp': '2026-12-18T20:59:59+0000'}, DAY))
        self.assertTrue(p.on_day({'timestamp': '2026-12-18T21:00:00+0000'}, DAY))
        self.assertTrue(p.on_day({}, DAY))

    def test_buffer_receipt_is_not_a_publication(self):
        self.items.return_value = [{'id': 'x', 'dueAt': DUE.isoformat(), 'status': 'scheduled'}]
        info = p.confirm('youtube', DEST['youtube'], {'id': 'x'}, MEDIA, DAY)
        self.assertEqual(info['status'], 'scheduled')
        self.items.return_value = [{'id': 'x', 'sentAt': DUE.isoformat(), 'status': 'sent',
                                    'externalLink': 'https://example.org/post'}]
        info = p.confirm('youtube', DEST['youtube'], info, MEDIA, DAY)
        self.assertEqual(info['status'], 'sent')
        self.assertEqual(info['url'], 'https://example.org/post')

    def test_excluded_day(self):
        self.clock.return_value = DUE-timedelta(days=1)
        p.prepare(self.clock.return_value.date(), {})
        p.release()
        p.audit()
        self.meta.assert_not_called()
        self.graph.assert_not_called()
        self.write.assert_not_called()

    def test_ig_release_from_approved_container(self):
        self.clock.return_value = DUE
        self.entries.update(accepted={'status': 'accepted'}, prepared={'status': 'processed'},
                            instagram={'phase': 'container', 'destination': 'ig', 'container': 'ready'})
        self.mock(p.q, 'context', return_value={})
        self.mock(p.check, 'meta_ids', return_value={'instagram': 'ig'})
        self.meta.side_effect = [{'status_code': 'FINISHED'}, {'id': 'receipt'}]
        p.release()
        p.release()
        self.assertEqual(self.meta.call_count, 2)
        self.assertEqual(self.entries['ig-published']['id'], 'receipt')

    def test_ig_does_not_publish_if_destination_changed(self):
        self.clock.return_value = DUE
        self.entries.update(accepted={'status': 'accepted'}, prepared={'status': 'processed'},
                            instagram={'phase': 'container', 'destination': 'ig', 'container': 'ready'})
        self.mock(p.q, 'context', return_value={})
        self.mock(p.check, 'meta_ids', return_value={'instagram': 'different'})
        self.assertRaises(ValueError, p.release)
        self.meta.assert_not_called()

    def test_audit_preserves_ambiguous_status(self):
        self.clock.return_value = DUE+timedelta(minutes=9)
        self.entries.update({'accepted': {'status': 'accepted'}, 'ig-claim': {}, 'claim-tiktok': {'at': 'x'}})
        self.entries['ig-claim'] = {'at': 'x'}
        self.mock(p.q, 'context', return_value={})
        self.mock(p, 'read_episode', return_value=dict(ITEM, hashes={}))
        p.audit()
        self.assertEqual(self.entries['audit']['channels']['tiktok']['status'], 'uncertain')
        self.assertEqual(self.entries['audit']['channels']['instagram']['status'], 'uncertain')
        self.meta.assert_not_called()
        self.graph.assert_not_called()
        self.clock.return_value = DUE+timedelta(minutes=38)
        p.audit()
        self.assertIn('followup', self.entries)
