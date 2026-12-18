import unittest
from datetime import date, timedelta
from unittest.mock import patch
import os
import cloud_check as checks
import cloud_queue as q
from cloud_protocol import (FIRST, when, validate, validate_manifest, eligible, can_launch,
                            check_url, encrypt, decrypt)

DAY = date(2026, 12, 19)
EXAMPLE = {'episode': str(DAY) + '-test', 'qc_passed': True,
           'title': 'Can you see it?', 'caption': 'Which knight? Follow for more. #Chess #Fork #Tactics',
           'publish_at': when(DAY).isoformat()}


class Guards(unittest.TestCase):
    def test_time(self):
        self.assertEqual(when(DAY).astimezone(checks.UTC).hour, 16)
        self.assertFalse(can_launch(when(DAY)-timedelta(seconds=1), DAY))
        self.assertTrue(can_launch(when(DAY), DAY))
        self.assertFalse(can_launch(when(DAY)+timedelta(seconds=60), DAY))
        self.assertFalse(can_launch(when(DAY), DAY+timedelta(days=1)))

    def test_qc(self):
        validate(EXAMPLE, DAY)
        for delta in [{'qc_passed': False}, {'qc_passed': 1}, {'caption': ''}, {'title': 'x'*101},
                      {'episode': '2026-12-18-test'}, {'publish_at': str(DAY)+'T18:00:00+03:00'},
                      {'platform_copy': {'other': EXAMPLE}}]:
            with self.assertRaises(ValueError):
                validate({**EXAMPLE, **delta}, DAY)

    def test_duplicates(self):
        statuses = ['submitted', 'uncertain', 'scheduled', 'published', 'sent']
        state = {'channels': {k: {'status': s} for k, s in zip(checks.CHANNELS, statuses)}}
        self.assertEqual(eligible(state), [])
        self.assertRaises(ValueError, eligible, {'dispatch': {}})
        self.assertEqual(eligible({'channels': {'tiktok': {'status': 'uncertain'}}}),
                         ['youtube', 'pinterest', 'facebook', 'instagram'])

    def test_migration(self):
        self.assertEqual(FIRST, DAY)
        self.assertFalse(can_launch(when(DAY-timedelta(days=1)), DAY-timedelta(days=1)))

    def test_provider(self):
        check_url('https://res.cloudinary.com/unit/video/upload/v10/demo/reel.mp4', 'unit', 'video', 'demo/reel')
        for url in ['http://example.org', 'https://res.cloudinary.com/unit/video/upload/v10/other/reel.mp4',
                    'https://res.cloudinary.com.evil.example/unit/video/upload/v10/demo/reel.mp4']:
            self.assertRaises(ValueError, check_url, url, 'unit', 'video', 'demo/reel')

    def test_seal(self):
        key = os.urandom(32)
        obj = encrypt(key, EXAMPLE, 'message')
        self.assertEqual(EXAMPLE, decrypt(key, obj, 'message'))
        self.assertRaises(Exception, decrypt, key, obj, 'other-day')
        self.assertRaises(Exception, decrypt, os.urandom(32), obj, 'message')

    def test_dispatch_is_never_a_release(self):
        with patch.dict(os.environ, {'GITHUB_REPOSITORY': q.REPO,'GITHUB_REF':'refs/heads/main',
                                     'GITHUB_EVENT_NAME': 'workflow_dispatch'}), patch('sys.argv',['q','release']):
            self.assertRaises(ValueError, q.main)

    def test_wrong_account(self):
        with patch.dict(os.environ, {'BUFFER_API_KEY': 'fake'}), patch.object(checks, 'graphql',
                return_value={'account': {'email': 'another@example.org'}}):
            self.assertRaises(ValueError, checks.buffer_ids, {})
        with patch.dict(os.environ, {'META_PAGE_ACCESS_TOKEN': 'fake'}), patch.object(checks, 'meta_request',
                return_value={'id': '999'}):
            self.assertRaises(ValueError, checks.meta_ids, {})

    def test_no_overwrite(self):
        with patch.object(q, 'github') as api:
            q.save('ledger/reel-2026-12-19/lock.json', {'run': 1})
            self.assertNotIn('sha', api.call_args.args[1])

    def test_no_credentials_in_ticket(self):
        with patch.object(q,'cloudinary_credentials',return_value=('demo','12340000','test-password')):
            ctx=q.context(DAY)
            out=q.ticket(ctx,when(DAY),False)
            for private in ('test-password','12340000','demo',ctx['slug']):
                self.assertNotIn(private,str(out))

    def test_not_the_same_slot(self):
        with patch.object(q,'cloudinary_credentials',return_value=('demo','12340000','test-password')):
            self.assertNotEqual(q.context(DAY, True)['slug'],q.context(DAY, False)['slug'])
            self.assertNotEqual(q.context(DAY)['key'],q.context(DAY+timedelta(days=1))['key'])

