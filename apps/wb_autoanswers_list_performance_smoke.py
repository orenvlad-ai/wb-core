#!/usr/bin/env python3
"""Latest native rows and every local-feedback filter remain exact and fresh.

The frozen window-query reference is the prior list read, not a worker or a
second interpretation of its status flags. Synthetic stores only.
"""
from contextlib import closing
from datetime import timedelta
import hashlib
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from apps.wb_autoanswers_runtime_test import MutableClock, feedback
from packages.application.wb_autoanswers_runtime import AutoanswersRepository, iso_utc


LATEST_REFERENCE = """
WITH latest_jobs AS (
 SELECT * FROM (SELECT j2.*,ROW_NUMBER() OVER (PARTITION BY feedback_id
 ORDER BY content_version DESC,created_at DESC,processing_key DESC) latest_rank
 FROM sheet_vitrina_v1_wb_autoanswer_jobs j2) WHERE latest_rank=1
), latest_publications AS (
 SELECT * FROM (SELECT p2.*,ROW_NUMBER() OVER (PARTITION BY feedback_id
 ORDER BY created_at DESC,publication_key DESC) latest_rank
 FROM sheet_vitrina_v1_wb_publication_jobs p2) WHERE latest_rank=1
)
"""
REFERENCE_JOIN = 'LEFT JOIN latest_jobs j ON j.feedback_id=f.feedback_id LEFT JOIN latest_publications p ON p.feedback_id=f.feedback_id'
REFERENCE_FIELDS = """
f.*,j.processing_key,j.state processing_state,j.final_route,j.final_reply,j.actual_cost_usd,
j.attempts processing_attempts,j.last_error_code,p.state publication_state,
p.attempts publication_attempts,j.review_reasons_json,
CASE WHEN COALESCE(f.answer_text,'')='' AND COALESCE(json_extract(f.raw_json,'$.state'),'')<>'wbRu'
 AND j.content_version=f.content_version AND j.content_version_hash=f.content_version_hash
 AND (j.state IN ('needs_review','terminal_error','retryable_error','skipped')
 OR (j.state='queued' AND j.attempts>0) OR j.attempts>1
 OR (p.content_version=f.content_version AND p.last_error_code IS NOT NULL))
 AND f.feedback_id IN (SELECT value FROM json_each((SELECT cursor_json
 FROM sheet_vitrina_v1_wb_sync_state WHERE stream_key='wb_feedback_full_unanswered_inventory'
 AND json_extract(cursor_json,'$.coverage_confirmed')=1
 AND julianday(json_extract(cursor_json,'$.completed_at'))>=julianday(?)),'$.feedback_ids'))
 THEN 1 ELSE 0 END priority_unanswered
"""


class LocalListTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory(prefix='autoanswers-list-')
        self.addCleanup(self.temp.cleanup)
        self.clock = MutableClock()
        self.repo = AutoanswersRepository(runtime_dir=Path(self.temp.name), now_factory=self.clock, env={})
        for index in range(36):
            for version in (1, 2):
                row = feedback('f-' + str(index), text='version ' + str(version),
                    answer='existing WB answer' if index % 7 == 0 else '')
                row['productValuation'] = index % 5 + 1
                row['createdDate'] = f'2026-07-{index % 20 + 1:02}T10:00:00Z'
                row['productDetails']['nmId'] = 123 + index % 3
                row['productDetails']['supplierArticle'] = 'SKU-' + str(index % 3)
                if index % 2:
                    row['photoLinks'] = []
                if index % 3 == 0:
                    row['video'] = {'previewImage': 'https://example.invalid/video', 'link': 'https://example.invalid/video.mp4'}
                if index % 11 == 0:
                    row['state'] = 'wbRu'
                self.repo.upsert_feedback(row, source_stream='fixture', run_kind='backfill')
        with self.repo.transaction() as conn:
            for index in range(36):
                if index % 8 == 0:  # A feedback without any native AI job.
                    continue
                fid = 'f-' + str(index)
                for version, bundle in ((1, 'old'), (2, 'a'), (2, 'z')):
                    key = fid + ':' + str(version) + ':' + bundle
                    hash_value = conn.execute('SELECT content_version_hash FROM sheet_vitrina_v1_wb_feedback_versions WHERE feedback_id=? AND content_version=?', (fid, version)).fetchone()[0]
                    state = ('queued', 'processing', 'needs_review', 'approved', 'published',
                             'retryable_error', 'terminal_error', 'skipped')[index % 8]
                    # The old content version is newer by time. Two jobs at the
                    # latest version tie in time; the processing key decides.
                    stamp = '2026-07-20T12:00:00Z' if version == 1 else '2026-07-19T12:00:00Z'
                    conn.execute('''INSERT INTO sheet_vitrina_v1_wb_autoanswer_jobs(
                        processing_key,feedback_id,content_version,content_version_hash,state,
                        trigger_source,bundle_version,evaluation_signature,policy_version,enable_epoch,
                        final_route,final_reply,actual_cost_usd,attempts,available_at,created_at,updated_at,
                        review_reasons_json,last_error_code,result_json)
                        VALUES(?,?,?,?,?,'fixture',?,'fixture','fixture',0,?,?,?,?,?,?,?,?,?,?)''',
                        (key, fid, version, hash_value, state if bundle != 'a' else 'published', bundle,
                         'seller_chat' if index % 2 else 'public_only', None if index % 3 == 0 else '' if index % 3 == 1 else 'reply',
                         '0.03', index % 4, stamp, stamp, stamp, '["fixture"]',
                         'fixture-error' if index % 3 == 0 else None, '{}'))
                    if bundle != 'a' and index % 4 != 0:
                        pub_stamp = '2026-07-21T12:00:00Z' if version == 1 else '2026-07-18T12:00:00Z'
                        conn.execute('''INSERT INTO sheet_vitrina_v1_wb_publication_jobs(
                            publication_key,processing_key,feedback_id,content_version,content_version_hash,
                            exact_reply,normalized_reply_sha256,state,attempts,available_at,created_at,updated_at,last_error_code)
                            VALUES(?,?,?,?,?,'reply','fixture',?,?,?,?,?,?)''',
                            ('p:' + key, key, fid, version, hash_value,
                             ('approved','publishing','published','retryable_error')[index % 4],
                             index % 3, pub_stamp, pub_stamp, pub_stamp, 'fixture-error' if index % 3 == 0 else None))
            conn.execute("UPDATE sheet_vitrina_v1_wb_feedbacks SET created_at_wb=NULL WHERE feedback_id='f-35'")
            for index in range(36):
                conn.execute('UPDATE sheet_vitrina_v1_wb_feedbacks SET content_classification=? WHERE feedback_id=?',
                    (('content_bearing','rating_only','indeterminate')[index % 3], 'f-' + str(index)))
            conn.execute("UPDATE sheet_vitrina_v1_wb_publication_jobs SET created_at='2026-07-21T12:00:00Z' WHERE feedback_id='f-2'")
        self.repo.save_sync_cursor('wb_feedback_full_unanswered_inventory', successful=True,
            cursor={'completed_at': iso_utc(self.clock()), 'coverage_confirmed': True,
                    'remote_count_at_start': 36, 'remote_count_at_end': 36,
                    'feedback_ids': ['f-' + str(i) for i in range(36)]})

    def reference(self, clause='', values=(), *, page=1, size=7):
        where = 'WHERE ' + clause if clause else ''
        with closing(self.repo._connect()) as conn:
            total = conn.execute(LATEST_REFERENCE + f'SELECT COUNT(*) FROM sheet_vitrina_v1_wb_feedbacks f {REFERENCE_JOIN} {where}', values).fetchone()[0]
            rows = conn.execute(LATEST_REFERENCE + f'''SELECT {REFERENCE_FIELDS}
                FROM sheet_vitrina_v1_wb_feedbacks f {REFERENCE_JOIN} {where}
                ORDER BY priority_unanswered DESC,COALESCE(f.created_at_wb,f.first_seen_at) DESC,f.feedback_id DESC LIMIT ? OFFSET ?''',
                (iso_utc(self.clock() - timedelta(minutes=15)), *values, size, (page - 1) * size)).fetchall()
        return [self.repo._feedback_list_item(dict(row)) for row in rows], total

    def cases(self):
        cases = [({}, '', ()),
            ({'rating': 1}, 'f.rating=?', (1,)),
            ({'sku': '124'}, '(CAST(f.nm_id AS TEXT)=? OR f.supplier_article=?)', ('124','124')),
            ({'sku': 'SKU-0'}, '(CAST(f.nm_id AS TEXT)=? OR f.supplier_article=?)', ('SKU-0','SKU-0')),
            ({'unanswered': True}, "COALESCE(f.answer_text,'')='' AND COALESCE(json_extract(f.raw_json,'$.state'),'')<>'wbRu'", ()),
            ({'has_photo': '1'}, 'f.has_photo=1', ()), ({'has_video': True}, 'f.has_video=1', ()),
            ({'needs_review': True}, "j.state='needs_review'", ()), ({'published': True}, "j.state='published'", ()),
            ({'error': True}, "j.state IN ('retryable_error','terminal_error')", ()),
            ({'route': 'seller_chat'}, "j.final_route='seller_chat'", ()),
            ({'status': 'discovered'}, "COALESCE(j.state,f.sync_status)='discovered'", ()),
            ({'date_from': '2026-07-10', 'date_to': '2026-07-17'}, "substr(COALESCE(f.created_at_wb,f.first_seen_at),1,10)>='2026-07-10' AND substr(COALESCE(f.created_at_wb,f.first_seen_at),1,10)<='2026-07-17'", ()),
            ({'rating': 1, 'system_answer': 'error'}, "f.rating=1 AND (j.state IN ('retryable_error','terminal_error') OR p.state IN ('retryable_error','terminal_error'))", ()),
            ({'system_answer': 'publication_queue', 'route': 'seller_chat'}, "p.state IN ('approved','publishing') AND j.final_route='seller_chat'", ())]
        for state in ('queued','processing','needs_review','approved','published','retryable_error','terminal_error','skipped'):
            cases.append(({'status': state}, 'COALESCE(j.state,f.sync_status)=?', (state,)))
        for classification in ('content_bearing','rating_only','indeterminate'):
            cases.append(({'content_classification': classification}, 'f.content_classification=?', (classification,)))
        for name, clause in {
            'created':'j.final_reply IS NOT NULL', 'missing':'j.final_reply IS NULL',
            'awaiting_generation':"(j.processing_key IS NULL OR j.state='queued')", 'processing':"j.state='processing'",
            'needs_review':"j.state='needs_review'", 'ready_publication':"j.state='approved'",
            'publication_queue':"p.state IN ('approved','publishing')", 'published':"p.state='published'",
            'error':"(j.state IN ('retryable_error','terminal_error') OR p.state IN ('retryable_error','terminal_error'))",
        }.items():
            cases.append(({'system_answer': name}, clause, ()))
        return cases

    def test_before_after_every_filter_all_pages_priority_and_native_ties(self):
        before = hashlib.sha256(self.repo.db_path.read_bytes()).hexdigest()
        for filters, clause, values in self.cases():
            for page in (1, 2, 6, 100):
                with self.subTest(filters=filters, page=page):
                    expected, total = self.reference(clause, values, page=page)
                    actual = self.repo.list_feedbacks(filters=filters, page=page, page_size=7)
                    self.assertEqual(actual['items'], expected)
                    self.assertEqual(actual['total'], total)
                    self.assertEqual(actual['has_more'], page * 7 < total)
        self.assertEqual(hashlib.sha256(self.repo.db_path.read_bytes()).hexdigest(), before)
        for filters in ({'has_photo': True}, {'has_video': True}, {'published': True},
                        {'system_answer': 'publication_queue'},
                        *({'content_classification': value} for value in ('content_bearing','rating_only','indeterminate'))):
            self.assertGreater(self.repo.list_feedbacks(filters=filters)['total'], 0, filters)
        for bad in ({'content_classification':'bad'}, {'system_answer':'bad'}):
            with self.assertRaises(ValueError):
                self.repo.list_feedbacks(filters=bad)

    def test_native_commit_and_inventory_expiry_are_visible_on_next_get(self):
        expected, _ = self.reference()
        self.assertTrue(any(item['priority_unanswered'] for item in expected))
        self.clock.advance(16 * 60)
        expected, total = self.reference()
        result = self.repo.list_feedbacks(page_size=7)
        self.assertEqual((result['items'], result['total']), (expected, total))
        self.assertFalse(any(item['priority_unanswered'] for item in result['items']))
        with self.repo.transaction() as conn:
            conn.execute("UPDATE sheet_vitrina_v1_wb_autoanswer_jobs SET state='terminal_error',last_error_code='new-error' WHERE processing_key='f-2:2:z'")
        result = self.repo.list_feedbacks(filters={'error': True}, page_size=100)
        expected, total = self.reference("j.state IN ('retryable_error','terminal_error')", size=100)
        self.assertEqual((result['items'], result['total']), (expected, total))
        self.assertEqual(next(item for item in result['items'] if item['id']=='f-2')['error'], 'new-error')

    def test_page_avoids_copying_large_historical_results_and_uses_native_indexes(self):
        with self.repo.transaction() as conn:
            conn.execute('UPDATE sheet_vitrina_v1_wb_autoanswer_jobs SET result_json=?',
                         (json.dumps({'historical_result': 'x' * 65536}),))
        old_started = perf_counter()
        expected, total = self.reference(size=25)
        old_ms = (perf_counter() - old_started) * 1000
        statements = []
        original = self.repo._connect
        def read_only():
            conn = original()
            conn.execute('PRAGMA query_only=ON')
            conn.set_trace_callback(statements.append)
            return conn
        self.repo._connect = read_only
        new_started = perf_counter()
        actual = self.repo.list_feedbacks(page_size=25)
        new_ms = (perf_counter() - new_started) * 1000
        self.repo._connect = original
        self.assertEqual((actual['items'], actual['total']), (expected, total))
        select = next(sql for sql in statements if 'SELECT f.*' in sql)
        with closing(original()) as conn:
            plan = [row[3] for row in conn.execute('EXPLAIN QUERY PLAN ' + select)]
        self.assertTrue(any('SEARCH j2' in row and 'feedback_id=?' in row for row in plan), plan)
        self.assertTrue(any('SEARCH p2' in row and 'feedback_id=?' in row for row in plan), plan)
        count = next(sql for sql in statements if sql.startswith('SELECT COUNT(*)'))
        self.assertNotIn('autoanswer_jobs', count)
        self.assertNotIn('publication_jobs', count)
        print(f'large historical AI results: former window read {old_ms:.1f} ms -> indexed latest rows {new_ms:.1f} ms; '
              'complete output identical (local witness)')


if __name__ == '__main__':
    unittest.main()
