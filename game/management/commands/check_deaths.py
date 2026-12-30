"""Controlla su Wikidata i decessi dei morituri presenti in una qualsiasi rosa."""
import logging
import math

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from game.models import League, SiteSettings, TeamMember, WikipediaPerson
from game.monitoring import record_death_check_failure, record_death_check_success
from game.person_sync import sync_person_from_entity
from wikidata_api.client import WikidataClient

logger = logging.getLogger(__name__)


def _valid_watermark_q(today):
    return Q(
        alive_watermark_date__isnull=False,
        alive_watermark_date__lte=today,
        alive_watermark_precision__isnull=False,
        alive_watermark_precision__gte=WikipediaPerson.ALIVE_PRECISION_YEAR,
    )


def _invalid_watermark_q(today):
    return (
        Q(alive_watermark_date__isnull=True)
        | Q(alive_watermark_date__gt=today)
        | Q(alive_watermark_precision__isnull=True)
        | Q(alive_watermark_precision__lt=WikipediaPerson.ALIVE_PRECISION_YEAR)
    )


def polling_candidates(league=None, *, force=False, today=None):
    """Persone vive che necessitano ancora del controllo decessi.

    - Le leghe attive o future (`end_date >= today`) continuano a essere
      controllate come sempre.
    - Per le leghe concluse (`end_date < today`), una partecipazione viene
      saltata solo se esiste una prova di vita affidabile e conservativa
      strettamente successiva a `league.end_date` (e non nel futuro).
    - Una persona presente in più leghe resta candidata finché almeno una
      delle sue leghe (o quella filtrata da `--league`) non è risolta.
    """
    today = today or timezone.localdate()
    memberships = TeamMember.objects.filter(
        person=OuterRef('pk'),
        replaced_by__isnull=True,
    )
    if league is not None:
        memberships = memberships.filter(team__league=league)

    unsettled_with_watermark = memberships.filter(
        Q(team__league__end_date__gte=today)
        | Q(team__league__end_date__gte=OuterRef('alive_watermark_date'))
    )

    qs = WikipediaPerson.objects.filter(is_dead=False).filter(
        (_invalid_watermark_q(today) & Exists(memberships))
        | (_valid_watermark_q(today) & Exists(unsettled_with_watermark))
    )
    if not force:
        qs = qs.exclude(data_frozen=True)
    return qs


def unsettled_closed_candidates(pks, league=None, *, force=False, today=None):
    """Persone vive selezionate con almeno una lega conclusa non ancora risolta."""
    if not pks:
        return WikipediaPerson.objects.none()
    today = today or timezone.localdate()
    closed_memberships = TeamMember.objects.filter(
        person=OuterRef('pk'),
        replaced_by__isnull=True,
        team__league__end_date__lt=today,
    )
    if league is not None:
        closed_memberships = closed_memberships.filter(team__league=league)

    unsettled_closed = closed_memberships.filter(
        team__league__end_date__gte=OuterRef('alive_watermark_date')
    )
    qs = WikipediaPerson.objects.filter(pk__in=pks, is_dead=False).filter(
        (_invalid_watermark_q(today) & Exists(closed_memberships))
        | (_valid_watermark_q(today) & Exists(unsettled_closed))
    )
    if not force:
        qs = qs.exclude(data_frozen=True)
    return qs


class Command(BaseCommand):
    help = 'Controlla Wikidata per decessi dei morituri presenti nelle rose'

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true', help='Non salvare nulla')
        parser.add_argument('--league', type=str,
                            help='Restringi ai giocatori di una lega (default: tutte)')
        parser.add_argument('--force', action='store_true', help='Ignora la rotazione (batch) e data_frozen: controlla tutti subito')
        parser.add_argument('--limit', type=int, help='Forza la dimensione della fetta di giocatori per questo run (override della rotazione automatica)')
        parser.add_argument(
            '--no-autoconfirm', action='store_true',
            help='Crea i decessi come non confermati (default: i decessi da Wikidata '
                 'con data valida vengono confermati subito, con punti e notifiche)',
        )

    def handle(self, *args, **options):
        dry_run = options['dry_run']
        slug = options.get('league')
        autoconfirm = not options['no_autoconfirm']
        client = WikidataClient()
        today = timezone.localdate()

        league = None
        if slug:
            league = League.objects.filter(slug=slug).first()
            if league is None:
                raise CommandError(f'Lega "{slug}" inesistente.')
            self.stdout.write(f'Lega: {league.name}')

        force = options.get('force')
        active_persons = polling_candidates(league=league, force=force, today=today)

        total_active = active_persons.count()
        if force:
            batch = total_active
        elif options.get('limit') is not None:
            batch = max(0, options['limit'])
        else:
            settings = SiteSettings.get()
            interval = max(1, settings.wikidata_check_interval_hours)
            schedule = max(1, settings.wikidata_check_schedule_hours)
            batch = max(1, math.ceil(total_active * schedule / interval))

        selected = list(
            active_persons.order_by('last_checked')[:batch]
            .values_list('pk', 'wikidata_id')
        )
        selected_pks = [pk for pk, _ in selected]
        wikidata_ids = [qid for _, qid in selected]
        self.stdout.write(
            f'Persone attive: {total_active} · controllate in questo run: {len(wikidata_ids)}'
        )
        if not wikidata_ids:
            # Niente da controllare è comunque un run riuscito: senza rose
            # attive il monitoraggio non deve segnalare i controlli come fermi.
            if not dry_run:
                record_death_check_success()
            return

        # `last_checked` means last successful check. A failed batch must fail
        # the command before any selected row is advanced, otherwise scheduler
        # telemetry says the check passed and those people are deprioritized.
        try:
            dead_ids = set(client.check_deaths_batch(wikidata_ids))
        except Exception as e:
            if not dry_run:
                record_death_check_failure(f'Errore SPARQL: {e}')
            raise CommandError(f'Errore SPARQL: {e}') from e

        self.stdout.write(f'Decessi rilevati: {len(dead_ids)}')

        for qid in dead_ids:
            try:
                person = WikipediaPerson.objects.get(wikidata_id=qid)
            except WikipediaPerson.DoesNotExist:
                continue
            try:
                entity = client.get_entity(qid)
            except Exception as e:
                self.stdout.write(self.style.WARNING(f'Errore fetch {qid}: {e}'))
                continue

            death_date = entity.get('death_date')
            death_year = entity.get('death_year')
            if not death_date and not death_year:
                continue

            if dry_run:
                self.stdout.write(f'[DRY] {person.name_it} ({qid}) † {death_date or death_year}')
                continue

            death, _created = sync_person_from_entity(
                person, entity, client=client, autoconfirm=autoconfirm, force=force,
            )
            status = 'confermato' if death and death.is_confirmed else 'da confermare'
            self.stdout.write(self.style.SUCCESS(
                f'Decesso ({status}): {person.name_it} ({qid}) † {death_date or death_year}'
            ))

        non_dead_pks = [pk for pk, qid in selected if qid not in dead_ids]
        if non_dead_pks:
            closed_persons = list(
                unsettled_closed_candidates(
                    non_dead_pks, league=league, force=force, today=today,
                )
            )
            if closed_persons:
                try:
                    evidence_by_qid = client.check_alive_evidence_batch(
                        [p.wikidata_id for p in closed_persons],
                        today=today,
                    )
                except Exception as e:
                    logger.warning('Errore SPARQL prova di vita (P1317): %s', e)
                    evidence_by_qid = {}
                if isinstance(evidence_by_qid, dict) and not dry_run:
                    for person in closed_persons:
                        ev = evidence_by_qid.get(person.wikidata_id)
                        if isinstance(ev, dict) and ev.get('date') is not None:
                            person.record_alive_evidence(
                                ev['date'],
                                precision=ev.get('precision'),
                                source=ev.get('source', WikipediaPerson.ALIVE_SOURCE_WIKIDATA_P1317),
                                source_id=ev.get('source_id', ''),
                                save=True,
                                respect_frozen=not force,
                                today=today,
                            )

        if not dry_run:
            # Non-dead rows are only advanced after the batch completed
            # successfully. Dead rows that failed the detail fetch stay old
            # because they are excluded by dead_ids and will be retried.
            WikipediaPerson.objects.filter(pk__in=selected_pks).exclude(
                wikidata_id__in=dead_ids
            ).update(last_checked=timezone.now())
            record_death_check_success()
        self.stdout.write(self.style.SUCCESS('Controllo completato.'))
