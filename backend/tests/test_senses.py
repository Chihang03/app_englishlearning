"""Sense/example correctness, independent schedules and legacy preservation."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from datetime import date
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from app import database, migrations
from app.main import app
from app.senses import authored_sense, save_senses


def sense(key, meaning, sentence, target="address", pos="名词", extra=None):
    examples = [{"sentence": sentence, "target_form": target, "translation_cn": None}]
    if extra:
        examples.append({"sentence": extra, "target_form": target, "translation_cn": None})
    return {"key": key,"definition_cn": meaning,"definition_en": None,"part_of_speech":pos,
            "source":"macOS Dictionary","examples":examples}


def catalog():
    return {"format_version":2,"lists":[
        {"id":"cet4","title":"四级","default_selected":True,"source_word_count":1},
        {"id":"cet6","title":"六级","source_word_count":2}],"words":[
        {"word":"address","pronunciation":"address","part_of_speech":"名词","definition_cn":"地址",
         "example_sentence":"Our officers went to the address.",
         "memberships":[{"list_id":"cet4","position":1},{"list_id":"cet6","position":1}],
         "senses":[sense("place","地址","Our officers went to the address.",extra="Please give me your address."),
                   sense("tackle","处理","The problem has been addressed.",target="addressed",pos="动词")]},
        {"word":"bank","pronunciation":"bank","part_of_speech":"名词","definition_cn":"银行",
         "example_sentence":"She went to the bank.","memberships":[{"list_id":"cet6","position":2}],
         "senses":[sense("finance","银行","She went to the bank.",target="bank")]}]}


def legacy_private_word(user_id, data):
    """Seed historical content directly; the retired import API cannot create it."""
    word = {"definition_en": None, "example_translation_cn": None,
            "pronunciation": data["word"], **data}
    with database.connect() as conn:
        cursor = conn.execute(
            """INSERT INTO words(owner_id,word,part_of_speech,definition_cn,
                definition_en,example_sentence,example_translation_cn,pronunciation)
                VALUES(?,?,?,?,?,?,?,?)""",
            (user_id, *(word[key] for key in (
                "word", "part_of_speech", "definition_cn", "definition_en",
                "example_sentence", "example_translation_cn", "pronunciation"))),
        )
        word["id"] = cursor.lastrowid
        save_senses(conn, word["id"], authored_sense(word))
    return word


class SenseLearningTests(unittest.TestCase):
    def setUp(self):
        temporary=tempfile.TemporaryDirectory();self.addCleanup(temporary.cleanup)
        self.directory=Path(temporary.name);self.catalog_path=self.directory/'catalog.json'
        self.catalog_path.write_text(json.dumps(catalog(),ensure_ascii=False))
        for name,value in [("DATA_DIR",self.directory),("DB_PATH",self.directory/'test.db'),
                           ("CURATED_SENSES_PATH",self.directory/'no-seed.json'),("VOCABULARY_CATALOG_PATH",self.catalog_path),
                           ("WORD_FREQUENCIES_PATH",self.directory/'no-frequencies.json')]:
            p=patch.object(database,name,value);p.start();self.addCleanup(p.stop)
        self.client=TestClient(app);self.client.__enter__();self.addCleanup(self.client.__exit__,None,None,None)
        registered=self.client.post('/api/auth/register',json={"username":"learner","password":"test-password-123"})
        self.assertEqual(registered.status_code,200,registered.text);self.uid=registered.json()['user']['id']

    def next(self):
        r=self.client.get('/api/next');self.assertEqual(r.status_code,200,r.text);return r.json()['card']

    def review(self,card,answer):
        return self.client.post('/api/review',json={"word_id":card['id'],"sense_id":card['sense_id'],
            "example_id":card['example_id'],"attempt_id":card['attempt_id'],"user_answer":answer})

    def ready_relearning(self):
        with database.connect() as conn:
            conn.execute("UPDATE relearning_queue SET ready_at='2000-01-01T00:00:00+00:00' WHERE user_id=?",(self.uid,))

    def test_new_dictionary_match_keeps_existing_curated_sense_and_saved_example(self):
        seed = {'word': 'address', 'pronunciation': 'address', 'part_of_speech': '名词',
                'definition_cn': '住址', 'definition_en': None,
                'example_sentence': 'Their address is in London.', 'example_translation_cn': None}
        seed_path = self.directory / 'curated.json'
        seed_path.write_text(json.dumps([seed], ensure_ascii=False))
        with patch.object(database, 'CURATED_SENSES_PATH', seed_path):
            database.init_database()
            with database.connect() as conn:
                original = conn.execute("""SELECT s.id,e.id AS example_id,b.learning_unit_id
                    FROM word_senses s JOIN sense_examples e ON e.sense_id=s.id
                    JOIN learning_unit_senses b ON b.sense_id=s.id
                    WHERE s.sense_key=?""", (authored_sense(seed)[0]['key'],)).fetchone()
                conn.execute("""INSERT INTO sense_srs_state(user_id,sense_id,last_example_id,
                    learning_unit_id,status,next_review_date) VALUES(?,?,?,?,'Reviewing','2099-01-01')""",
                    (self.uid, original['id'], original['example_id'], original['learning_unit_id']))
            updated = catalog()
            updated['words'][0]['senses'][0]['definition_cn'] = '住址'
            self.catalog_path.write_text(json.dumps(updated, ensure_ascii=False))
            database.init_database()
            database.init_database()
            with database.connect() as conn:
                self.assertEqual(conn.execute('SELECT active FROM word_senses WHERE id=?',
                                 (original['id'],)).fetchone()[0], 1)
                self.assertEqual(conn.execute('SELECT active FROM sense_examples WHERE id=?',
                                 (original['example_id'],)).fetchone()[0], 1)
                saved = conn.execute('SELECT * FROM sense_srs_state WHERE user_id=?', (self.uid,)).fetchone()
                self.assertEqual((saved['sense_id'], saved['last_example_id'], saved['learning_unit_id']),
                                 (original['id'], original['example_id'], original['learning_unit_id']))
                self.assertEqual(saved['status'], 'Reviewing')
                self.assertEqual(saved['next_review_date'], '2099-01-01')

    def test_startup_sentence_supplement_updates_the_current_card_without_replacing_it(self):
        from app.chinese_sentences import sync_database
        before = self.next()
        self.assertIsNone(before['example_translation_cn'])
        supplement = self.directory / 'sentences.json'
        supplement.write_text(json.dumps({'format_version': 1, 'entries': [{
            'word': 'address', 'sense_key': 'place', 'sentence': before['example_sentence'],
            'target_form': before['answer_form'], 'expected_definition_en': None,
            'expected_part_of_speech': '名词', 'translation_cn': '我们的警员去了那个地址。',
        }]}, ensure_ascii=False))
        with patch.object(database, 'sync_sentence_translations', side_effect=lambda db, **kwargs:
                          sync_database(db, supplement, **kwargs)):
            database.init_database(force_sync=True)
        after = self.next()
        self.assertEqual(after['example_translation_cn'], '我们的警员去了那个地址。')
        for field in ('sense_id', 'example_id', 'attempt_id', 'answer_form', 'status'):
            self.assertEqual(before[field], after[field])

    def test_glosses_survive_sentence_release_catalog_refresh_and_restart(self):
        from app.chinese_glosses import sync_database as sync_glosses
        from app.chinese_sentences import sync_database as sync_sentences
        raw=catalog();word=raw['words'][0];word['definition_cn']='';word['definition_en']='a postal location'
        word['senses'][0]['definition_cn']='';word['senses'][0]['definition_en']='a postal location'
        self.catalog_path.write_text(json.dumps(raw));database.seed_vocabulary_catalog()
        before=self.next()
        self.assertEqual(before['definition_cn'],'')
        glosses=self.directory/'glosses.json';sentences=self.directory/'sentences.json'
        glosses.write_text(json.dumps({'format_version':1,'entries':[{
            'word':'address','sense_key':'place','expected_definition_en':'a postal location',
            'expected_part_of_speech':'名词','definition_cn':'地址'}]}))
        sentences.write_text(json.dumps({'format_version':1,'entries':[{
            'word':'address','sense_key':'place','expected_definition_en':'a postal location',
            'expected_part_of_speech':'名词','sentence':before['example_sentence'],
            'target_form':before['answer_form'],'translation_cn':'我们的警员去了那个地址。'}]}))
        with patch.object(database,'sync_gloss_translations',side_effect=lambda db,**kw:sync_glosses(db,glosses,**kw)), \
             patch.object(database,'sync_sentence_translations',side_effect=lambda db,**kw:sync_sentences(db,sentences,**kw)):
            # Restore a previously seeded database even when its fingerprint has not changed.
            database.init_database()
            restored=self.next()
            self.assertEqual(restored['definition_cn'],'地址')
            self.assertEqual(restored['example_translation_cn'],'我们的警员去了那个地址。')
            raw['lists'][0]['description']='A new release changes catalog metadata.'
            self.catalog_path.write_text(json.dumps(raw));database.seed_vocabulary_catalog()
            with database.connect() as conn:
                self.assertEqual(conn.execute('SELECT definition_cn FROM words WHERE id=?',(before['id'],)).fetchone()[0],'地址')
                self.assertEqual(conn.execute('SELECT definition_cn FROM word_senses WHERE id=?',(before['sense_id'],)).fetchone()[0],'地址')
            database.init_database();database.init_database()
            after=self.next()
        for field in ('sense_id','example_id','attempt_id','status','definition_cn','example_translation_cn'):
            self.assertEqual(restored[field],after[field])
        self.assertEqual(before['attempt_id'],after['attempt_id'])

    def test_blank_catalog_gloss_is_kept_only_when_meaning_and_pos_are_unchanged(self):
        raw=catalog();word=raw['words'][0];word['senses'][0]['definition_en']='a postal location'
        self.catalog_path.write_text(json.dumps(raw));database.seed_vocabulary_catalog()
        raw['words'][0]['senses'][0]['definition_cn']=''
        self.catalog_path.write_text(json.dumps(raw));database.seed_vocabulary_catalog()
        with database.connect() as conn:
            self.assertEqual(conn.execute("SELECT definition_cn FROM word_senses WHERE sense_key='place'").fetchone()[0],'地址')
        raw['words'][0]['senses'][0]['definition_en']='a different meaning'
        self.catalog_path.write_text(json.dumps(raw));database.seed_vocabulary_catalog()
        with database.connect() as conn:
            self.assertEqual(conn.execute("SELECT definition_cn FROM word_senses WHERE sense_key='place'").fetchone()[0],'')

    def test_vocabulary_list_progress_counts_exposure_overlap_and_all_mature_senses(self):
        def lists(client=None):
            response=(client or self.client).get('/api/word-lists')
            self.assertEqual(response.status_code,200,response.text)
            return {item['list_id']:item for item in response.json()['lists']}
        initial=lists()
        self.assertEqual((initial['cet4']['word_count'],initial['cet6']['word_count']),(1,2))
        self.assertEqual(initial['cet4']['learned_word_count'],0)
        first=self.next()  # Seeing a card counts even before submitting an answer.
        exposed=lists()
        self.assertEqual(exposed['cet4']['learned_word_count'],1)
        self.assertEqual(exposed['cet6']['learned_word_count'],1)
        self.review(first,'bad')
        self.assertEqual(lists()['cet4']['learned_word_count'],1)
        with database.connect() as conn:
            conn.execute("UPDATE sense_srs_state SET status='Mature' WHERE user_id=?",(self.uid,))
        self.assertEqual(lists()['cet4']['mastered_word_count'],0)  # Another meaning remains unlearned.
        with database.connect() as conn:
            conn.execute("""INSERT INTO sense_srs_state(user_id,sense_id,next_review_date,status)
                SELECT ?,id,'2099-01-01','Reviewing' FROM word_senses WHERE sense_key='tackle'""",(self.uid,))
        self.assertEqual(lists()['cet4']['mastered_word_count'],0)  # Entering review is not long-term mastery.
        with database.connect() as conn:
            conn.execute("UPDATE sense_srs_state SET status='Mature' WHERE user_id=?",(self.uid,))
        mature=lists()
        self.assertEqual(mature['cet4']['mastered_word_count'],1)
        self.assertEqual(mature['cet6']['mastered_word_count'],1)
        self.client.patch('/api/settings',json={'selected_word_list_ids':[]})
        unselected=lists()['cet4']
        self.assertFalse(unselected['selected'])
        self.assertEqual((unselected['learned_word_count'],unselected['mastered_word_count']),(1,1))
        with TestClient(app) as other:
            other.post('/api/auth/register',json={'username':'other','password':'test-password-123'})
            other_list=lists(other)['cet4']
            self.assertEqual((other_list['learned_word_count'],other_list['mastered_word_count']),(0,0))

    def test_vocabulary_list_progress_keeps_legacy_exposure_and_excludes_archived_words(self):
        with database.connect() as conn:
            bank=conn.execute("SELECT id FROM words WHERE word='bank'").fetchone()[0]
            conn.execute("""INSERT INTO review_history(user_id,word_id,review_time,user_answer,is_correct)
                VALUES(?,?,'2000-01-01T00:00:00+00:00','bad',0)""",(self.uid,bank))
        items={item['list_id']:item for item in self.client.get('/api/word-lists').json()['lists']}
        self.assertEqual(items['cet6']['learned_word_count'],1)
        self.assertEqual(items['cet4']['learned_word_count'],0)
        with database.connect() as conn:
            conn.execute('UPDATE word_senses SET active=0 WHERE word_id=?',(bank,))
        items={item['list_id']:item for item in self.client.get('/api/word-lists').json()['lists']}
        self.assertEqual((items['cet6']['word_count'],items['cet6']['learned_word_count']),(1,0))

    def test_matching_hint_and_independent_sense_progress(self):
        first=self.next();self.assertEqual(first['definition_cn'],'地址');self.assertNotIn('处理',first['definition_cn'])
        response=self.review(first,'address');self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(response.json()['other_senses'][0]['definition_cn'],'处理')
        second=self.next();self.assertEqual(second['definition_cn'],'处理');self.assertFalse(second['is_new_word'])
        self.assertIn('_______',second['cloze_sentence']);self.assertNotIn('addressed',second['cloze_sentence'])
        self.assertFalse(self.review(second,'address').json()['is_correct'])
        with database.connect() as conn:
            states=conn.execute('SELECT sense_id,correct_count,wrong_count FROM sense_srs_state ORDER BY sense_id').fetchall()
            self.assertEqual((states[0]['correct_count'],states[0]['wrong_count']),(1,0))
            self.assertEqual((states[1]['correct_count'],states[1]['wrong_count']),(0,1))
        self.assertTrue(self.review(second,'addressed').json()['is_correct'])
        stats=self.client.get('/api/stats').json();self.assertEqual(stats['total_learned'],1)
        self.assertEqual(stats['learned_senses'],2);self.assertEqual(stats['mastered'],0)
        self.assertEqual(stats['today_success_senses'],1);self.assertEqual(stats['pending_relearning_senses'],0)
        self.ready_relearning()
        self.assertEqual(self.client.get('/api/stats').json()['pending_relearning_senses'],1)
        retry=self.next();self.assertTrue(retry['is_relearning']);self.assertFalse(retry['needs_correction'])
        self.assertNotEqual(retry['attempt_id'],second['attempt_id'])
        response=self.review(retry,'addressed').json();self.assertTrue(response['is_independent'])
        stats=self.client.get('/api/stats').json()
        self.assertEqual(stats['mastered'],1);self.assertEqual(stats['today_success_senses'],2)
        self.assertEqual(stats['today_success'],1);self.assertEqual(stats['pending_relearning'],0)

    def test_revealed_answer_survives_refresh_and_correction_does_not_advance_srs(self):
        card=self.next()
        failed=self.review(card,'bad').json();self.assertEqual(failed['outcome'],'incorrect')
        database.init_database()
        resumed=self.next()
        self.assertEqual(resumed['attempt_id'],card['attempt_id']);self.assertEqual(resumed['example_id'],card['example_id'])
        self.assertTrue(resumed['needs_correction'])
        corrected=self.review(resumed,'address').json()
        self.assertEqual(corrected['outcome'],'corrected');self.assertFalse(corrected['is_independent'])
        self.assertEqual(corrected['srs_state']['status'],'Learning')
        self.assertEqual(corrected['srs_state']['correct_count'],0)
        self.assertEqual(corrected['srs_state']['interval_days'],0)
        self.assertEqual(corrected['srs_state']['easiness_factor'],failed['srs_state']['easiness_factor'])
        stats=self.client.get('/api/stats').json()
        self.assertEqual(stats['today_learning'],2);self.assertEqual(stats['today_accuracy'],50)
        self.assertEqual(stats['today_independent_accuracy'],0);self.assertEqual(stats['today_success'],0)

    def test_other_due_reviews_before_relearning_and_relearning_before_new_senses(self):
        first=self.next();self.review(first,'address')
        second=self.next();self.review(second,'addressed')
        self.client.patch('/api/settings',json={'selected_word_list_ids':['cet6']})
        with database.connect() as conn:
            conn.execute("UPDATE sense_srs_state SET next_review_date='2000-01-01'")
            conn.execute("UPDATE review_history SET review_time='2000-01-01T00:00:00+00:00'")
        first=self.next();self.review(first,'bad');self.review(first,'address')
        self.ready_relearning()
        other=self.next();self.assertEqual(other['sense_id'],second['sense_id'])
        self.assertFalse(other['is_relearning']);self.review(other,'addressed')
        retry=self.next();self.assertEqual(retry['sense_id'],first['sense_id'])
        self.assertTrue(retry['is_relearning']);self.assertEqual(retry['example_id'],first['example_id'])
        self.review(retry,'address')
        self.assertEqual(self.next()['word'],'bank')

    def test_only_pending_word_waits_at_least_twenty_minutes(self):
        card=self.next();self.review(card,'');self.review(card,'address')
        self.client.patch('/api/settings',json={'selected_word_list_ids':[]})
        waiting=self.client.get('/api/next').json()
        self.assertIsNone(waiting['card']);self.assertGreater(waiting['retry_after_seconds'],0)
        self.assertGreaterEqual(waiting['retry_after_seconds'],1200)
        self.assertLessEqual(waiting['retry_after_seconds'],1201)
        self.ready_relearning()
        retry=self.next();self.assertEqual(retry['sense_id'],card['sense_id'])
        self.assertFalse(retry['needs_correction'])

    def test_new_senses_can_continue_during_twenty_minute_wait(self):
        card=self.next();self.review(card,'bad');self.review(card,'address')
        next_card=self.next();self.assertNotEqual(next_card['sense_id'],card['sense_id'])
        self.assertFalse(next_card['is_relearning'])

    def test_due_counts_follow_exact_relearning_time_and_regular_review_dates(self):
        card=self.next();self.review(card,'bad');self.review(card,'address')
        self.client.patch('/api/settings',json={'selected_word_list_ids':['cet6']})
        with database.connect() as conn:
            conn.execute("UPDATE relearning_queue SET ready_at='2030-01-02T00:20:00+00:00' WHERE user_id=?",(self.uid,))
            # Normal SRS reviews still use their calendar due date, even with no mistakes.
            conn.execute("""INSERT INTO sense_srs_state(user_id,sense_id,next_review_date,status)
                SELECT ?,id,'2030-01-02','Reviewing' FROM word_senses WHERE sense_key='finance'""",(self.uid,))
        from app import sense_learning
        with patch('app.main.user_today',return_value=date(2030,1,2)), \
             patch('app.main.today_in',return_value=date(2030,1,2)), \
             patch.object(sense_learning,'utc_now_iso',return_value='2030-01-02T00:19:59+00:00'):
            before=self.client.get('/api/stats').json()
            for key in ('pending_relearning','pending_relearning_senses','learning_due','due_lapses'):
                self.assertEqual(before[key],0,key)
            self.assertEqual((before['due_review'],before['due_senses']),(1,1))
            self.assertEqual(before['next_relearning_at'],'2030-01-02T00:20:00+00:00')
            regular=self.next();self.assertEqual(regular['word'],'bank')
            self.assertEqual(regular['remaining_today'],1)
            self.review(regular,'bank')
        with patch('app.main.user_today',return_value=date(2030,1,2)), \
             patch('app.main.today_in',return_value=date(2030,1,2)), \
             patch.object(sense_learning,'utc_now_iso',return_value='2030-01-02T00:20:00+00:00'):
            due=self.client.get('/api/stats').json()
            for key in ('pending_relearning','pending_relearning_senses','learning_due','due_lapses','due_review','due_senses'):
                self.assertEqual(due[key],1,key)
            self.assertIsNone(due['next_relearning_at'])
            retry=self.next();self.assertEqual(retry['sense_id'],card['sense_id'])
            self.assertTrue(retry['is_relearning']);self.assertEqual(retry['remaining_today'],1)
            self.review(retry,'address')
            after=self.client.get('/api/stats').json()
            self.assertEqual((after['pending_relearning'],after['due_review']),(0,0))

    def test_failed_relearning_moves_to_tail_and_does_not_disappear_on_next_day(self):
        first=self.next();self.review(first,'bad');self.review(first,'address')
        with database.connect() as conn:
            pair=conn.execute("SELECT s.id AS sense_id,e.id AS example_id,s.word_id FROM word_senses s JOIN sense_examples e ON e.sense_id=s.id WHERE s.sense_key='tackle'").fetchone()
        # A compatibility client can also create a second pending sense.
        self.client.post('/api/review',json={**dict(pair),'user_answer':'bad'})
        self.client.post('/api/review',json={**dict(pair),'user_answer':'addressed'})
        with database.connect() as conn:
            conn.execute("UPDATE relearning_queue SET queued_at='2000-01-01T00:00:00+00:00' WHERE sense_id=?",(first['sense_id'],))
        self.ready_relearning()
        retry=self.next();self.assertEqual(retry['sense_id'],first['sense_id'])
        self.review(retry,'bad');self.review(retry,'address');self.ready_relearning()
        with patch('app.main.user_today',return_value=date(2099,1,1)):
            next_day=self.next();self.assertEqual(next_day['sense_id'],pair['sense_id'])
            self.assertTrue(next_day['is_relearning'])
        self.assertEqual(self.client.get('/api/stats').json()['pending_relearning_senses'],2)

    def test_duplicate_round_and_second_success_cannot_advance_twice(self):
        card=self.next();response=self.review(card,'address').json()
        self.assertTrue(response['is_independent']);self.assertEqual(response['srs_state']['correct_count'],1)
        self.assertEqual(self.review(card,'address').status_code,409)
        self.assertEqual(self.client.post('/api/review',json={'word_id':card['id'],'sense_id':card['sense_id'],
            'example_id':card['example_id'],'user_answer':'address'}).status_code,409)
        with database.connect() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM review_history').fetchone()[0],1)
            self.assertEqual(conn.execute('SELECT correct_count FROM sense_srs_state').fetchone()[0],1)

    def test_concurrent_devices_share_one_round_and_only_one_success(self):
        with ThreadPoolExecutor(max_workers=2) as workers:
            cards=list(workers.map(lambda _: self.next(),range(2)))
            self.assertEqual(cards[0]['attempt_id'],cards[1]['attempt_id'])
            responses=list(workers.map(lambda card: self.review(card,'address'),cards))
        self.assertEqual(sorted(r.status_code for r in responses),[200,409])
        self.assertEqual(self.client.get('/api/stats').json()['today_learning'],1)

    def test_compatibility_client_cannot_turn_correction_into_independent_success(self):
        card=self.next()
        payload={'word_id':card['id'],'sense_id':card['sense_id'],'example_id':card['example_id']}
        self.client.post('/api/review',json={**payload,'user_answer':'bad'})
        corrected=self.client.post('/api/review',json={**payload,'user_answer':'address'}).json()
        self.assertEqual(corrected['outcome'],'corrected')
        self.assertEqual(self.client.post('/api/review',json={**payload,'user_answer':'address'}).status_code,409)

    def test_attempt_id_is_bound_to_user_and_example(self):
        card=self.next()
        with database.connect() as conn:
            other_example=conn.execute('SELECT id FROM sense_examples WHERE sense_id=? AND id!=?',(card['sense_id'],card['example_id'])).fetchone()[0]
        mismatched={**card,'example_id':other_example}
        self.assertEqual(self.review(mismatched,'address').status_code,409)
        with TestClient(app) as other:
            other.post('/api/auth/register',json={'username':'other','password':'test-password-123'})
            payload={'word_id':card['id'],'sense_id':card['sense_id'],'example_id':card['example_id'],
                     'attempt_id':card['attempt_id'],'user_answer':'address'}
            self.assertEqual(other.post('/api/review',json=payload).status_code,409)
            self.assertEqual(other.get('/api/stats').json()['pending_relearning'],0)
        self.assertEqual(self.client.get('/api/stats').json()['today_learning'],0)

    def test_local_midnight_resets_success_count_and_allows_next_days_srs_step(self):
        self.client.patch('/api/auth/me',json={'timezone':'Asia/Shanghai'})
        with patch('app.main.user_today',return_value=date(2026,1,1)), \
             patch('app.main.today_in',return_value=date(2026,1,1)), \
             patch('app.sense_learning.utc_now_iso',return_value='2026-01-01T15:59:59+00:00'):
            card=self.next();self.review(card,'address')
            self.assertEqual(self.client.get('/api/stats').json()['today_success'],1)
            self.assertEqual(self.review(card,'address').status_code,409)
        # Force this card due to isolate the local-day boundary from the
        # model's first interval (which would otherwise be eight days).
        with database.connect() as conn:
            conn.execute("UPDATE sense_srs_state SET next_review_date='2026-01-02' WHERE sense_id=?",(card['sense_id'],))
        with patch('app.main.user_today',return_value=date(2026,1,2)), \
             patch('app.main.today_in',return_value=date(2026,1,2)), \
             patch('app.sense_learning.utc_now_iso',return_value='2026-01-01T16:00:01+00:00'):
            self.assertEqual(self.client.get('/api/stats').json()['today_success'],0)
            card=self.next();response=self.review(card,'address').json()
            self.assertEqual(response['srs_state']['correct_count'],2)
            self.assertEqual(response['srs_state']['next_review_date'],'2026-01-10')
            self.assertEqual(response['memory']['confirmations'],1)  # Only two seconds apart.
            self.assertEqual(self.client.get('/api/stats').json()['today_success'],1)

    def test_fixed_sentence_and_due_reviews_survive_list_switch(self):
        first=self.next();self.review(first,'address')
        self.client.patch('/api/settings',json={'selected_word_list_ids':[]})
        with database.connect() as conn:
            conn.execute("UPDATE sense_srs_state SET next_review_date='2000-01-01' WHERE sense_id=?",(first['sense_id'],))
        second=self.next();self.assertEqual(second['sense_id'],first['sense_id'])
        self.assertEqual(second['example_id'],first['example_id']);self.assertEqual(second['definition_cn'],'地址')

    def test_new_sense_prefers_headword_and_shows_nonbase_form_hint(self):
        first=self.next();self.review(first,'address')
        changed=self.next()
        self.assertEqual(changed['answer_form'],'addressed')
        self.assertEqual(changed['answer_form_label'],'过去式／过去分词')
        self.review(changed,'addressed')
        with database.connect() as conn:
            conn.execute("""INSERT INTO sense_examples(sense_id,sentence,target_form,source)
                VALUES(?,'We must address this problem.','address','test')""",(changed['sense_id'],))
        # Another learner has not seen this meaning and should start with its
        # headword example, while the existing learner keeps the original one.
        with TestClient(app) as other:
            other.post('/api/auth/register',json={'username':'forms','password':'test-password-123'})
            card=other.get('/api/next').json()['card']
            other.post('/api/review',json={'word_id':card['id'],'sense_id':card['sense_id'],
                'example_id':card['example_id'],'attempt_id':card['attempt_id'],'user_answer':'address'})
            base=other.get('/api/next').json()['card']
            self.assertEqual(base['sense_id'],changed['sense_id'])
            self.assertEqual(base['answer_form'],'address');self.assertIsNone(base['answer_form_label'])
        with database.connect() as conn:
            conn.execute("UPDATE sense_srs_state SET next_review_date='2000-01-01' WHERE user_id=? AND sense_id=?",
                (self.uid,changed['sense_id']))
        self.assertEqual(self.next()['example_id'],changed['example_id'])

    def test_archived_fixed_example_gets_one_active_replacement(self):
        first=self.next();self.review(first,'address')
        with database.connect() as conn:
            conn.execute('UPDATE sense_examples SET active=0 WHERE id=?',(first['example_id'],))
            conn.execute("UPDATE sense_srs_state SET next_review_date='2000-01-01' WHERE user_id=?",(self.uid,))
        replacement=self.next()
        self.assertNotEqual(replacement['example_id'],first['example_id'])
        self.review(replacement,'address')
        with database.connect() as conn:
            conn.execute("UPDATE sense_srs_state SET next_review_date='2000-01-01' WHERE user_id=?",(self.uid,))
        self.assertEqual(self.next()['example_id'],replacement['example_id'])

    def test_v13_pins_earliest_exposure_and_preserves_history(self):
        first=self.next();self.review(first,'address')
        with database.connect() as conn:
            alternate=conn.execute('SELECT id FROM sense_examples WHERE sense_id=? AND id!=?',
                (first['sense_id'],first['example_id'])).fetchone()[0]
            # Simulate an earlier issued, unanswered card followed by rotation.
            conn.execute("""INSERT INTO study_attempts(id,user_id,sense_id,example_id,created_at,completed_at)
                VALUES('first-ever',?,?,?,'2000-01-01T00:00:00+00:00','2000-01-01T00:01:00+00:00')""",
                (self.uid,first['sense_id'],alternate))
            before=[tuple(r) for r in conn.execute('SELECT * FROM review_history')]
            conn.execute('DROP TABLE user_sense_examples');conn.execute('PRAGMA user_version=12')
        migrations.run_migrations(database.DB_PATH)
        with database.connect() as conn:
            fixed=conn.execute('SELECT example_id FROM user_sense_examples WHERE user_id=? AND sense_id=?',
                (self.uid,first['sense_id'])).fetchone()[0]
            self.assertEqual(fixed,alternate)
            self.assertEqual(before,[tuple(r) for r in conn.execute('SELECT * FROM review_history')])
            self.assertEqual(conn.execute('PRAGMA foreign_key_check').fetchall(),[])
        self.assertTrue(list(self.directory.glob('test.db.bak-v12*')))

    def test_cet6_does_not_repeat_completed_cet4_senses(self):
        self.review(self.next(),'address');self.review(self.next(),'addressed')
        self.assertIsNone(self.next())
        self.client.patch('/api/settings',json={'selected_word_list_ids':['cet6']})
        next_card=self.next();self.assertEqual(next_card['word'],'bank');self.assertTrue(next_card['is_new_word'])
        stats=self.client.get('/api/stats').json();self.assertEqual(stats['new_words'],1);self.assertEqual(stats['new_senses'],1)

    def test_example_cannot_be_submitted_for_another_sense(self):
        first=self.next()
        with database.connect() as conn:
            other=conn.execute("SELECT id FROM word_senses WHERE sense_key='tackle'").fetchone()[0]
        result=self.client.post('/api/review',json={'word_id':first['id'],'sense_id':other,'example_id':first['example_id'],'user_answer':'address'})
        self.assertEqual(result.status_code,404)
        with database.connect() as conn:self.assertEqual(conn.execute('SELECT COUNT(*) FROM review_history').fetchone()[0],0)
        self.assertEqual(self.client.post('/api/review',json={'word_id':first['id'],'user_answer':'address'}).status_code,422)

    def test_legacy_private_words_remain_learnable_isolated_and_preserved(self):
        data={'word':'custom','part_of_speech':'名词','definition_cn':'习惯','example_sentence':'This is an old custom.'}
        saved=legacy_private_word(self.uid,data)
        self.client.patch('/api/settings',json={'selected_word_list_ids':[]})
        card=self.next();self.assertEqual(card['word'],'custom')
        reviewed=self.review(card,'custom')
        self.assertEqual(reviewed.status_code,200,reviewed.text)
        self.assertTrue(reviewed.json()['is_independent'])
        tables=('words','word_senses','sense_examples','sense_srs_state',
                'adaptive_memory','review_history','user_sense_examples')
        with database.connect() as conn:
            columns={table:','.join(row[1] for row in conn.execute(f'PRAGMA table_info({table})')
                                   if row[1]!='lexical_unit_id') for table in tables}
            before={table:[tuple(row) for row in conn.execute(f'SELECT {columns[table]} FROM {table} ORDER BY rowid')]
                    for table in tables}
        database.init_database()
        with database.connect() as conn:
            for table in tables:
                self.assertEqual([tuple(row) for row in conn.execute(f'SELECT {columns[table]} FROM {table} ORDER BY rowid')],before[table],table)
            self.assertEqual(conn.execute('SELECT identity_status FROM lexical_units WHERE word_id=?', (saved['id'],)).fetchone()[0], 'legacy')
        self.assertTrue(self.client.get('/api/dictionary/custom').json()['available'])
        with TestClient(app) as other:
            other.post('/api/auth/register',json={'username':'other','password':'test-password-123'})
            result=other.post('/api/review',json={'word_id':saved['id'],
                'sense_id':card['sense_id'],'example_id':card['example_id'],'user_answer':'custom'})
            self.assertEqual(result.status_code,404)
            self.assertFalse(other.get('/api/dictionary/custom').json()['available'])

    def test_retired_import_routes_reject_all_payloads_without_learning_data_writes(self):
        self.review(self.next(),'address')
        data={'word':'custom','part_of_speech':'名词','definition_cn':'习惯','example_sentence':'This is an old custom.'}
        tables=('words','word_senses','sense_examples','sense_srs_state',
                'adaptive_memory','review_history','study_attempts','user_sense_examples')
        with database.connect() as conn:
            before={table:[tuple(row) for row in conn.execute(f'SELECT * FROM {table} ORDER BY rowid')]
                    for table in tables}
        with TestClient(app) as anonymous:
            for client in (self.client,anonymous):
                for path,valid in (('/api/words',data),('/api/words/import',[data])):
                    for payload in (valid,{}, {'words':[data]}):
                        response=client.post(path,json=payload)
                        self.assertEqual(response.status_code,410,response.text)
                        self.assertEqual(response.json(),{'detail':'用户自导入功能已停用'})
                        self.assertEqual(response.headers['cache-control'],'no-store')
                    malformed=client.post(path,content='{',headers={'Content-Type':'application/json'})
                    self.assertEqual(malformed.status_code,410,malformed.text)
        with database.connect() as conn:
            for table in tables:
                self.assertEqual([tuple(row) for row in conn.execute(f'SELECT * FROM {table} ORDER BY rowid')],before[table],table)
        schema=self.client.get('/openapi.json').json()
        self.assertNotIn('/api/words',schema['paths'])
        self.assertNotIn('/api/words/import',schema['paths'])
        self.assertNotIn('WordInput',schema['components']['schemas'])

    def test_reimport_keeps_ids_history_and_archives_removed_senses(self):
        first=self.next();self.review(first,'address')
        before=self.client.get('/api/stats').json()['learned_senses']
        database.init_database();self.assertEqual(self.client.get('/api/stats').json()['learned_senses'],before)
        updated=catalog();updated['words'][0]['senses']=updated['words'][0]['senses'][1:]
        self.catalog_path.write_text(json.dumps(updated));database.seed_vocabulary_catalog()
        with database.connect() as conn:
            old=conn.execute('SELECT active FROM word_senses WHERE id=?',(first['sense_id'],)).fetchone()
            self.assertEqual(old[0],0);self.assertEqual(conn.execute('SELECT COUNT(*) FROM review_history').fetchone()[0],1)
            self.assertEqual(conn.execute('PRAGMA foreign_key_check').fetchall(),[])
        self.assertEqual(self.next()['definition_cn'],'处理')

    def test_archived_open_round_does_not_block_remaining_senses(self):
        first=self.next()
        updated=catalog();updated['words'][0]['senses']=updated['words'][0]['senses'][1:]
        self.catalog_path.write_text(json.dumps(updated));database.seed_vocabulary_catalog()
        second=self.next();self.assertEqual(second['definition_cn'],'处理')
        with database.connect() as conn:
            self.assertIsNotNone(conn.execute('SELECT completed_at FROM study_attempts WHERE id=?',(first['attempt_id'],)).fetchone()[0])

    def test_rare_wile_senses_remain_in_dictionary_but_are_not_learned(self):
        wile={"word":"wile","pronunciation":"waɪl","part_of_speech":"名词","definition_cn":"诡计",
            "example_sentence":"she didn't employ any feminine wiles to capture his attention.",
            "memberships":[{"list_id":"cet4","position":2}],"senses":[
                sense("en:m_en_gbus1159030.006","诡计","she didn't employ any feminine wiles to capture his attention.",target="wiles"),
                {**sense("en:m_en_gbus1159040.002","糟糕的","he was wile when he was young.",target="wile",pos="形容词"),"learning_enabled":False},
                {**sense("en:m_en_gbus1159040.003","糟糕的","losing the final was a wile blow.",target="wile",pos="形容词"),"learning_enabled":False},
                {**sense("en:m_en_gbus1159040.005","非常","this old boy was wile pleased.",target="wile",pos="副词"),"learning_enabled":False}
            ]}
        updated=catalog();updated['lists'][0]['source_word_count']=2;updated['lists'][0]['word_count']=2
        updated['words'].append(wile);self.catalog_path.write_text(json.dumps(updated,ensure_ascii=False))
        database.seed_vocabulary_catalog()
        with database.connect() as conn:
            rows=conn.execute("SELECT sense_key,active,learning_enabled FROM word_senses WHERE word_id=(SELECT id FROM words WHERE word='wile') ORDER BY position").fetchall()
            self.assertEqual([(r['active'],r['learning_enabled']) for r in rows],[(1,1),(1,0),(1,0),(1,0)])
        card=self.next();self.assertEqual(card['word'],'address')
        with database.connect() as conn:
            conn.execute("UPDATE user_vocabulary_lists SET selected=0 WHERE user_id=? AND list_id='cet4'",(self.uid,))
            conn.execute("UPDATE user_vocabulary_lists SET selected=1 WHERE user_id=? AND list_id='cet4'",(self.uid,))
            conn.execute("UPDATE sense_srs_state SET status='Mature' WHERE user_id=?",(self.uid,))
        # Address has two still-eligible senses; finish them before wile's remaining one.
        next_card=self.next()
        while next_card['word']=='address':
            self.review(next_card,next_card['answer_form']);next_card=self.next()
        self.assertEqual((next_card['word'],next_card['definition_cn']),('wile','诡计'))


class LegacySenseMigrationTests(unittest.TestCase):
    def test_v5_upgrade_preserves_schedules_and_history_and_queues_learning_senses(self):
        with tempfile.TemporaryDirectory() as t:
            path=Path(t)/'v5.db'
            with closing(sqlite3.connect(path)) as conn, conn:
                conn.row_factory=sqlite3.Row
                for migrate in (migrations._migrate_to_v1,migrations._migrate_to_v2,
                                migrations._migrate_to_v3,migrations._migrate_to_v4,migrations._migrate_to_v5):
                    migrate(conn)
                conn.execute("INSERT INTO users VALUES(1,'original','original-hash','Asia/Shanghai','old')")
                conn.execute("INSERT INTO words(id,word,part_of_speech,definition_cn,example_sentence) VALUES(1,'address','名词','地址','Our officers went to the address.')")
                from app.senses import save_senses
                # This fixture intentionally predates the administrator override tables.
                with patch('app.senses.override_values', return_value={}), patch('app.senses.overridden_example_id', return_value=None):
                    save_senses(conn,1,catalog()['words'][0]['senses'])
                conn.execute("""INSERT INTO sense_srs_state(user_id,sense_id,review_count,correct_count,wrong_count,next_review_date,status)
                    VALUES(1,1,3,0,2,'2026-01-01','Learning'),(1,2,4,4,0,'2026-12-01','Reviewing')""")
                conn.execute("""INSERT INTO review_history(user_id,word_id,sense_id,example_id,review_time,user_answer,is_correct)
                    VALUES(1,1,1,1,'2026-01-01T00:00:00+00:00','address',1)""")
                conn.execute('PRAGMA user_version=5')
            migrations.run_migrations(path);migrations.run_migrations(path)
            with closing(sqlite3.connect(path)) as conn:
                self.assertEqual(conn.execute('PRAGMA user_version').fetchone()[0],migrations.SCHEMA_VERSION)
                self.assertEqual(conn.execute('SELECT sense_id FROM relearning_queue').fetchall(),[(1,)])
                self.assertEqual(conn.execute('SELECT correct_count,status,next_review_date FROM sense_srs_state ORDER BY sense_id').fetchall(),
                                 [(0,'Learning','2026-01-01'),(4,'Reviewing','2026-12-01')])
                self.assertEqual(conn.execute('SELECT user_answer,is_correct,is_independent,is_first_attempt FROM review_history').fetchall(),
                                 [('address',1,None,None)])
                self.assertEqual(conn.execute('PRAGMA foreign_key_check').fetchall(),[])
            self.assertEqual(len(list(Path(t).glob('v5.db.bak-v5-*'))),1)

    def test_only_exact_old_example_inherits_schedule(self):
        with tempfile.TemporaryDirectory() as t:
            folder=Path(t);path=folder/'legacy.db';source=folder/'catalog.json';source.write_text(json.dumps(catalog()))
            conn=sqlite3.connect(path);conn.row_factory=sqlite3.Row
            migrations._migrate_to_v1(conn);migrations._migrate_to_v2(conn);migrations._migrate_to_v3(conn);migrations._migrate_to_v4(conn)
            conn.execute("INSERT INTO users VALUES(1,'original','original-hash','Asia/Shanghai','old')")
            conn.execute("INSERT INTO words(id,owner_id,word,part_of_speech,definition_cn,example_sentence) VALUES(1,NULL,'address','名词','地址；处理','Our officers went to the address.')")
            conn.execute("INSERT INTO words(id,owner_id,word,part_of_speech,definition_cn,example_sentence) VALUES(2,NULL,'bank','名词','银行','An unmatched bank example.')")
            for wid in (1,2):
                conn.execute("INSERT INTO srs_state(user_id,word_id,review_count,correct_count,next_review_date,status) VALUES(1,?,8,8,'2099-01-01','Mature')",(wid,))
                conn.execute("INSERT INTO review_history(user_id,word_id,review_time,user_answer,is_correct) VALUES(1,?,'old','old-answer',1)",(wid,))
            conn.execute('PRAGMA user_version=4');conn.commit();conn.close()
            with patch.object(database,'DATA_DIR',folder),patch.object(database,'DB_PATH',path),patch.object(database,'CURATED_SENSES_PATH',folder/'missing'),patch.object(database,'VOCABULARY_CATALOG_PATH',source):
                database.init_database();database.init_database()
                with database.connect() as conn:
                    states=conn.execute('SELECT s.sense_key,p.status FROM sense_srs_state p JOIN word_senses s ON s.id=p.sense_id').fetchall()
                    self.assertEqual([tuple(s) for s in states],[('place','Mature')])
                    self.assertEqual(conn.execute('SELECT COUNT(*) FROM srs_state').fetchone()[0],2)
                    self.assertEqual(conn.execute('SELECT COUNT(*) FROM review_history').fetchone()[0],2)
                    self.assertIsNone(conn.execute('SELECT sense_id FROM review_history WHERE word_id=2').fetchone()[0])
                    self.assertEqual(conn.execute('SELECT password_hash FROM users').fetchone()[0],'original-hash')
                    self.assertEqual(conn.execute('PRAGMA foreign_key_check').fetchall(),[])
            backup=list(folder.glob('legacy.db.bak-v4-*'));self.assertEqual(len(backup),1)
