"""Test della prova di vita conservativa e convergenza del polling (#96)."""
import calendar
import random
from datetime import date, timedelta
from io import StringIO
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from game import scoring
from game.management.commands.check_deaths import polling_candidates
from game.models import Death, League, SiteSettings, Team, TeamMember, WikipediaPerson
from game.person_sync import sync_person_from_entity
from wikidata_api.client import (
    TIME_PRECISION_DAY,
    TIME_PRECISION_MONTH,
    TIME_PRECISION_YEAR,
    conservative_earliest_date,
)

User = get_user_model()


def _make_league(owner, slug, start_date, end_date):
    return League.objects.create(
        name=slug,
        slug=slug,
        owner=owner,
        start_date=start_date,
        end_date=end_date,
        registration_opens=start_date - timedelta(days=30),
        registration_closes=start_date,
    )


def _add_to_league(owner, league, person, *, replaced_by=None):
    team, _ = Team.objects.get_or_create(
        manager=owner,
        league=league,
        defaults={'name': f'Squadra {league.slug}'},
    )
    return TeamMember.objects.create(
        team=team,
        person=person,
        replaced_by=replaced_by,
    )


def _p1317_claim(time_str, precision, *, rank='normal', claim_id='Q1$stmt-1'):
    return {
        'id': claim_id,
        'rank': rank,
        'mainsnak': {
            'snaktype': 'value',
            'datavalue': {
                'type': 'time',
                'value': {'time': time_str, 'precision': precision},
            },
        },
    }


class AliveWatermarkModelTest(TestCase):
    """Persistenza, normalizzazione conservativa e monotonicità del watermark."""

    def setUp(self):
        self.owner = User.objects.create_user('wm-owner', password='x')
        self.person = WikipediaPerson.objects.create(
            wikidata_id='Q960001',
            name_it='Persona Watermark',
        )

    def test_record_alive_evidence_persists_and_normalizes_conservatively(self):
        changed = self.person.record_alive_evidence(
            date(2026, 10, 19),
            precision=WikipediaPerson.ALIVE_PRECISION_MONTH,
            source=WikipediaPerson.ALIVE_SOURCE_WIKIDATA_P1317,
            source_id='Q960001$abc',
        )
        self.assertTrue(changed)
        self.person.refresh_from_db()
        self.assertEqual(self.person.alive_watermark_date, date(2026, 10, 1))
        self.assertEqual(self.person.alive_watermark_precision, WikipediaPerson.ALIVE_PRECISION_MONTH)
        self.assertEqual(self.person.alive_watermark_source, WikipediaPerson.ALIVE_SOURCE_WIKIDATA_P1317)
        self.assertEqual(self.person.alive_watermark_source_id, 'Q960001$abc')

    def test_save_normalizes_month_and_year_precision(self):
        p_month = WikipediaPerson.objects.create(
            wikidata_id='Q960002',
            name_it='Mese',
            alive_watermark_date=date(2026, 9, 25),
            alive_watermark_precision=WikipediaPerson.ALIVE_PRECISION_MONTH,
            alive_watermark_source=WikipediaPerson.ALIVE_SOURCE_MANUAL,
        )
        p_year = WikipediaPerson.objects.create(
            wikidata_id='Q960003',
            name_it='Anno',
            alive_watermark_date=date(2026, 9, 25),
            alive_watermark_precision=WikipediaPerson.ALIVE_PRECISION_YEAR,
            alive_watermark_source=WikipediaPerson.ALIVE_SOURCE_MANUAL,
        )
        self.assertEqual(p_month.alive_watermark_date, date(2026, 9, 1))
        self.assertEqual(p_year.alive_watermark_date, date(2026, 1, 1))

    def test_monotonicity_never_moves_backwards_and_upgrades_precision_on_tie(self):
        # Start with month precision: 2026-10 -> 2026-10-01 (prec 10)
        self.assertTrue(self.person.record_alive_evidence(
            date(2026, 10, 15), precision=10, source='wikidata_p1317', source_id='s1',
        ))
        # Earlier date must not overwrite
        self.assertFalse(self.person.record_alive_evidence(
            date(2026, 9, 20), precision=11, source='wikidata_p1317', source_id='s2',
        ))
        # Same earliest date with same precision must not overwrite
        self.assertFalse(self.person.record_alive_evidence(
            date(2026, 10, 28), precision=10, source='manual', source_id='s3',
        ))
        # Same earliest date (2026-10-01) with higher precision (day=11) upgrades
        self.assertTrue(self.person.record_alive_evidence(
            date(2026, 10, 1), precision=11, source='manual', source_id='s4',
        ))
        self.person.refresh_from_db()
        self.assertEqual(self.person.alive_watermark_date, date(2026, 10, 1))
        self.assertEqual(self.person.alive_watermark_precision, 11)
        self.assertEqual(self.person.alive_watermark_source_id, 's4')

        # Lower precision with same earliest date must not downgrade
        self.assertFalse(self.person.record_alive_evidence(
            date(2026, 10, 1), precision=10, source='wikidata_p1317', source_id='s5',
        ))
        # Sub-year precision (< 9) is rejected
        self.assertFalse(self.person.record_alive_evidence(
            date(2030, 1, 1), precision=8, source='wikidata_p1317', source_id='s6',
        ))
        self.person.refresh_from_db()
        self.assertEqual(self.person.alive_watermark_date, date(2026, 10, 1))
        self.assertEqual(self.person.alive_watermark_precision, 11)


class ClosedLeaguePrecisionTableTest(TestCase):
    """Copre la tabella di precisione conservativa della issue #96 (`end_date = 2026-09-13`)."""

    def setUp(self):
        self.owner = User.objects.create_user('tbl-owner', password='x')
        self.league_end = date(2026, 9, 13)
        self.today = date(2026, 10, 1)
        self.league = _make_league(
            self.owner, 'lega-2026-09', date(2026, 1, 1), self.league_end,
        )

    def _person_with_evidence(self, qid, ev_date, precision):
        person = WikipediaPerson.objects.create(wikidata_id=qid, name_it=f'Persona {qid}')
        _add_to_league(self.owner, self.league, person)
        if ev_date is not None:
            person.record_alive_evidence(
                ev_date,
                precision=precision,
                source=WikipediaPerson.ALIVE_SOURCE_WIKIDATA_P1317,
            )
        return person

    def test_precision_cases_match_conservative_settlement_spec(self):
        cases = [
            # (qid, evidence_date, precision, expected_settled)
            ('Q961001', date(2026, 9, 20), 11, True),   # exact day later -> settled
            ('Q961002', date(2026, 9, 14), 11, True),   # next day -> settled
            ('Q961003', date(2026, 9, 13), 11, False),  # exact end day -> NOT settled
            ('Q961004', date(2026, 10, 1), 10, True),   # 2026-10 -> earliest 2026-10-01 -> settled
            ('Q961005', date(2027, 1, 1), 9, True),     # 2027 -> earliest 2027-01-01 -> settled
            ('Q961006', date(2026, 9, 25), 10, False),  # 2026-09 -> ambiguous same month -> NOT settled
            ('Q961007', date(2026, 12, 31), 9, False),  # 2026 -> ambiguous same year -> NOT settled
            ('Q961008', None, None, False),             # no evidence -> NOT settled
        ]
        persons = []
        for qid, ev_date, prec, expected_settled in cases:
            p = self._person_with_evidence(qid, ev_date, prec)
            persons.append((p, expected_settled))
            self.assertEqual(
                p.is_settled_for_league(self.league, today=self.today),
                expected_settled,
                f'Mismatch for {qid} ({ev_date}, prec={prec})',
            )

        polled_pks = set(
            polling_candidates(today=self.today).values_list('pk', flat=True)
        )
        expected_polled = {p.pk for p, settled in persons if not settled}
        self.assertEqual(polled_pks, expected_polled)

    def test_null_or_subyear_precision_in_db_is_never_dropped(self):
        """Regressione SQL three-valued logic: data presente con precision NULL o < 9 resta in polling."""
        p_null_prec = WikipediaPerson.objects.create(wikidata_id='Q961010', name_it='Null Prec')
        p_decade = WikipediaPerson.objects.create(wikidata_id='Q961011', name_it='Decade Prec')
        _add_to_league(self.owner, self.league, p_null_prec)
        _add_to_league(self.owner, self.league, p_decade)
        WikipediaPerson.objects.filter(pk=p_null_prec.pk).update(
            alive_watermark_date=date(2027, 5, 1), alive_watermark_precision=None,
        )
        WikipediaPerson.objects.filter(pk=p_decade.pk).update(
            alive_watermark_date=date(2027, 5, 1), alive_watermark_precision=8,
        )
        polled = set(polling_candidates(today=self.today).values_list('pk', flat=True))
        self.assertEqual(polled, {p_null_prec.pk, p_decade.pk})


class MultiLeagueAndCheckDeathsConvergenceTest(TestCase):
    """Leghe multiple, leghe attive, ingestion P1317, convergenza e decessi tardivi."""

    def setUp(self):
        self.owner = User.objects.create_user('ml-owner', password='x')
        self.today = timezone.now().date()

    def test_single_watermark_settles_multiple_historical_closed_leagues(self):
        l_2022 = _make_league(self.owner, 'l-2022', self.today - timedelta(days=1200), self.today - timedelta(days=900))
        l_2023 = _make_league(self.owner, 'l-2023', self.today - timedelta(days=800), self.today - timedelta(days=500))
        l_2024 = _make_league(self.owner, 'l-2024', self.today - timedelta(days=400), self.today - timedelta(days=100))
        person = WikipediaPerson.objects.create(wikidata_id='Q962001', name_it='Multi Storica')
        for league in (l_2022, l_2023, l_2024):
            _add_to_league(self.owner, league, person)

        person.record_alive_evidence(
            self.today - timedelta(days=10),
            precision=11,
            source=WikipediaPerson.ALIVE_SOURCE_WIKIDATA_P1317,
        )
        for league in (l_2022, l_2023, l_2024):
            self.assertTrue(person.is_settled_for_league(league, today=self.today))
        self.assertEqual(list(polling_candidates(today=self.today)), [])

    def test_partial_settlement_across_closed_leagues_and_league_flag(self):
        l_old = _make_league(self.owner, 'l-old', self.today - timedelta(days=800), self.today - timedelta(days=500))
        l_mid = _make_league(self.owner, 'l-mid', self.today - timedelta(days=400), self.today - timedelta(days=50))
        person = WikipediaPerson.objects.create(wikidata_id='Q962002', name_it='Parziale')
        _add_to_league(self.owner, l_old, person)
        _add_to_league(self.owner, l_mid, person)

        # Evidence between l_old.end_date and l_mid.end_date settles only l_old
        person.record_alive_evidence(
            self.today - timedelta(days=200),
            precision=11,
            source=WikipediaPerson.ALIVE_SOURCE_WIKIDATA_P1317,
        )
        self.assertTrue(person.is_settled_for_league(l_old, today=self.today))
        self.assertFalse(person.is_settled_for_league(l_mid, today=self.today))
        self.assertEqual(list(polling_candidates(today=self.today)), [person])
        self.assertEqual(list(polling_candidates(league=l_old, today=self.today)), [])
        self.assertEqual(list(polling_candidates(league=l_mid, today=self.today)), [person])

    def test_active_league_still_polled_even_with_watermark_and_no_p1317_sparql_call(self):
        l_active = _make_league(self.owner, 'l-active', self.today - timedelta(days=30), self.today + timedelta(days=30))
        person = WikipediaPerson.objects.create(wikidata_id='Q962003', name_it='Attiva')
        _add_to_league(self.owner, l_active, person)
        person.record_alive_evidence(
            self.today + timedelta(days=400),
            precision=11,
            source=WikipediaPerson.ALIVE_SOURCE_MANUAL,
        )
        self.assertFalse(person.is_settled_for_league(l_active, today=self.today))
        self.assertEqual(list(polling_candidates(today=self.today)), [person])

        with patch('game.management.commands.check_deaths.WikidataClient') as mock_cls:
            instance = mock_cls.return_value
            instance.check_deaths_batch.return_value = []
            call_command('check_deaths', force=True, stdout=StringIO())
            instance.check_deaths_batch.assert_called_once_with(['Q962003'])
            instance.check_alive_evidence_batch.assert_not_called()

    def test_replaced_active_membership_does_not_keep_settled_closed_person_polled(self):
        l_closed = _make_league(self.owner, 'l-cl', self.today - timedelta(days=400), self.today - timedelta(days=100))
        l_active = _make_league(self.owner, 'l-ac', self.today - timedelta(days=30), self.today + timedelta(days=30))
        person = WikipediaPerson.objects.create(wikidata_id='Q962004', name_it='Sostituita')
        replacement_person = WikipediaPerson.objects.create(wikidata_id='Q962005', name_it='Subentrato')
        _add_to_league(self.owner, l_closed, person)
        rep_member = _add_to_league(self.owner, l_active, replacement_person)
        _add_to_league(self.owner, l_active, person, replaced_by=rep_member)

        person.record_alive_evidence(
            self.today - timedelta(days=10),
            precision=11,
            source=WikipediaPerson.ALIVE_SOURCE_WIKIDATA_P1317,
        )
        polled = set(polling_candidates(today=self.today).values_list('wikidata_id', flat=True))
        self.assertEqual(polled, {'Q962005'})

    @patch('game.management.commands.check_deaths.WikidataClient')
    def test_missing_p570_is_not_proof_of_life_and_closed_league_keeps_polling(self, mock_cls):
        l_closed = _make_league(self.owner, 'l-no-p570', self.today - timedelta(days=400), self.today - timedelta(days=100))
        person = WikipediaPerson.objects.create(wikidata_id='Q962006', name_it='Senza Prove')
        _add_to_league(self.owner, l_closed, person)

        instance = mock_cls.return_value
        instance.check_deaths_batch.return_value = []
        instance.check_alive_evidence_batch.return_value = {}

        call_command('check_deaths', force=True, stdout=StringIO())
        person.refresh_from_db()
        self.assertIsNone(person.alive_watermark_date)
        self.assertIsNone(person.alive_watermark_precision)

        # Second run MUST still poll the person
        call_command('check_deaths', force=True, stdout=StringIO())
        self.assertEqual(instance.check_deaths_batch.call_count, 2)

    @patch('game.management.commands.check_deaths.WikidataClient')
    def test_check_deaths_ingests_p1317_and_converges_on_next_run(self, mock_cls):
        l_closed = _make_league(self.owner, 'l-conv', self.today - timedelta(days=400), self.today - timedelta(days=100))
        person = WikipediaPerson.objects.create(wikidata_id='Q962007', name_it='Convergente')
        _add_to_league(self.owner, l_closed, person)

        ev_date = self.today - timedelta(days=10)
        instance = mock_cls.return_value
        instance.check_deaths_batch.return_value = []
        instance.check_alive_evidence_batch.return_value = {
            'Q962007': {
                'date': ev_date,
                'precision': 11,
                'source': WikipediaPerson.ALIVE_SOURCE_WIKIDATA_P1317,
                'source_id': 'Q962007-stmt',
            },
        }

        # Run 1: polls person, ingests P1317 watermark
        call_command('check_deaths', force=True, stdout=StringIO())
        person.refresh_from_db()
        self.assertEqual(person.alive_watermark_date, ev_date)
        self.assertEqual(person.alive_watermark_precision, 11)
        self.assertEqual(instance.check_deaths_batch.call_count, 1)
        instance.check_alive_evidence_batch.assert_called_once_with(['Q962007'])

        # Run 2: person is settled -> no SPARQL call at all, run still recorded healthy
        call_command('check_deaths', force=True, stdout=StringIO())
        self.assertEqual(instance.check_deaths_batch.call_count, 1)
        self.assertIsNotNone(SiteSettings.get().death_check_last_success_at)

    @patch('game.management.commands.check_deaths.WikidataClient')
    def test_dry_run_does_not_persist_p1317_watermark(self, mock_cls):
        l_closed = _make_league(self.owner, 'l-dry', self.today - timedelta(days=400), self.today - timedelta(days=100))
        person = WikipediaPerson.objects.create(wikidata_id='Q962008', name_it='DryRun')
        _add_to_league(self.owner, l_closed, person)

        instance = mock_cls.return_value
        instance.check_deaths_batch.return_value = []
        instance.check_alive_evidence_batch.return_value = {
            'Q962008': {
                'date': self.today - timedelta(days=10),
                'precision': 11,
                'source': WikipediaPerson.ALIVE_SOURCE_WIKIDATA_P1317,
                'source_id': 'Q962008-stmt',
            },
        }
        call_command('check_deaths', force=True, dry_run=True, stdout=StringIO())
        person.refresh_from_db()
        self.assertIsNone(person.alive_watermark_date)

    @patch('game.management.commands.check_deaths.WikidataClient')
    def test_p1317_sparql_error_does_not_fail_check_deaths(self, mock_cls):
        l_closed = _make_league(self.owner, 'l-err', self.today - timedelta(days=400), self.today - timedelta(days=100))
        person = WikipediaPerson.objects.create(wikidata_id='Q962009', name_it='ErrP1317')
        _add_to_league(self.owner, l_closed, person)

        instance = mock_cls.return_value
        instance.check_deaths_batch.return_value = []
        instance.check_alive_evidence_batch.side_effect = RuntimeError('WDQS hiccup')

        call_command('check_deaths', force=True, stdout=StringIO())
        self.assertIsNotNone(SiteSettings.get().death_check_last_success_at)
        self.assertEqual(SiteSettings.get().death_check_consecutive_failures, 0)

    def test_sync_person_from_entity_ingests_p1317_and_ignores_missing_p570(self):
        person = WikipediaPerson.objects.create(wikidata_id='Q962010', name_it='SyncTest')
        client = Mock()
        client.detect_bonuses.return_value = []
        client.detect_age_bonus.return_value = False

        # Missing P570 and no P1317 -> no watermark
        sync_person_from_entity(person, {'name_it': 'SyncTest', 'claims_cache': {}}, client=client)
        person.refresh_from_db()
        self.assertIsNone(person.alive_watermark_date)

        # P1317 with month precision -> conservative watermark persisted
        entity_with_p1317 = {
            'name_it': 'SyncTest',
            'claims_cache': {'P1317': [_p1317_claim('+2026-10-00T00:00:00Z', 10, claim_id='Q962010$p1317')]},
        }
        sync_person_from_entity(person, entity_with_p1317, client=client)
        person.refresh_from_db()
        self.assertEqual(person.alive_watermark_date, date(2026, 10, 1))
        self.assertEqual(person.alive_watermark_precision, 10)
        self.assertEqual(person.alive_watermark_source, WikipediaPerson.ALIVE_SOURCE_WIKIDATA_P1317)
        self.assertEqual(person.alive_watermark_source_id, 'Q962010$p1317')

    def test_late_exact_death_settles_older_leagues_and_scores_matching_league(self):
        l_2024 = _make_league(self.owner, 'l-2024-d', date(2024, 1, 1), date(2024, 12, 31))
        l_2025 = _make_league(self.owner, 'l-2025-d', date(2025, 1, 1), date(2025, 12, 31))
        person = WikipediaPerson.objects.create(wikidata_id='Q962011', name_it='LateDeath')
        tm_2024 = _add_to_league(self.owner, l_2024, person)
        tm_2025 = _add_to_league(self.owner, l_2025, person)

        client = Mock()
        client.detect_bonuses.return_value = []
        client.detect_age_bonus.return_value = False
        entity = {
            'name_it': 'LateDeath',
            'death_date': date(2025, 6, 15),
            'death_year': 2025,
            'claims_cache': {},
        }
        with patch('game.push.broadcast_death_notification'), \
                patch('game.email.broadcast_death_email'):
            death, created = sync_person_from_entity(person, entity, client=client, autoconfirm=True)
        self.assertTrue(created)
        self.assertTrue(death.is_confirmed)
        person.refresh_from_db()
        self.assertEqual(person.alive_watermark_date, date(2025, 6, 15))
        self.assertEqual(person.alive_watermark_precision, 11)
        self.assertTrue(person.is_settled_for_league(l_2024, today=date(2026, 10, 1)))
        self.assertFalse(person.is_settled_for_league(l_2025, today=date(2026, 10, 1)))
        self.assertEqual(scoring.compute_team_total_score(tm_2024.team), 0)
        self.assertEqual(scoring.compute_team_total_score(tm_2025.team), l_2025.base_points)

    def test_year_precision_death_uses_conservative_jan1_not_synthetic_dec31(self):
        l_2025 = _make_league(self.owner, 'l-2025-y', date(2025, 1, 1), date(2025, 12, 31))
        l_2026 = _make_league(self.owner, 'l-2026-y', date(2026, 1, 1), date(2026, 9, 13))
        person = WikipediaPerson.objects.create(wikidata_id='Q962012', name_it='YearOnlyDeath')

        client = Mock()
        client.detect_bonuses.return_value = []
        client.detect_age_bonus.return_value = False
        entity = {
            'name_it': 'YearOnlyDeath',
            'death_date': None,
            'death_year': 2026,
            'claims_cache': {},
        }
        with patch('game.push.broadcast_death_notification'), \
                patch('game.email.broadcast_death_email'):
            sync_person_from_entity(person, entity, client=client, autoconfirm=True)
        person.refresh_from_db()
        self.assertEqual(person.alive_watermark_date, date(2026, 1, 1))
        self.assertEqual(person.alive_watermark_precision, 9)
        self.assertTrue(person.is_settled_for_league(l_2025, today=date(2026, 10, 1)))
        self.assertFalse(person.is_settled_for_league(l_2026, today=date(2026, 10, 1)))
        self.assertEqual(Death.objects.get(person=person).death_date, date(2026, 12, 31))


class AliveEvidencePropertyInvariantsTest(TestCase):
    """Test basati su proprietà (deterministici) per correttezza, monotonicità ed equivalenza SQL."""

    def test_property_conservative_bound_is_sound_and_tight(self):
        rng = random.Random(20260913)
        for _ in range(300):
            year = rng.randint(2015, 2030)
            month = rng.randint(1, 12)
            day = rng.randint(1, calendar.monthrange(year, month)[1])
            raw = date(year, month, day)
            precision = rng.choice([TIME_PRECISION_YEAR, TIME_PRECISION_MONTH, TIME_PRECISION_DAY])
            league_end = date(
                rng.randint(2015, 2030),
                rng.randint(1, 12),
                1,
            ) + timedelta(days=rng.randint(0, 27))

            earliest, norm_prec = conservative_earliest_date(raw, precision)
            self.assertEqual(norm_prec, precision)
            if precision == TIME_PRECISION_DAY:
                interval_start = raw
                interval_end = raw
            elif precision == TIME_PRECISION_MONTH:
                interval_start = date(year, month, 1)
                interval_end = date(year, month, calendar.monthrange(year, month)[1])
            else:
                interval_start = date(year, 1, 1)
                interval_end = date(year, 12, 31)

            # Soundness: earliest > league_end iff EVERY possible date in the
            # precision interval is strictly after league_end.
            settled = earliest > league_end
            all_strictly_after = interval_start > league_end and interval_end > league_end
            exists_on_or_before = interval_start <= league_end
            self.assertEqual(settled, all_strictly_after)
            self.assertEqual(not settled, exists_on_or_before)

    def test_property_watermark_monotonicity_over_random_streams(self):
        rng = random.Random(960913)
        for trial in range(100):
            person = WikipediaPerson(wikidata_id=f'Q97{trial:04d}', name_it='Prop')
            expected_max = None
            prev = None
            for step in range(15):
                raw = date(rng.randint(2018, 2028), rng.randint(1, 12), rng.randint(1, 28))
                precision = rng.choice([7, 8, 9, 10, 11, 12])
                person.record_alive_evidence(
                    raw, precision=precision, source='wikidata_p1317', source_id=f's{step}', save=False,
                )
                norm = conservative_earliest_date(raw, precision)
                if norm is not None and (expected_max is None or norm > expected_max):
                    expected_max = norm
                cur = (
                    (person.alive_watermark_date, person.alive_watermark_precision)
                    if person.alive_watermark_date is not None else None
                )
                if prev is not None:
                    self.assertIsNotNone(cur)
                    self.assertGreaterEqual(cur, prev)
                self.assertEqual(cur, expected_max)
                prev = cur

    def test_property_polling_candidates_sql_matches_python_oracle(self):
        rng = random.Random(20261230)
        owner = User.objects.create_user('prop-owner', password='x')
        today = date(2026, 10, 15)
        leagues = [
            _make_league(owner, f'p-closed-{i}', date(2020 + i, 1, 1), date(2020 + i, 9, 13))
            for i in range(4)
        ] + [
            _make_league(owner, 'p-active', date(2026, 1, 1), date(2026, 12, 31)),
            _make_league(owner, 'p-boundary', date(2026, 1, 1), today),
        ]
        memberships_by_person = {}
        persons = []
        rep_counter = 0
        for idx in range(40):
            person = WikipediaPerson.objects.create(
                wikidata_id=f'Q98{idx:04d}',
                name_it=f'Oracle {idx}',
                is_dead=rng.random() < 0.15,
                data_frozen=rng.random() < 0.15,
            )
            wm_mode = rng.choice(['none', 'day', 'month', 'year', 'null_prec', 'subyear'])
            if wm_mode in ('day', 'month', 'year'):
                prec = {'day': 11, 'month': 10, 'year': 9}[wm_mode]
                ev_date = date(rng.randint(2020, 2027), rng.randint(1, 12), rng.randint(1, 28))
                person.record_alive_evidence(ev_date, precision=prec, source='wikidata_p1317')
            elif wm_mode == 'null_prec':
                WikipediaPerson.objects.filter(pk=person.pk).update(
                    alive_watermark_date=date(2027, 1, 1), alive_watermark_precision=None,
                )
                person.refresh_from_db()
            elif wm_mode == 'subyear':
                WikipediaPerson.objects.filter(pk=person.pk).update(
                    alive_watermark_date=date(2027, 1, 1), alive_watermark_precision=8,
                )
                person.refresh_from_db()

            active_leagues = []
            for league in rng.sample(leagues, rng.randint(0, 3)):
                is_replaced = rng.random() < 0.25
                rep_member = None
                if is_replaced:
                    rep_counter += 1
                    rep_person = WikipediaPerson.objects.create(
                        wikidata_id=f'Q99{rep_counter:04d}',
                        name_it=f'Rep {rep_counter}',
                    )
                    rep_member = _add_to_league(owner, league, rep_person)
                    memberships_by_person[rep_person.pk] = [league]
                    persons.append(rep_person)
                _add_to_league(owner, league, person, replaced_by=rep_member)
                if not is_replaced:
                    active_leagues.append(league)
            memberships_by_person[person.pk] = active_leagues
            persons.append(person)

        for league_filter in [None, leagues[0], leagues[2], leagues[4]]:
            for force in (False, True):
                expected = set()
                for p in persons:
                    if p.is_dead:
                        continue
                    if not force and p.data_frozen:
                        continue
                    scoped_leagues = [
                        l for l in memberships_by_person[p.pk]
                        if league_filter is None or l.pk == league_filter.pk
                    ]
                    if any(not p.is_settled_for_league(l, today=today) for l in scoped_leagues):
                        expected.add(p.pk)
                actual = set(
                    polling_candidates(league=league_filter, force=force, today=today)
                    .values_list('pk', flat=True)
                )
                self.assertEqual(
                    actual, expected,
                    f'SQL vs Oracle mismatch for league={league_filter}, force={force}',
                )
