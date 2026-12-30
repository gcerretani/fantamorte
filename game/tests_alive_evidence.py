"""Test della prova di vita conservativa e convergenza del polling (#96)."""
import calendar
import random
from datetime import date, timedelta
from io import StringIO
from unittest.mock import Mock, patch

from django.contrib.admin.sites import AdminSite
from django.contrib.auth import get_user_model
from django.contrib.messages.storage.fallback import FallbackStorage
from django.core.management import call_command
from django.test import RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone

from game import scoring
from game.admin import DeathAdmin, WikidataPersonAdmin
from game.management.commands.check_deaths import (
    polling_candidates,
    unsettled_closed_candidates,
)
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


def _time_claim(time_str, precision, *, rank='normal', claim_id='Q1$stmt-1', qualifiers=None):
    claim = {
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
    if qualifiers is not None:
        claim['qualifiers'] = qualifiers
    return claim


_p1317_claim = _time_claim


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

    def test_save_precision_only_update_fields_persists_normalized_date(self):
        """Regressione #2: salvare solo `alive_watermark_precision` normalizza anche la data su DB."""
        league = _make_league(
            self.owner, 'lega-prec-upd', date(2026, 1, 1), date(2026, 9, 13),
        )
        person = WikipediaPerson.objects.create(
            wikidata_id='Q960004',
            name_it='Precision Only',
            alive_watermark_date=date(2026, 9, 25),
            alive_watermark_precision=WikipediaPerson.ALIVE_PRECISION_DAY,
            alive_watermark_source=WikipediaPerson.ALIVE_SOURCE_MANUAL,
        )
        _add_to_league(self.owner, league, person)

        caller_fields = ['alive_watermark_precision']
        person.alive_watermark_precision = WikipediaPerson.ALIVE_PRECISION_YEAR
        person.save(update_fields=caller_fields)
        self.assertEqual(caller_fields, ['alive_watermark_precision'])  # caller list not mutated

        person.refresh_from_db()
        self.assertEqual(person.alive_watermark_date, date(2026, 1, 1))
        self.assertEqual(person.alive_watermark_precision, WikipediaPerson.ALIVE_PRECISION_YEAR)
        today = date(2026, 10, 1)
        self.assertFalse(person.is_settled_for_league(league, today=today))
        self.assertIn(person.pk, set(polling_candidates(today=today).values_list('pk', flat=True)))

        # Also works when update_fields is passed as a tuple
        person.alive_watermark_date = date(2026, 9, 25)
        person.alive_watermark_precision = WikipediaPerson.ALIVE_PRECISION_MONTH
        person.save(update_fields=('alive_watermark_precision',))
        person.refresh_from_db()
        self.assertEqual(person.alive_watermark_date, date(2026, 9, 1))
        self.assertEqual(person.alive_watermark_precision, WikipediaPerson.ALIVE_PRECISION_MONTH)

    def test_future_dated_evidence_is_rejected_and_raw_future_db_value_does_not_settle(self):
        """Regressione #3: date future non sono prova di vita e non risolvono leghe concluse."""
        today = date(2026, 10, 1)
        league = _make_league(
            self.owner, 'lega-future-rej', date(2026, 1, 1), date(2026, 9, 13),
        )
        _add_to_league(self.owner, league, self.person)

        for future_date, prec in (
            (date(2026, 10, 2), 11),
            (date(2026, 11, 1), 10),
            (date(2027, 1, 1), 9),
        ):
            self.assertFalse(
                self.person.record_alive_evidence(
                    future_date, precision=prec, source='wikidata_p1317', today=today,
                ),
            )
        self.person.refresh_from_db()
        self.assertIsNone(self.person.alive_watermark_date)

        # Even if a future date is forced into the DB, neither Python nor SQL settles the league
        WikipediaPerson.objects.filter(pk=self.person.pk).update(
            alive_watermark_date=date(2027, 1, 1),
            alive_watermark_precision=9,
        )
        self.person.refresh_from_db()
        self.assertFalse(self.person.is_settled_for_league(league, today=today))
        self.assertIn(self.person.pk, set(polling_candidates(today=today).values_list('pk', flat=True)))

    def test_stale_instance_record_alive_evidence_cannot_overwrite_newer_db_watermark(self):
        """Regressione #4: scritture da istanze stale non regrediscono il watermark su DB."""
        today = date(2026, 12, 30)
        stale = WikipediaPerson.objects.get(pk=self.person.pk)
        self.assertTrue(
            self.person.record_alive_evidence(
                date(2026, 10, 15), precision=11, source='wikidata_p1317', source_id='oct', today=today,
            ),
        )
        self.assertFalse(
            stale.record_alive_evidence(
                date(2026, 9, 20), precision=11, source='wikidata_p1317', source_id='sep', today=today,
            ),
        )
        # DB keeps October and stale instance refreshes its watermark fields to October
        self.person.refresh_from_db()
        self.assertEqual(self.person.alive_watermark_date, date(2026, 10, 15))
        self.assertEqual(self.person.alive_watermark_source_id, 'oct')
        self.assertEqual(stale.alive_watermark_date, date(2026, 10, 15))
        self.assertEqual(stale.alive_watermark_source_id, 'oct')

    def test_unrelated_full_save_from_stale_instance_preserves_db_watermark_and_provenance(self):
        """Un save completo su istanza stale non sovrascrive un watermark avanzato su DB."""
        today = date(2026, 12, 30)
        league = _make_league(self.owner, 'lega-stale-save', date(2026, 1, 1), date(2026, 9, 13))
        _add_to_league(self.owner, league, self.person)

        # Case A: stale instance loaded when watermark was None
        stale_null = WikipediaPerson.objects.get(pk=self.person.pk)
        self.person.record_alive_evidence(
            date(2026, 10, 15),
            precision=11,
            source=WikipediaPerson.ALIVE_SOURCE_WIKIDATA_P1317,
            source_id='Q960001$oct',
            today=today,
        )
        stale_null.name_it = 'Admin Edit 1'
        stale_null.data_frozen = True
        stale_null.save()
        # Repeat unrelated save on the same stale instance
        stale_null.occupation = 'Scrittore'
        stale_null.save()

        self.person.refresh_from_db()
        self.assertEqual(self.person.name_it, 'Admin Edit 1')
        self.assertEqual(self.person.occupation, 'Scrittore')
        self.assertTrue(self.person.data_frozen)
        self.assertEqual(self.person.alive_watermark_date, date(2026, 10, 15))
        self.assertEqual(self.person.alive_watermark_precision, 11)
        self.assertEqual(self.person.alive_watermark_source, WikipediaPerson.ALIVE_SOURCE_WIKIDATA_P1317)
        self.assertEqual(self.person.alive_watermark_source_id, 'Q960001$oct')
        self.assertTrue(self.person.is_settled_for_league(league, today=today))

        # Case B: stale instance loaded when watermark was October, DB advances to November
        stale_oct = WikipediaPerson.objects.get(pk=self.person.pk)
        self.person.record_alive_evidence(
            date(2026, 11, 20),
            precision=11,
            source=WikipediaPerson.ALIVE_SOURCE_WIKIDATA_P1317,
            source_id='Q960001$nov',
            today=today,
        )
        stale_oct.name_it = 'Admin Edit 2'
        stale_oct.save()
        self.person.refresh_from_db()
        self.assertEqual(self.person.name_it, 'Admin Edit 2')
        self.assertEqual(self.person.alive_watermark_date, date(2026, 11, 20))
        self.assertEqual(self.person.alive_watermark_source_id, 'Q960001$nov')

    def test_full_save_modifying_watermark_routes_through_monotonic_updater(self):
        """Un save completo che modifica i campi watermark passa dall'updater monotono."""
        today = date(2026, 12, 30)
        stale = WikipediaPerson.objects.get(pk=self.person.pk)
        self.person.record_alive_evidence(
            date(2026, 10, 15), precision=11, source='wikidata_p1317', source_id='oct', today=today,
        )

        # Downgrading to September via full save() is rejected and syncs instance to October
        stale.alive_watermark_date = date(2026, 9, 20)
        stale.alive_watermark_precision = 11
        stale.alive_watermark_source = 'manual'
        stale.alive_watermark_source_id = 'sep'
        stale.save()
        self.person.refresh_from_db()
        self.assertEqual(self.person.alive_watermark_date, date(2026, 10, 15))
        self.assertEqual(self.person.alive_watermark_source_id, 'oct')
        self.assertEqual(stale.alive_watermark_date, date(2026, 10, 15))

        # Clearing to None via full save() is rejected and preserves DB watermark
        stale.alive_watermark_date = None
        stale.save()
        self.person.refresh_from_db()
        self.assertEqual(self.person.alive_watermark_date, date(2026, 10, 15))
        self.assertEqual(stale.alive_watermark_date, date(2026, 10, 15))

        # Advancing to strictly newer November via full save() succeeds atomically
        stale.alive_watermark_date = date(2026, 11, 1)
        stale.alive_watermark_precision = 11
        stale.alive_watermark_source = 'manual'
        stale.alive_watermark_source_id = 'nov'
        stale.save()
        self.person.refresh_from_db()
        self.assertEqual(self.person.alive_watermark_date, date(2026, 11, 1))
        self.assertEqual(self.person.alive_watermark_source_id, 'nov')

    def test_deferred_watermark_full_save_does_not_overwrite_db_watermark(self):
        """Un'istanza caricata con `only(...)` (watermark deferred) preserva il DB al save()."""
        today = date(2026, 12, 30)
        deferred = WikipediaPerson.objects.only('name_it').get(pk=self.person.pk)
        self.person.record_alive_evidence(
            date(2026, 10, 15), precision=11, source='wikidata_p1317', source_id='oct', today=today,
        )
        deferred.name_it = 'Deferred Save'
        deferred.save()
        self.person.refresh_from_db()
        self.assertEqual(self.person.name_it, 'Deferred Save')
        self.assertEqual(self.person.alive_watermark_date, date(2026, 10, 15))
        self.assertEqual(self.person.alive_watermark_source_id, 'oct')

    def test_partial_refresh_of_deferred_field_preserves_unsaved_watermark_edits(self):
        """Accedere a un campo deferred (es. `claims_cache`) non deve marcare come salvato un watermark modificato."""
        deferred = WikipediaPerson.objects.defer('claims_cache').get(pk=self.person.pk)
        deferred.alive_watermark_date = date(2026, 10, 15)
        deferred.alive_watermark_precision = 11
        deferred.alive_watermark_source = WikipediaPerson.ALIVE_SOURCE_MANUAL
        deferred.alive_watermark_source_id = 'pending-edit'

        # Accessing deferred claims_cache triggers refresh_from_db(fields=['claims_cache'])
        _ = deferred.claims_cache
        # Explicit partial refresh of another unrelated field must also preserve unsaved watermark edits
        deferred.refresh_from_db(fields=['name_it'])

        deferred.save()
        self.person.refresh_from_db()
        self.assertEqual(self.person.alive_watermark_date, date(2026, 10, 15))
        self.assertEqual(self.person.alive_watermark_precision, 11)
        self.assertEqual(self.person.alive_watermark_source, WikipediaPerson.ALIVE_SOURCE_MANUAL)
        self.assertEqual(self.person.alive_watermark_source_id, 'pending-edit')

        # Full refresh_from_db() reloads and snapshots the DB state cleanly
        deferred.alive_watermark_date = date(2026, 11, 20)
        deferred.refresh_from_db()
        self.assertEqual(deferred.alive_watermark_date, date(2026, 10, 15))

    def test_deferred_watermark_read_then_unrelated_save_still_preserves_db_watermark(self):
        """Leggere un campo watermark deferred e poi fare un save() non correlato preserva il DB."""
        today = date(2026, 12, 30)
        deferred = WikipediaPerson.objects.only('name_it').get(pk=self.person.pk)
        # Read deferred watermark date while DB is still None -> partial refresh of alive_watermark_date
        self.assertIsNone(deferred.alive_watermark_date)

        # Concurrently advance DB watermark to October
        self.person.record_alive_evidence(
            date(2026, 10, 15), precision=11, source='wikidata_p1317', source_id='oct', today=today,
        )
        deferred.name_it = 'Edited After Deferred Read'
        deferred.save()
        self.person.refresh_from_db()
        self.assertEqual(self.person.name_it, 'Edited After Deferred Read')
        self.assertEqual(self.person.alive_watermark_date, date(2026, 10, 15))
        self.assertEqual(self.person.alive_watermark_source_id, 'oct')

    def test_django_admin_unrelated_edit_preserves_concurrently_advanced_watermark(self):
        """Django Admin (WikidataPersonAdmin + DeathAdmin.confirm_deaths) preserva il watermark."""
        for field in WikipediaPerson.ALIVE_WATERMARK_FIELDS:
            self.assertIn(field, WikidataPersonAdmin.readonly_fields)

        superuser = User.objects.create_superuser('wm-super', 'wm@example.com', 'x')
        self.client.force_login(superuser)
        change_url = reverse('admin:game_wikipediaperson_change', args=[self.person.pk])

        # Load admin form while watermark is None, then advance DB watermark concurrently
        resp_get = self.client.get(change_url)
        self.assertEqual(resp_get.status_code, 200)
        self.person.record_alive_evidence(
            date(2026, 10, 15),
            precision=11,
            source=WikipediaPerson.ALIVE_SOURCE_WIKIDATA_P1317,
            source_id='Q960001$admin-race',
            today=date(2026, 12, 30),
        )
        resp_post = self.client.post(change_url, {
            'wikidata_id': self.person.wikidata_id,
            'name_it': 'Edited In Admin',
            'name_en': '',
            'description_it': '',
            'image_url': '',
            'occupation': '',
            'nationality': '',
            'summary_it': '',
            'wikipedia_url_it': '',
            'image_credit': '{}',
            'data_frozen': 'on',
        })
        self.assertEqual(resp_post.status_code, 302)
        self.person.refresh_from_db()
        self.assertEqual(self.person.name_it, 'Edited In Admin')
        self.assertTrue(self.person.data_frozen)
        self.assertEqual(self.person.alive_watermark_date, date(2026, 10, 15))
        self.assertEqual(self.person.alive_watermark_source_id, 'Q960001$admin-race')

        # DeathAdmin.confirm_deaths also preserves concurrently advanced watermark
        death = Death.objects.create(
            person=self.person, death_date=date(2026, 11, 1), is_confirmed=False,
        )
        request = RequestFactory().post('/admin/')
        request.user = superuser
        request.session = 'session'
        request._messages = FallbackStorage(request)
        with patch('game.push.broadcast_death_notification'), \
                patch('game.email.broadcast_death_email'):
            DeathAdmin(Death, AdminSite()).confirm_deaths(request, Death.objects.filter(pk=death.pk))
        self.person.refresh_from_db()
        self.assertTrue(self.person.is_dead)
        self.assertEqual(self.person.alive_watermark_date, date(2026, 10, 15))
        self.assertEqual(self.person.alive_watermark_source_id, 'Q960001$admin-race')


class ClosedLeaguePrecisionTableTest(TestCase):
    """Copre la tabella di precisione conservativa della issue #96 (`end_date = 2026-09-13`)."""

    def setUp(self):
        self.owner = User.objects.create_user('tbl-owner', password='x')
        self.league_end = date(2026, 9, 13)
        self.today = date(2027, 2, 1)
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
                today=self.today,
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
        self.today = timezone.localdate()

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
        self.assertTrue(
            person.record_alive_evidence(
                self.today,
                precision=11,
                source=WikipediaPerson.ALIVE_SOURCE_MANUAL,
                today=self.today,
            ),
        )
        self.assertFalse(person.is_settled_for_league(l_active, today=self.today))
        self.assertEqual(list(polling_candidates(today=self.today)), [person])

        with patch('game.management.commands.check_deaths.WikidataClient') as mock_cls:
            instance = mock_cls.return_value
            instance.check_deaths_batch.return_value = []
            call_command('check_deaths', force=True, stdout=StringIO())
            instance.check_deaths_batch.assert_called_once_with(['Q962003'])
            instance.check_alive_evidence_batch.assert_not_called()

    @patch('game.management.commands.check_deaths.WikidataClient')
    def test_settled_closed_membership_with_active_league_skips_p1317_batch(self, mock_cls):
        """Regressione #8: persona in lega attiva + chiusa già risolta non entra nella query P1317."""
        l_closed_settled = _make_league(
            self.owner, 'l-cl-settled', self.today - timedelta(days=500), self.today - timedelta(days=200),
        )
        l_closed_unsettled = _make_league(
            self.owner, 'l-cl-unsettled', self.today - timedelta(days=300), self.today - timedelta(days=20),
        )
        l_active = _make_league(
            self.owner, 'l-ac-mix', self.today - timedelta(days=10), self.today + timedelta(days=60),
        )
        p_settled = WikipediaPerson.objects.create(wikidata_id='Q962020', name_it='Chiusa Risolta')
        p_unsettled = WikipediaPerson.objects.create(wikidata_id='Q962021', name_it='Chiusa Aperta')
        _add_to_league(self.owner, l_closed_settled, p_settled)
        _add_to_league(self.owner, l_active, p_settled)
        _add_to_league(self.owner, l_closed_unsettled, p_unsettled)
        _add_to_league(self.owner, l_active, p_unsettled)

        # Watermark settles l_closed_settled (end -200d) but NOT l_closed_unsettled (end -20d)
        wm = self.today - timedelta(days=50)
        p_settled.record_alive_evidence(wm, precision=11, source='wikidata_p1317', today=self.today)
        p_unsettled.record_alive_evidence(wm, precision=11, source='wikidata_p1317', today=self.today)

        instance = mock_cls.return_value
        instance.check_deaths_batch.return_value = []
        instance.check_alive_evidence_batch.return_value = {}
        call_command('check_deaths', force=True, stdout=StringIO())

        checked = set(instance.check_deaths_batch.call_args[0][0])
        self.assertEqual(checked, {'Q962020', 'Q962021'})
        instance.check_alive_evidence_batch.assert_called_once_with(['Q962021'], today=self.today)

    @patch('game.management.commands.check_deaths.WikidataClient')
    def test_concurrent_admin_freeze_during_sparql_blocks_watermark_unless_forced(self, mock_cls):
        """Regressione #1: freeze concorrente durante SPARQL blocca il salvataggio senza --force."""
        l_closed = _make_league(
            self.owner, 'l-freeze-race', self.today - timedelta(days=400), self.today - timedelta(days=100),
        )
        person = WikipediaPerson.objects.create(wikidata_id='Q962022', name_it='Freeze Race')
        _add_to_league(self.owner, l_closed, person)
        ev_date = self.today - timedelta(days=10)

        def freeze_during_sparql(qids, **kwargs):
            WikipediaPerson.objects.filter(pk=person.pk).update(data_frozen=True)
            return {
                'Q962022': {
                    'date': ev_date,
                    'precision': 11,
                    'source': WikipediaPerson.ALIVE_SOURCE_WIKIDATA_P1317,
                    'source_id': 'Q962022-race',
                },
            }

        instance = mock_cls.return_value
        instance.check_deaths_batch.return_value = []
        instance.check_alive_evidence_batch.side_effect = freeze_during_sparql

        # Without --force: freeze during SPARQL must block persisting the watermark
        call_command('check_deaths', stdout=StringIO())
        person.refresh_from_db()
        self.assertTrue(person.data_frozen)
        self.assertIsNone(person.alive_watermark_date)

        # With --force: maintenance override still persists the watermark
        call_command('check_deaths', force=True, stdout=StringIO())
        person.refresh_from_db()
        self.assertEqual(person.alive_watermark_date, ev_date)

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
        instance.check_alive_evidence_batch.assert_called_once_with(['Q962007'], today=self.today)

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
            'claims_cache': {
                'P570': [_time_claim('+2025-06-15T00:00:00Z', 11, claim_id='Q962011$p570')],
            },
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
            'claims_cache': {
                'P570': [_time_claim('+2026-00-00T00:00:00Z', 9, claim_id='Q962012$p570')],
            },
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

    def test_sync_person_from_entity_preserves_newer_db_watermark_and_respects_concurrent_freeze(self):
        """Regressione #1/#4: sync da istanza stale non cancella watermark più recenti né bypassa freeze."""
        today = date(2026, 12, 30)
        person = WikipediaPerson.objects.create(wikidata_id='Q962013', name_it='StaleSync')
        stale = WikipediaPerson.objects.get(pk=person.pk)
        person.record_alive_evidence(
            date(2026, 10, 15), precision=11, source='wikidata_p1317', source_id='oct', today=today,
        )

        client = Mock()
        client.detect_bonuses.return_value = []
        client.detect_age_bonus.return_value = False

        # Empty evidence in stale sync must NOT erase October DB watermark
        sync_person_from_entity(stale, {'name_it': 'StaleSync Updated', 'claims_cache': {}}, client=client, today=today)
        person.refresh_from_db()
        self.assertEqual(person.name_it, 'StaleSync Updated')
        self.assertEqual(person.alive_watermark_date, date(2026, 10, 15))
        self.assertEqual(person.alive_watermark_source_id, 'oct')

        # Older September evidence in stale sync must NOT overwrite October DB watermark
        stale_older = WikipediaPerson.objects.get(pk=person.pk)
        stale_older.alive_watermark_date = None
        stale_older.alive_watermark_precision = None
        sync_person_from_entity(
            stale_older,
            {
                'name_it': 'StaleSync Older',
                'claims_cache': {'P1317': [_time_claim('+2026-09-20T00:00:00Z', 11, claim_id='sep')]},
            },
            client=client,
            today=today,
        )
        person.refresh_from_db()
        self.assertEqual(person.alive_watermark_date, date(2026, 10, 15))
        self.assertEqual(person.alive_watermark_source_id, 'oct')

        # Newer November evidence advances DB watermark
        sync_person_from_entity(
            stale_older,
            {
                'name_it': 'StaleSync Newer',
                'claims_cache': {'P1317': [_time_claim('+2026-11-05T00:00:00Z', 11, claim_id='nov')]},
            },
            client=client,
            today=today,
        )
        person.refresh_from_db()
        self.assertEqual(person.alive_watermark_date, date(2026, 11, 5))
        self.assertEqual(person.alive_watermark_source_id, 'nov')

        # Concurrent DB freeze blocks stale sync when force=False
        stale_unfrozen = WikipediaPerson.objects.get(pk=person.pk)
        WikipediaPerson.objects.filter(pk=person.pk).update(data_frozen=True)
        sync_person_from_entity(
            stale_unfrozen,
            {
                'name_it': 'Should Not Apply',
                'claims_cache': {'P1317': [_time_claim('+2026-12-01T00:00:00Z', 11, claim_id='dec')]},
            },
            client=client,
            today=today,
        )
        person.refresh_from_db()
        self.assertEqual(person.name_it, 'StaleSync Newer')
        self.assertEqual(person.alive_watermark_date, date(2026, 11, 5))

    def test_sync_person_from_entity_uses_only_validated_claims_not_unvalidated_death_fields(self):
        """Regressione #5/#6/#7: ignora fallback non validati, P570 deprecati/conflittuali/incerti."""
        today = date(2026, 12, 30)
        client = Mock()
        client.detect_bonuses.return_value = []
        client.detect_age_bonus.return_value = False

        # 1) Deprecated P570 at index 0 (which populates death_date) must not override preferred P570
        p1 = WikipediaPerson.objects.create(wikidata_id='Q962014', name_it='DeprecatedFirst')
        entity_dep = {
            'name_it': 'DeprecatedFirst',
            'death_date': date(2026, 10, 1),
            'death_year': 2026,
            'claims_cache': {
                'P570': [
                    _time_claim('+2026-10-01T00:00:00Z', 11, rank='deprecated', claim_id='Q962014$dep'),
                    _time_claim('+2025-04-01T00:00:00Z', 11, rank='preferred', claim_id='Q962014$pref'),
                ],
            },
        }
        with patch('game.push.broadcast_death_notification'), \
                patch('game.email.broadcast_death_email'):
            sync_person_from_entity(p1, entity_dep, client=client, today=today)
        p1.refresh_from_db()
        self.assertEqual(p1.alive_watermark_date, date(2025, 4, 1))
        self.assertEqual(p1.alive_watermark_source_id, 'Q962014$pref')

        # 2) Sub-year P570 (precision=8) or raw death_date/death_year without claims produces NO watermark
        p2 = WikipediaPerson.objects.create(wikidata_id='Q962015', name_it='SubYearP570')
        entity_sub = {
            'name_it': 'SubYearP570',
            'death_date': None,
            'death_year': 2020,
            'claims_cache': {'P570': [_time_claim('+2020-00-00T00:00:00Z', 8, claim_id='Q962015$dec')]},
        }
        with patch('game.push.broadcast_death_notification'), \
                patch('game.email.broadcast_death_email'):
            sync_person_from_entity(p2, entity_sub, client=client, today=today)
        p2.refresh_from_db()
        self.assertIsNone(p2.alive_watermark_date)

        p3 = WikipediaPerson.objects.create(wikidata_id='Q962016', name_it='RawDeathOnly')
        with patch('game.push.broadcast_death_notification'), \
                patch('game.email.broadcast_death_email'):
            sync_person_from_entity(
                p3,
                {'name_it': 'RawDeathOnly', 'death_date': date(2026, 10, 1), 'death_year': 2026, 'claims_cache': {}},
                client=client,
                today=today,
            )
        p3.refresh_from_db()
        self.assertIsNone(p3.alive_watermark_date)

        # 3) Conflicting normal-rank P570 claims (March 2024 vs June 2025) record March 2024, not June 2025
        l_2024 = _make_league(self.owner, 'l-2024-conflict', date(2024, 1, 1), date(2024, 12, 31))
        p4 = WikipediaPerson.objects.create(wikidata_id='Q962017', name_it='ConflictingP570')
        entity_conflict = {
            'name_it': 'ConflictingP570',
            'death_date': date(2025, 6, 15),
            'death_year': 2025,
            'claims_cache': {
                'P570': [
                    _time_claim('+2025-06-15T00:00:00Z', 11, claim_id='Q962017$late'),
                    _time_claim('+2024-03-10T00:00:00Z', 11, claim_id='Q962017$early'),
                ],
            },
        }
        with patch('game.push.broadcast_death_notification'), \
                patch('game.email.broadcast_death_email'):
            sync_person_from_entity(p4, entity_conflict, client=client, today=today)
        p4.refresh_from_db()
        self.assertEqual(p4.alive_watermark_date, date(2024, 3, 10))
        self.assertFalse(p4.is_settled_for_league(l_2024, today=today))

        # 4) Uncertain P1480 circa claim does not advance watermark
        p5 = WikipediaPerson.objects.create(wikidata_id='Q962018', name_it='CircaClaim')
        circa_qual = {'P1480': [{'snaktype': 'value', 'datavalue': {'type': 'wikibase-entityid', 'value': {'id': 'Q5727902'}}}]}
        sync_person_from_entity(
            p5,
            {
                'name_it': 'CircaClaim',
                'claims_cache': {
                    'P1317': [_time_claim('+2026-10-01T00:00:00Z', 11, qualifiers=circa_qual)],
                },
            },
            client=client,
            today=today,
        )
        p5.refresh_from_db()
        self.assertIsNone(p5.alive_watermark_date)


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
        today = date(2026, 10, 15)
        for trial in range(100):
            person = WikipediaPerson(wikidata_id=f'Q97{trial:04d}', name_it='Prop')
            expected_max = None
            prev = None
            for step in range(15):
                raw = date(rng.randint(2018, 2028), rng.randint(1, 12), rng.randint(1, 28))
                precision = rng.choice([7, 8, 9, 10, 11, 12])
                person.record_alive_evidence(
                    raw, precision=precision, source='wikidata_p1317', source_id=f's{step}',
                    save=False, today=today,
                )
                norm = conservative_earliest_date(raw, precision)
                if norm is not None and norm[0] <= today and (expected_max is None or norm > expected_max):
                    expected_max = norm
                cur = (
                    (person.alive_watermark_date, person.alive_watermark_precision)
                    if person.alive_watermark_date is not None else None
                )
                if prev is not None:
                    self.assertIsNotNone(cur)
                    self.assertGreaterEqual(cur, prev)
                if cur is not None:
                    self.assertLessEqual(cur[0], today)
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
            wm_mode = rng.choice(['none', 'day', 'month', 'year', 'null_prec', 'subyear', 'future'])
            if wm_mode in ('day', 'month', 'year'):
                prec = {'day': 11, 'month': 10, 'year': 9}[wm_mode]
                ev_date = date(rng.randint(2020, 2026), rng.randint(1, 12), rng.randint(1, 28))
                person.record_alive_evidence(
                    ev_date, precision=prec, source='wikidata_p1317', today=today,
                )
            elif wm_mode == 'null_prec':
                WikipediaPerson.objects.filter(pk=person.pk).update(
                    alive_watermark_date=date(2026, 5, 1), alive_watermark_precision=None,
                )
                person.refresh_from_db()
            elif wm_mode == 'subyear':
                WikipediaPerson.objects.filter(pk=person.pk).update(
                    alive_watermark_date=date(2026, 5, 1), alive_watermark_precision=8,
                )
                person.refresh_from_db()
            elif wm_mode == 'future':
                WikipediaPerson.objects.filter(pk=person.pk).update(
                    alive_watermark_date=date(2027, 1, 1), alive_watermark_precision=11,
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

        all_pks = [p.pk for p in persons]
        for league_filter in [None, leagues[0], leagues[2], leagues[4]]:
            for force in (False, True):
                expected = set()
                expected_closed_unsettled = set()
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
                    if any(
                        l.end_date < today and not p.is_settled_for_league(l, today=today)
                        for l in scoped_leagues
                    ):
                        expected_closed_unsettled.add(p.pk)
                actual = set(
                    polling_candidates(league=league_filter, force=force, today=today)
                    .values_list('pk', flat=True)
                )
                self.assertEqual(
                    actual, expected,
                    f'SQL vs Oracle mismatch for league={league_filter}, force={force}',
                )
                actual_closed = set(
                    unsettled_closed_candidates(
                        all_pks, league=league_filter, force=force, today=today,
                    ).values_list('pk', flat=True)
                )
                self.assertEqual(
                    actual_closed, expected_closed_unsettled,
                    f'Closed unsettled SQL vs Oracle mismatch for league={league_filter}, force={force}',
                )
