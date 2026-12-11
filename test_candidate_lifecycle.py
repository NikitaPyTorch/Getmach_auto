"""Candidate lifecycle and isolated parallel-category checks against a fake site."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier, Event
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

import bot_store
from bot_service import account_key, run_applications
from main import GetmatchError, LOCAL, demo_offers
from search_config import category_matches, level_matches, load_config
from test_telegram_bot import PROFILE, Response


class CandidateSite:
    def __init__(self, profile_id, offers, *, barrier=None):
        self.profile = {**PROFILE, 'id': profile_id,
                        'skills': [{'name': name} for name in ('Python', 'Go', 'C#', 'Java', 'Linux')]}
        self.offers = offers
        self.posts = []
        self.barrier = barrier

    def get(self, url, *, params=None, **kwargs):
        path = urlsplit(url).path
        if path == '/api/profiles':
            return Response(self.profile)
        if path == '/api/auth/me':
            return Response({**self.profile, 'id': f'auth-{self.profile["id"]}', 'already_applied': False})
        if path == '/api/offers':
            if self.barrier:
                self.barrier.wait(timeout=3)
            return Response({'offers': self.offers,
                             'meta': {'offset': 0, 'limit': 20, 'total': len(self.offers)}})
        raise AssertionError(path)

    def post(self, url, *, multipart, **kwargs):
        self.posts.append((urlsplit(url).path, multipart['cover_letter']))
        return Response({'application_id': f'confirmed-{len(self.posts)}'})


def offer(vacancy_id, title, description):
    return {**demo_offers()[0], 'id': vacancy_id, 'url': f'/vacancies/{vacancy_id}-test',
            'position': title, 'offer_description': description, 'skills_objects': []}


class CandidateLifecycleTests(unittest.TestCase):
    def setUp(self):
        LOCAL.mkdir(exist_ok=True)
        folder = Path(self.enterContext(TemporaryDirectory(dir=LOCAL)))
        self.enterContext(patch.object(bot_store, 'BOT_DIR', folder / 'telegram'))
        self.ledger = folder / 'attempts.sqlite3'
        self.enterContext(patch.object(Event, 'wait', return_value=False))

    def add(self, site, category, level='middle'):
        cid = bot_store.save_link(42, account_key(site.profile), None, f'Test {site.profile["id"]}')
        bot_store.save_category(42, cid, category, level)
        bot_store.save(42, 'letter', f'Letter {site.profile["id"]}', candidate_id=cid)
        return cid

    def run_candidate(self, site, cid):
        return run_applications(site, bot_store.settings(42, cid), Event(), self.ledger)

    def test_two_accounts_delete_readd_other_category_preserves_application_history(self):
        offers = [offer(101, 'Middle Python Developer', 'Python'),
                  offer(102, 'Middle Backend Engineer', 'Python, Go'),
                  offer(201, 'Middle Golang Developer', 'Go')]
        first, second = CandidateSite(7, offers), CandidateSite(8, offers)
        ids = [self.add(site, 'python') for site in (first, second)]
        for site, cid in zip((first, second), ids):
            with self.subTest(stage='initial', account=site.profile['id']):
                result = self.run_candidate(site, cid)
                self.assertEqual(result['applied'], 2)
                self.assertEqual(result['errors'], [])
                self.assertEqual({path for path, _ in site.posts},
                                 {'/api/offers/101/apply', '/api/offers/102/apply'})
        for cid in ids:
            bot_store.delete_candidate(42, cid)
            with self.assertRaises(ValueError):
                bot_store.settings(42, cid)
        self.assertEqual(bot_store.candidates(42), [])
        with bot_store.connection() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM candidate_categories').fetchone()[0], 0)
        new_ids = [self.add(site, 'go') for site in (first, second)]
        self.assertTrue(min(new_ids) > max(ids))
        for site, cid in zip((first, second), new_ids):
            with self.subTest(stage='readded', account=site.profile['id']):
                site.posts.clear()
                result = self.run_candidate(site, cid)
                self.assertEqual(result['applied'], 1)
                self.assertEqual(site.posts, [('/api/offers/201/apply', f'Letter {site.profile["id"]}')])
                self.assertEqual(bot_store.settings(42, cid)['category'], 'go')
                self.assertEqual(self.run_candidate(site, cid)['applied'], 0)
                self.assertEqual(len(site.posts), 1)
        with closing(sqlite3.connect(self.ledger)) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM attempts WHERE status="sent"').fetchone()[0], 6)
            self.assertEqual(db.execute('SELECT COUNT(DISTINCT account) FROM attempts').fetchone()[0], 2)

    def test_independent_categories_can_search_and_send_concurrently(self):
        # A barrier inside GET /offers fails if the two categories are serialized.
        barrier = Barrier(2)
        offers = [offer(101, 'Middle Python Developer', 'Python'),
                  offer(201, 'Middle Golang Developer', 'Go')]
        sites = [CandidateSite(7, offers, barrier=barrier), CandidateSite(8, offers, barrier=barrier)]
        ids = [self.add(site, category) for site, category in zip(sites, ('python', 'go'))]
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda pair: self.run_candidate(*pair), zip(sites, ids)))
        self.assertEqual([result['applied'] for result in results], [1, 1])
        self.assertEqual([result['errors'] for result in results], [[], []])
        self.assertEqual(sites[0].posts, [('/api/offers/101/apply', 'Letter 7')])
        self.assertEqual(sites[1].posts, [('/api/offers/201/apply', 'Letter 8')])

    def test_all_five_categories_with_each_requested_level(self):
        titles = {'python': ('Python Developer', 'Python'), 'go': ('Golang Developer', 'Go'),
                  'devops': ('DevOps Engineer', 'Linux'), 'dotnet': ('C# Developer', 'C#'),
                  'aqa_java': ('QA Automation Engineer', 'Java')}
        for index, (category, (title, stack)) in enumerate(titles.items()):
            offers = [offer(100 + n, f'{level.title()} {title}', stack)
                      for n, level in enumerate(('junior', 'middle', 'senior'))]
            site = CandidateSite(index + 20, offers)
            for n, level in enumerate(('junior', 'middle', 'senior')):
                with self.subTest(category=category, level=level):
                    cid = self.add(site, category, level)
                    result = self.run_candidate(site, cid)
                    self.assertEqual(result['applied'], 1)
                    self.assertEqual(result['level_rejected'], 2)
                    self.assertEqual(result['errors'], [])
                    self.assertEqual(site.posts[-1][0], f'/api/offers/{100 + n}/apply')

    def test_dotnet_does_not_match_ml_or_data_roles_and_validation_rejects_bad_concurrency(self):
        config = load_config()
        for title in ('ML Engineer', 'Machine Learning Engineer', 'Data Engineer'):
            with self.subTest(title=title):
                self.assertFalse(category_matches({'position': title, 'offer_description': '.NET, C#'},
                                                  'dotnet', config))
        for concurrency in (0, 5, True, '2'):
            config['batch_concurrency'] = concurrency
            path = self.ledger.with_name('invalid-config.json')
            path.write_text(json.dumps(config), encoding='utf-8')
            with self.assertRaises(GetmatchError):
                load_config(path)

    def test_go_free_text_avoids_english_verb_but_accepts_title_and_skill_tags(self):
        config = load_config()
        for description in ('We go further with Python.', 'We go to conferences.',
                            'Go-to-market strategy', 'We use Python. <a href="/go">More</a>'):
            with self.subTest(description=description):
                self.assertFalse(category_matches({'position': 'Backend Engineer',
                                                    'offer_description': description}, 'go', config))
        for description in ('Go, PostgreSQL', 'golang, Redis', 'GOLANG', '<b>Go</b> services'):
            with self.subTest(description=description):
                self.assertTrue(category_matches({'position': 'Backend Engineer',
                                                   'offer_description': description}, 'go', config))
        self.assertTrue(category_matches({'position': 'Backend Engineer', 'skills_objects': [{'name': 'go'}]},
                                          'go', config))
        self.assertTrue(category_matches({'position': 'go developer'}, 'go', config))


if __name__ == '__main__':
    unittest.main()
