import calendar
import re
from datetime import datetime, time, timedelta
from django.db import models
from django.contrib.auth.models import User
from django.utils import timezone
from wikidata_api.client import (
    ALIVE_SOURCE_WIKIDATA_P1317,
    ALIVE_SOURCE_WIKIDATA_P570,
    TIME_PRECISION_DAY,
    TIME_PRECISION_MONTH,
    TIME_PRECISION_YEAR,
    conservative_earliest_date,
)

_UNSET = object()


class WikipediaPerson(models.Model):
    ALIVE_PRECISION_YEAR = TIME_PRECISION_YEAR
    ALIVE_PRECISION_MONTH = TIME_PRECISION_MONTH
    ALIVE_PRECISION_DAY = TIME_PRECISION_DAY
    ALIVE_PRECISION_CHOICES = [
        (ALIVE_PRECISION_DAY, 'Giorno'),
        (ALIVE_PRECISION_MONTH, 'Mese'),
        (ALIVE_PRECISION_YEAR, 'Anno'),
    ]
    ALIVE_SOURCE_WIKIDATA_P1317 = ALIVE_SOURCE_WIKIDATA_P1317
    ALIVE_SOURCE_WIKIDATA_P570 = ALIVE_SOURCE_WIKIDATA_P570
    ALIVE_SOURCE_MANUAL = 'manual'
    ALIVE_WATERMARK_FIELDS = (
        'alive_watermark_date',
        'alive_watermark_precision',
        'alive_watermark_source',
        'alive_watermark_source_id',
    )

    wikidata_id = models.CharField(max_length=20, unique=True)
    name_it = models.CharField(max_length=300)
    name_en = models.CharField(max_length=300, blank=True)
    description_it = models.CharField(max_length=500, blank=True)
    birth_date = models.DateField(null=True, blank=True)
    birth_year = models.IntegerField(null=True, blank=True)
    death_date = models.DateField(null=True, blank=True)
    death_year = models.IntegerField(null=True, blank=True)
    is_dead = models.BooleanField(default=False)
    image_url = models.URLField(max_length=1000, blank=True)
    occupation = models.CharField(max_length=300, blank=True)
    nationality = models.CharField(max_length=100, blank=True)
    summary_it = models.TextField(blank=True)
    summary_fetched_at = models.DateTimeField(null=True, blank=True)
    claims_cache = models.JSONField(default=dict, blank=True)
    last_checked = models.DateTimeField(null=True, blank=True)
    wikipedia_url_it = models.URLField(blank=True)
    # Attribuzione della foto Commons (game/person_images.py): autore,
    # licenza, link. `file` dice a quale immagine si riferisce: se image_url
    # cambia, il credito è da rifare.
    image_credit = models.JSONField(default=dict, blank=True)
    data_frozen = models.BooleanField(
        default=False,
        help_text="Se True, escluso dai controlli automatici (solo refresh manuale).",
    )
    alive_watermark_date = models.DateField(
        null=True, blank=True,
        help_text='Data conservativa (estremo inferiore) più recente in cui la persona risulta in vita.',
    )
    alive_watermark_precision = models.PositiveSmallIntegerField(
        null=True, blank=True, choices=ALIVE_PRECISION_CHOICES,
        help_text='Precisione temporale Wikidata della prova di vita (9=anno, 10=mese, 11=giorno).',
    )
    alive_watermark_source = models.CharField(
        max_length=40, blank=True, default='',
        help_text='Origine della prova di vita (es. wikidata_p1317, wikidata_p570, manual).',
    )
    alive_watermark_source_id = models.CharField(
        max_length=120, blank=True, default='',
        help_text='Identificativo della sorgente/statement di prova di vita.',
    )

    class Meta:
        verbose_name = 'Persona Wikipedia'
        verbose_name_plural = 'Persone Wikipedia'
        ordering = ['name_it']

    def __str__(self):
        return f'{self.name_it} ({self.wikidata_id})'

    @classmethod
    def from_db(cls, db, field_names, values):
        instance = super().from_db(db, field_names, values)
        instance._update_watermark_snapshot()
        return instance

    def refresh_from_db(self, using=None, fields=None, *args, **kwargs):
        if fields is not None:
            fields = tuple(fields)
        super().refresh_from_db(using=using, fields=fields, *args, **kwargs)
        self._update_watermark_snapshot(fields)

    def _watermark_state_from_dict(self):
        return tuple(
            self.__dict__.get(field, _UNSET)
            for field in self.ALIVE_WATERMARK_FIELDS
        )

    def _update_watermark_snapshot(self, fields=None):
        if fields is None:
            self._watermark_snapshot = self._watermark_state_from_dict()
            return
        prev = getattr(self, '_watermark_snapshot', None)
        if prev is None:
            return
        target = set(fields)
        self._watermark_snapshot = tuple(
            self.__dict__.get(field, _UNSET) if field in target else prev[idx]
            for idx, field in enumerate(self.ALIVE_WATERMARK_FIELDS)
        )

    def _sync_watermark_from_db(self):
        if self.pk is None:
            return
        row = (
            WikipediaPerson.objects.filter(pk=self.pk)
            .values(*self.ALIVE_WATERMARK_FIELDS)
            .first()
        )
        if row is not None:
            for field in self.ALIVE_WATERMARK_FIELDS:
                setattr(self, field, row[field])
            self._update_watermark_snapshot()

    def save(self, *args, **kwargs):
        update_fields = kwargs.get('update_fields')
        if update_fields is not None:
            update_fields = tuple(update_fields)
            kwargs['update_fields'] = update_fields

        if (
            update_fields is None
            and self.pk is not None
            and not self._state.adding
            and not kwargs.get('force_insert')
        ):
            snapshot = getattr(self, '_watermark_snapshot', None)
            watermark_changed = (
                snapshot is None
                or self._watermark_state_from_dict() != snapshot
            )
            deferred = self.get_deferred_fields()
            non_watermark_fields = [
                f.name for f in self._meta.concrete_fields
                if not f.primary_key
                and f.name not in self.ALIVE_WATERMARK_FIELDS
                and f.attname not in deferred
            ]
            if non_watermark_fields:
                super().save(*args, **{**kwargs, 'update_fields': non_watermark_fields})
            if watermark_changed:
                advanced = self.record_alive_evidence(
                    self.alive_watermark_date,
                    precision=self.alive_watermark_precision,
                    source=self.alive_watermark_source,
                    source_id=self.alive_watermark_source_id,
                    save=True,
                )
                if not advanced:
                    self._sync_watermark_from_db()
            return

        touches_watermark = (
            update_fields is None
            or 'alive_watermark_date' in update_fields
            or 'alive_watermark_precision' in update_fields
        )
        if (
            touches_watermark
            and self.alive_watermark_date is not None
            and self.alive_watermark_precision is not None
        ):
            normalized = conservative_earliest_date(
                self.alive_watermark_date, self.alive_watermark_precision,
            )
            if normalized is not None:
                self.alive_watermark_date, self.alive_watermark_precision = normalized
                if update_fields is not None:
                    kwargs['update_fields'] = list(
                        dict.fromkeys([
                            *update_fields,
                            'alive_watermark_date',
                            'alive_watermark_precision',
                        ])
                    )
        super().save(*args, **kwargs)
        self._update_watermark_snapshot(kwargs.get('update_fields'))

    def effective_alive_watermark_date(self):
        """Estremo inferiore conservativo della prova di vita, oppure None."""
        normalized = conservative_earliest_date(
            self.alive_watermark_date, self.alive_watermark_precision,
        )
        return normalized[0] if normalized is not None else None

    def is_settled_for_league(self, league, today=None):
        """True se una lega conclusa è risolta da una prova di vita successiva a `end_date`."""
        today = today or timezone.localdate()
        if today <= league.end_date:
            return False
        watermark = self.effective_alive_watermark_date()
        return watermark is not None and watermark <= today and watermark > league.end_date

    def record_alive_evidence(
        self,
        evidence_date,
        *,
        precision=ALIVE_PRECISION_DAY,
        source='',
        source_id='',
        save=True,
        respect_frozen=False,
        today=None,
    ):
        """Avanza in modo monotono il watermark di prova di vita.

        Ritorna True se il watermark è avanzato, False se l'evidenza non è
        utilizzabile, è nel futuro rispetto alla data locale corrente, è
        bloccata da `data_frozen` (`respect_frozen=True`) o non è più forte
        di quella già salvata.
        """
        normalized = conservative_earliest_date(evidence_date, precision)
        if normalized is None:
            return False
        new_date, new_prec = normalized
        today = today or timezone.localdate()
        if new_date > today:
            return False
        src = (source or '')[:40]
        src_id = (source_id or '')[:120]

        if save and self.pk is not None:
            weaker_watermark = (
                models.Q(alive_watermark_date__isnull=True)
                | models.Q(alive_watermark_precision__isnull=True)
                | models.Q(alive_watermark_precision__lt=self.ALIVE_PRECISION_YEAR)
                | models.Q(alive_watermark_date__lt=new_date)
                | models.Q(alive_watermark_date=new_date, alive_watermark_precision__lt=new_prec)
            )
            qs = WikipediaPerson.objects.filter(pk=self.pk).filter(weaker_watermark)
            if respect_frozen:
                qs = qs.filter(data_frozen=False)
            updated = qs.update(
                alive_watermark_date=new_date,
                alive_watermark_precision=new_prec,
                alive_watermark_source=src,
                alive_watermark_source_id=src_id,
            )
            if not updated:
                self._sync_watermark_from_db()
                return False
            self.alive_watermark_date = new_date
            self.alive_watermark_precision = new_prec
            self.alive_watermark_source = src
            self.alive_watermark_source_id = src_id
            self._update_watermark_snapshot()
            return True

        if respect_frozen and self.data_frozen:
            return False
        current = conservative_earliest_date(
            self.alive_watermark_date, self.alive_watermark_precision,
        )
        if current is not None and (new_date, new_prec) <= current:
            return False
        self.alive_watermark_date = new_date
        self.alive_watermark_precision = new_prec
        self.alive_watermark_source = src
        self.alive_watermark_source_id = src_id
        if save:
            self.save()
        return True

    def get_age_at_death(self):
        if not self.is_dead:
            return None
        death = self.death_date
        birth = self.birth_date
        if death and birth:
            age = death.year - birth.year
            if (death.month, death.day) < (birth.month, birth.day):
                age -= 1
            return age
        if self.death_year and self.birth_year:
            return self.death_year - self.birth_year
        return None

    def get_current_age(self):
        """Età attuale (o all'eventuale decesso). None se mancano i dati di nascita."""
        if self.is_dead:
            return self.get_age_at_death()
        today = timezone.now().date()
        if self.birth_date:
            age = today.year - self.birth_date.year
            if (today.month, today.day) < (self.birth_date.month, self.birth_date.day):
                age -= 1
            return age
        if self.birth_year:
            return today.year - self.birth_year
        return None


class BonusType(models.Model):
    DETECTION_MANUAL = 'manual'
    DETECTION_WIKIDATA = 'wikidata'
    DETECTION_AGE = 'age'
    DETECTION_ORIGINAL = 'original'
    DETECTION_FIRST_DEATH = 'first_death'
    DETECTION_LAST_DEATH = 'last_death'
    DETECTION_CHOICES = [
        (DETECTION_MANUAL, 'Manuale'),
        (DETECTION_WIKIDATA, 'Proprietà Wikidata'),
        (DETECTION_AGE, 'Formula età'),
        (DETECTION_ORIGINAL, 'Giocata originale'),
        (DETECTION_FIRST_DEATH, 'Primo decesso della stagione'),
        (DETECTION_LAST_DEATH, 'Ultimo decesso della stagione'),
    ]

    name = models.CharField(max_length=100)
    # Se valorizzato, bonus personalizzato: visibile e utilizzabile solo in
    # questa lega. Se NULL, bonus "di sistema" proposto a tutte le leghe.
    league = models.ForeignKey(
        'League', on_delete=models.CASCADE, related_name='custom_bonus_types',
        null=True, blank=True,
    )
    description = models.TextField(blank=True)
    points = models.IntegerField(
        help_text='Punti fissi. Ignorato se points_formula è valorizzato.'
    )
    points_formula = models.CharField(
        max_length=200, blank=True,
        help_text='Formula per punti dinamici, può usare la variabile `age` (es. "3*(60-age)").'
    )
    detection_method = models.CharField(
        max_length=20, choices=DETECTION_CHOICES, default=DETECTION_MANUAL
    )
    wikidata_property = models.CharField(max_length=20, blank=True)
    wikidata_value = models.CharField(
        max_length=200, blank=True,
        help_text='Uno o più QID separati da virgola (es. Q7191,Q47170). '
                  'Vuoto = qualsiasi valore della proprietà.',
    )
    age_formula = models.CharField(
        max_length=100, blank=True,
        help_text='Condizione che deve essere vera (es. "age < 60").'
    )
    is_active = models.BooleanField(default=True)
    ordering = models.IntegerField(default=0)

    class Meta:
        ordering = ['ordering', 'name']
        unique_together = [('league', 'name')]
        verbose_name = 'Tipo bonus'
        verbose_name_plural = 'Tipi bonus'

    def __str__(self):
        suffix = f' [{self.league.name}]' if self.league_id else ''
        return f'{self.name} (+{self.points}){suffix}'

    def compute_points(self, age=None):
        """Restituisce i punti di questo bonus per una data età (se applicabile)."""
        formula = (self.points_formula or '').strip()
        if not formula:
            return self.points
        # eval whitelist: solo cifre, operatori e variabile age
        allowed = set('0123456789+-*/(). agemax(),min')
        if not all(c in allowed for c in formula) or '**' in formula:
            return self.points
        try:
            value = eval(formula, {'__builtins__': {}}, {'age': age or 0, 'max': max, 'min': min})
            return int(value)
        except Exception:
            return self.points


MONTHS_IT = [
    (1, 'Gennaio'), (2, 'Febbraio'), (3, 'Marzo'), (4, 'Aprile'),
    (5, 'Maggio'), (6, 'Giugno'), (7, 'Luglio'), (8, 'Agosto'),
    (9, 'Settembre'), (10, 'Ottobre'), (11, 'Novembre'), (12, 'Dicembre'),
]


class Team(models.Model):
    name = models.CharField(max_length=200)
    manager = models.ForeignKey(User, on_delete=models.CASCADE, related_name='teams')
    league = models.ForeignKey(
        'League', on_delete=models.CASCADE, related_name='teams',
        null=True, blank=True,
    )
    jolly_month = models.IntegerField(choices=MONTHS_IT, null=True, blank=True)
    is_locked = models.BooleanField(default=False)
    score_adjustment = models.IntegerField(
        default=0,
        help_text='Aggiustamento manuale del punteggio (anche negativo, es. penalità '
                  'per formazione in ritardo). Sommato al totale della squadra.',
    )
    score_adjustment_reason = models.CharField(
        max_length=200, blank=True,
        help_text='Motivazione dell\'aggiustamento manuale (mostrata nel dettaglio squadra).',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [('manager', 'league')]
        ordering = ['name']
        verbose_name = 'Squadra'
        verbose_name_plural = 'Squadre'

    def __str__(self):
        if self.league_id:
            return f'{self.name} ({self.league.name})'
        return self.name

    def get_active_members(self):
        return self.members.filter(replaced_by=None)

    def get_active_non_captain_count(self):
        return self.members.filter(is_captain=False, replaced_by=None).count()

    def roster_slots(self, members=None):
        """La rosa come *slot*: ogni membro attivo con la catena di chi ha
        sostituito, dal predecessore diretto al più vecchio.

        La catena è già nel DB (`replaced_by`): un morto sostituito non è
        "uscito" dalla rosa, occupa lo stesso posto del subentrato. Senza
        questa vista dal dettaglio squadra le sostituzioni sparivano.

        Lavora in memoria sulla lista passata (o su ``members.all()``, che
        riusa il prefetch se c'è): nessuna query per anello della catena.
        Ordine: capitano prima, poi per nome, come in team_edit.
        """
        if members is None:
            members = self.members.all()
        members = list(members)
        by_successor = {m.replaced_by_id: m for m in members if m.replaced_by_id}
        slots = []
        for member in members:
            if member.replaced_by_id is not None:
                continue
            chain = []
            prev = by_successor.get(member.pk)
            successor = member
            while prev is not None and len(chain) < len(members):
                # Cache della FK in memoria: il template legge la data della
                # sostituzione da `pred.replaced_by.added_at` senza query.
                prev.replaced_by = successor
                chain.append(prev)
                successor, prev = prev, by_successor.get(prev.pk)
            slots.append(RosterSlot(member, chain))
        slots.sort(key=lambda s: (not s.current.is_captain, s.current.person.name_it.lower()))
        return slots

    def get_active_total_age(self):
        """Somma delle età attuali dei membri attivi (0 per chi non ha dati di nascita)."""
        return sum(
            m.person.get_current_age() or 0
            for m in self.get_active_members().select_related('person')
        )


class RosterSlot:
    """Un posto in rosa: il titolare attuale e chi lo ha preceduto."""

    __slots__ = ('current', 'predecessors')

    def __init__(self, current, predecessors):
        self.current = current
        # Dal predecessore diretto (sostituito da `current`) al più vecchio.
        self.predecessors = predecessors

    @property
    def replaced(self):
        """Il membro sostituito direttamente da `current`, se c'è."""
        return self.predecessors[0] if self.predecessors else None


class TeamMember(models.Model):
    team = models.ForeignKey(Team, on_delete=models.CASCADE, related_name='members')
    person = models.ForeignKey(WikipediaPerson, on_delete=models.PROTECT, related_name='team_members')
    is_captain = models.BooleanField(default=False)
    is_original = models.BooleanField(
        default=False,
        help_text='Giocata originale: la persona è stata scelta solo da questo manager all\'inizio della stagione.'
    )
    added_at = models.DateTimeField(auto_now_add=True)
    replaced_by = models.OneToOneField(
        'self', null=True, blank=True,
        on_delete=models.SET_NULL, related_name='replaces'
    )

    class Meta:
        verbose_name = 'Membro squadra'
        verbose_name_plural = 'Membri squadra'

    def __str__(self):
        flag = ' [C]' if self.is_captain else ''
        replaced = ' [sostituito]' if self.replaced_by else ''
        return f'{self.person.name_it}{flag}{replaced} → {self.team.name}'

    def is_active(self):
        return self.replaced_by is None

    def died_before_season(self):
        """True se la persona è deceduta PRIMA dell'inizio del periodo di gioco
        della lega (fase di composizione delle squadre).

        In questa fase la sostituzione non ha senso: il decesso non conta a
        punteggio (vedi scoring) e il membro va semplicemente rimosso dalla rosa
        — il manager può aggiungere liberamente un altro personaggio finché le
        iscrizioni sono aperte. Le morti *in stagione* restano governate da
        ``can_be_substituted()``.
        """
        if not self.person.is_dead or not self.team.league_id:
            return False
        death = getattr(self.person, 'death', None)
        if not death or not death.death_date:
            return False
        return death.death_date < self.team.league.start_date

    def get_substitution_deadline(self):
        """Restituisce la deadline (datetime) entro cui questo membro può essere sostituito.

        Il conto parte dal più tardo tra la conferma del decesso e l'inizio
        della lega: un decesso *pre-stagione* confermato settimane prima
        dell'avvio avrebbe altrimenti una finestra già scaduta il giorno in cui
        il diritto di sostituire nasce. Per le morti in stagione è ininfluente
        (la conferma è sempre successiva all'inizio).
        """
        if not self.person.is_dead:
            return None
        death = getattr(self.person, 'death', None)
        if not death or not death.is_confirmed or not death.confirmed_at:
            return None
        start = death.confirmed_at
        if self.team.league_id:
            days = self.team.league.substitution_deadline_days or 0
            # USE_TZ=True: confirmed_at è aware, quindi lo è anche il confronto.
            start = max(start, timezone.make_aware(
                datetime.combine(self.team.league.start_date, time.min)
            ))
        else:
            days = 7
        if days <= 0:
            return None
        return start + timedelta(days=days)

    def can_be_substituted(self):
        """True se il membro è morto, non già sostituito, la lega è in corso e
        la deadline non è scaduta.

        Il discrimine è **quando siamo**, non quando è avvenuta la morte. Prima
        dell'inizio (fase di composizione) non si sostituisce nessuno: il
        deceduto si toglie dalla rosa e se ne sceglie un altro (vedi
        ``died_before_season``). Dall'inizio in poi anche un decesso
        pre-stagione è sostituibile, con la finestra che decorre dall'avvio
        (vedi ``get_substitution_deadline``): altrimenti chi scopre la morte a
        iscrizioni già chiuse resterebbe con la rosa mutilata e nessun rimedio.

        A lega **conclusa** non si sostituisce più, anche se la deadline
        risultasse ancora aperta: quella finestra cadrebbe fuori dal periodo di
        gioco e la sostituzione non sposterebbe un punto (lo scoring legge la
        riga del membro morto e i decessi fuori periodo non contano),
        cambierebbe solo la rosa storica. Il controllo è dinamico: se un admin
        prolunga `end_date`, la finestra torna disponibile.
        """
        if not self.is_active() or not self.person.is_dead:
            return False
        if self.team.league_id and not self.team.league.has_started():
            return False
        if self.team.league_id and self.team.league.is_finished():
            return False
        deadline = self.get_substitution_deadline()
        if deadline is None:
            return True
        return timezone.now() <= deadline

    def substitution_seconds_remaining(self):
        deadline = self.get_substitution_deadline()
        if deadline is None:
            return None
        delta = deadline - timezone.now()
        return max(int(delta.total_seconds()), 0)


class Death(models.Model):
    SOURCE_WIKIDATA = 'wikidata'
    SOURCE_MANUAL = 'manual'
    SOURCE_CHOICES = [
        (SOURCE_WIKIDATA, 'Rilevato da Wikidata'),
        (SOURCE_MANUAL, 'Inserito manualmente'),
    ]

    person = models.OneToOneField(
        WikipediaPerson, on_delete=models.CASCADE, related_name='death'
    )
    death_date = models.DateField()
    death_age = models.IntegerField(null=True, blank=True)
    source = models.CharField(max_length=20, choices=SOURCE_CHOICES, default=SOURCE_WIKIDATA)
    notes = models.TextField(blank=True)
    is_confirmed = models.BooleanField(default=False)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    confirmed_by = models.ForeignKey(
        User, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='confirmed_deaths'
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['death_date']
        verbose_name = 'Decesso'
        verbose_name_plural = 'Decessi'
        indexes = [
            models.Index(fields=['death_date']),
            models.Index(fields=['is_confirmed', 'death_date']),
        ]

    def __str__(self):
        confirmed = ' ✓' if self.is_confirmed else ' (non confermato)'
        return f'{self.person.name_it} † {self.death_date}{confirmed}'


class DeathBonus(models.Model):
    death = models.ForeignKey(Death, on_delete=models.CASCADE, related_name='bonuses')
    bonus_type = models.ForeignKey(BonusType, on_delete=models.PROTECT, related_name='awarded')
    points_awarded = models.IntegerField()
    is_auto_detected = models.BooleanField(default=False)
    notes = models.TextField(blank=True)

    class Meta:
        unique_together = [('death', 'bonus_type')]
        verbose_name = 'Bonus decesso'
        verbose_name_plural = 'Bonus decesso'

    def __str__(self):
        return f'{self.bonus_type.name} per {self.death.person.name_it}'


def default_notification_prefs():
    """Preferenze di canale di default per la matrice notifiche (categoria × canale).

    Le chiavi sono le *categorie* utente-visibili (vedi game/notifications.py).
    Il feed in-app non è nella matrice: è sempre attivo. I default preservano il
    comportamento storico (decessi + reminder su push+email) e tengono i nuovi
    eventi "sociali" di lega/squadra solo in-app finché l'utente non li attiva.
    """
    return {
        'death': {'push': True, 'email': True},
        'substitution': {'push': True, 'email': True},
        'league_joined': {'push': False, 'email': False},
        'league_events': {'push': False, 'email': False},
    }


class UserProfile(models.Model):
    """Preferenze utente: canali notifiche per categoria, tema, ecc."""

    THEME_AUTO = 'auto'
    THEME_LIGHT = 'light'
    THEME_DARK = 'dark'
    THEME_CHOICES = [
        (THEME_AUTO, 'Automatico (segue il dispositivo)'),
        (THEME_LIGHT, 'Chiaro'),
        (THEME_DARK, 'Scuro'),
    ]

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='profile')
    notification_prefs = models.JSONField(
        default=default_notification_prefs,
        help_text='Matrice preferenze notifiche: {categoria: {push: bool, email: bool}}. '
                  'Il feed in-app è sempre attivo e non compare qui.',
    )
    theme_preference = models.CharField(
        max_length=8,
        choices=THEME_CHOICES,
        default=THEME_AUTO,
        help_text="Tema dell'interfaccia: automatico segue il dispositivo.",
    )

    # Immagine del manager (game/user_avatars.py): Gravatar dall'email, la
    # foto dell'account collegato (Google/GitHub/OIDC) o solo le iniziali.
    AVATAR_AUTO = 'auto'
    AVATAR_GRAVATAR = 'gravatar'
    AVATAR_SOCIAL = 'social'
    AVATAR_NONE = 'none'
    AVATAR_CHOICES = [
        (AVATAR_AUTO, "Automatica (account collegato, altrimenti Gravatar)"),
        (AVATAR_GRAVATAR, 'Gravatar'),
        (AVATAR_SOCIAL, 'Foto dell\'account collegato'),
        (AVATAR_NONE, 'Solo iniziali'),
    ]
    avatar_source = models.CharField(max_length=10, choices=AVATAR_CHOICES, default=AVATAR_AUTO)
    # Copia della foto del provider social, aggiornata a ogni login social:
    # leggerla da SocialAccount.extra_data costerebbe una query per manager
    # in ogni classifica.
    social_avatar_url = models.URLField(max_length=1000, blank=True)

    class Meta:
        verbose_name = 'Profilo utente'
        verbose_name_plural = 'Profili utente'

    def __str__(self):
        return f'Profilo di {self.user.username}'

    def wants(self, category, channel):
        """True se l'utente vuole ricevere `category` sul canale `channel`
        ('push'|'email'). Robusto a chiavi mancanti: fallback ai default."""
        defaults = default_notification_prefs().get(
            category, {'push': False, 'email': False}
        )
        prefs = (self.notification_prefs or {}).get(category) or {}
        return bool(prefs.get(channel, defaults.get(channel, False)))


class League(models.Model):
    """Una lega di gioco. Contiene regole proprie, owner, admin, membri."""

    VISIBILITY_PUBLIC = 'public'
    VISIBILITY_PRIVATE = 'private'
    VISIBILITY_CHOICES = [
        (VISIBILITY_PUBLIC, 'Pubblica (visibile a tutti, iscrizione libera)'),
        (VISIBILITY_PRIVATE, 'Privata (solo su invito o codice)'),
    ]

    name = models.CharField(max_length=120, unique=True)
    slug = models.SlugField(max_length=140, unique=True)
    description = models.TextField(blank=True)
    owner = models.ForeignKey(User, on_delete=models.PROTECT, related_name='owned_leagues')
    visibility = models.CharField(max_length=10, choices=VISIBILITY_CHOICES, default=VISIBILITY_PUBLIC)
    invite_code = models.CharField(max_length=32, blank=True, help_text='Codice invito per leghe private.')

    # Calendario
    start_date = models.DateField(help_text='Inizio del periodo di gioco (decessi che contano).')
    end_date = models.DateField(help_text='Fine del periodo di gioco.')
    registration_opens = models.DateField()
    registration_closes = models.DateField()

    # Regole composizione squadra
    max_captains = models.PositiveIntegerField(default=1)
    max_non_captains = models.PositiveIntegerField(default=11, help_text='Numero di morituri non capitano.')
    max_total_age = models.PositiveIntegerField(
        default=0,
        help_text='Somma massima delle età dei membri attivi di una squadra (0 = nessun limite).',
    )
    jolly_enabled = models.BooleanField(default=True, help_text='Se True, ogni squadra può avere un mese jolly.')
    secret_rosters_preseason = models.BooleanField(
        default=False,
        help_text='Se True, prima dell\'inizio della lega ogni manager vede solo la propria rosa.',
    )

    # Regole punteggio
    base_points = models.PositiveIntegerField(default=50)
    captain_multiplier = models.PositiveSmallIntegerField(default=2)
    jolly_multiplier = models.PositiveSmallIntegerField(default=2)
    substitution_deadline_days = models.PositiveIntegerField(
        default=7, help_text='Giorni per sostituire un giocatore deceduto.'
    )

    CAPTAIN_SUCCESSION_SUBSTITUTE = 'substitute'
    CAPTAIN_SUCCESSION_FREE = 'free'
    CAPTAIN_SUCCESSION_NONE = 'none'
    CAPTAIN_SUCCESSION_CHOICES = [
        (CAPTAIN_SUCCESSION_SUBSTITUTE, 'Il sostituto eredita la fascia'),
        (CAPTAIN_SUCCESSION_FREE, 'Il manager sceglie il nuovo capitano alla sostituzione'),
        (CAPTAIN_SUCCESSION_NONE, 'La fascia non viene riassegnata'),
    ]
    captain_succession = models.CharField(
        max_length=12, choices=CAPTAIN_SUCCESSION_CHOICES, default=CAPTAIN_SUCCESSION_SUBSTITUTE,
        help_text='Cosa succede alla fascia di capitano quando il capitano muore.',
    )

    # Bonus della lega: M2M con through per override punti
    bonus_types = models.ManyToManyField(
        'BonusType', through='LeagueBonus', related_name='leagues', blank=True,
    )

    is_locked = models.BooleanField(default=False, help_text='Se True, la composizione delle squadre è bloccata.')
    search_wikipedia_langs = models.TextField(
        blank=True, default='',
        help_text='Lingue Wikipedia accettate (es. itwiki,enwiki). Vuoto = tutta Wikidata.',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-start_date', 'name']
        verbose_name = 'Lega'
        verbose_name_plural = 'Leghe'

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        # Genera il codice invito per le leghe private anche fuori dalle view
        # (shell/ORM/migration/admin): finora era valorizzato solo in
        # LeagueCreateView, quindi una lega privata creata altrove restava
        # senza codice e andava sistemata a mano.
        if self.visibility == self.VISIBILITY_PRIVATE and not self.invite_code:
            import secrets
            self.invite_code = secrets.token_urlsafe(8)
        super().save(*args, **kwargs)

    def get_absolute_url(self):
        from django.urls import reverse
        return reverse('league_detail', args=[self.slug])

    # ---- Helpers di stato ----
    def is_registration_open(self):
        today = timezone.now().date()
        return self.registration_opens <= today <= self.registration_closes

    def has_started(self):
        return timezone.now().date() >= self.start_date

    def is_finished(self):
        """True se la lega è conclusa (periodo di gioco terminato).

        Stesso test usato in `scoring.py` (bonus ultimo decesso) e in
        `emit_league_lifecycle` (notifica "lega conclusa"): la stagione è
        finita quando oggi supera `end_date`.
        """
        return timezone.now().date() > self.end_date

    def rosters_secret_now(self):
        """True se siamo nella finestra in cui le rose sono segrete.

        Sorgente di verità unica per la fase segreta pre-campionato: la usano
        `roster_hidden_for` e i gate lato view (statistiche, sync giocatori,
        feed calendario). Non duplicare la condizione altrove.
        """
        return self.secret_rosters_preseason and not self.has_started()

    def roster_hidden_for(self, user, team):
        """True se la rosa di `team` va nascosta a `user` (fase segreta pre-campionato).

        Vale per chiunque non sia il manager, staff e admin di lega inclusi (sono
        anche loro giocatori); il Django admin resta la scappatoia per i superuser.
        """
        if not self.rosters_secret_now():
            return False
        return not (user.is_authenticated and team.manager_id == user.pk)

    # ---- Permessi ----
    def is_owner(self, user):
        return user.is_authenticated and self.owner_id == user.pk

    def is_admin(self, user):
        if not user.is_authenticated:
            return False
        if self.is_owner(user) or user.is_staff:
            return True
        return self.memberships.filter(user=user, role=LeagueMembership.ROLE_ADMIN).exists()

    def is_member(self, user):
        if not user.is_authenticated:
            return False
        return self.memberships.filter(user=user).exists()

    def can_user_view(self, user):
        if self.visibility == self.VISIBILITY_PUBLIC:
            return user.is_authenticated
        return self.is_member(user) or self.is_admin(user)


class LeagueMembership(models.Model):
    ROLE_OWNER = 'owner'
    ROLE_ADMIN = 'admin'
    ROLE_MEMBER = 'member'
    ROLE_CHOICES = [
        (ROLE_OWNER, 'Owner'),
        (ROLE_ADMIN, 'Amministratore'),
        (ROLE_MEMBER, 'Membro'),
    ]

    league = models.ForeignKey(League, on_delete=models.CASCADE, related_name='memberships')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='league_memberships')
    role = models.CharField(max_length=10, choices=ROLE_CHOICES, default=ROLE_MEMBER)
    joined_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [('league', 'user')]
        verbose_name = 'Iscrizione lega'
        verbose_name_plural = 'Iscrizioni lega'
        ordering = ['-joined_at']

    def __str__(self):
        return f'{self.user.username} @ {self.league.name} ({self.role})'


class LeagueBonus(models.Model):
    """Through M2M: un BonusType attivo in una lega, eventualmente con override dei punti."""
    league = models.ForeignKey(League, on_delete=models.CASCADE, related_name='league_bonuses')
    bonus_type = models.ForeignKey('BonusType', on_delete=models.CASCADE, related_name='league_bonuses')
    is_active = models.BooleanField(default=True)
    override_points = models.IntegerField(
        null=True, blank=True,
        help_text='Punti specifici per questa lega. Se vuoto usa i punti del BonusType.'
    )
    override_formula = models.CharField(
        max_length=200, blank=True,
        help_text='Formula punti specifica per la lega (sovrascrive points_formula del BonusType).'
    )

    class Meta:
        unique_together = [('league', 'bonus_type')]
        verbose_name = 'Bonus di lega'
        verbose_name_plural = 'Bonus di lega'

    def __str__(self):
        return f'{self.bonus_type.name} ({self.league.name})'

    def compute_points(self, age=None):
        """Calcola i punti effettivi di questo bonus per la sua lega."""
        formula = (self.override_formula or self.bonus_type.points_formula or '').strip()
        if formula:
            allowed = set('0123456789+-*/(). agemax(),min')
            if all(c in allowed for c in formula) and '**' not in formula:
                try:
                    return int(eval(formula, {'__builtins__': {}}, {'age': age or 0, 'max': max, 'min': min}))
                except Exception:
                    pass
        if self.override_points is not None:
            return self.override_points
        return self.bonus_type.points


# Coppie (regex, etichetta) per riconoscere browser e OS da uno User-Agent.
# L'ordine conta: gli UA sono pieni di token esca (ogni browser dichiara
# "Safari", Edge e Opera dichiarano "Chrome"), quindi il caso più specifico
# deve essere testato prima.
_UA_BROWSERS = (
    (r'Edg[A-Z]?/', 'Edge'),
    (r'OPR/|Opera', 'Opera'),
    (r'SamsungBrowser', 'Samsung Internet'),
    (r'Firefox/|FxiOS/', 'Firefox'),
    (r'CriOS/|Chrome/|Chromium/', 'Chrome'),
    (r'Safari/', 'Safari'),
)

_UA_SYSTEMS = (
    (r'Android', 'Android'),
    (r'iPhone', 'iPhone'),
    (r'iPad', 'iPad'),
    (r'Windows', 'Windows'),
    (r'Mac OS X|Macintosh', 'macOS'),
    (r'CrOS', 'ChromeOS'),
    (r'Linux', 'Linux'),
)


def describe_user_agent(ua: str) -> str:
    """Etichetta leggibile per un dispositivo, es. 'Chrome su Android'.

    Serve solo a far riconoscere all'utente i propri dispositivi nell'elenco
    delle notifiche push: niente libreria esterna, niente pretese di
    esattezza sui client esotici.
    """
    ua = (ua or '').strip()
    if not ua:
        return 'Dispositivo sconosciuto'
    browser = next((label for pattern, label in _UA_BROWSERS if re.search(pattern, ua)), '')
    system = next((label for pattern, label in _UA_SYSTEMS if re.search(pattern, ua)), '')
    if browser and system:
        return f'{browser} su {system}'
    return browser or system or 'Dispositivo sconosciuto'


class PushSubscription(models.Model):
    """Endpoint Web Push (VAPID) registrato dal browser di un utente."""
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='push_subscriptions')
    endpoint = models.URLField(max_length=500, unique=True)
    p256dh = models.CharField(max_length=200)
    auth = models.CharField(max_length=100)
    user_agent = models.CharField(max_length=300, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = 'Iscrizione push'
        verbose_name_plural = 'Iscrizioni push'

    def __str__(self):
        return f'{self.user.username} ({self.endpoint[:50]}…)'

    @property
    def device_label(self):
        """Etichetta mostrata nell'elenco dispositivi del profilo."""
        return describe_user_agent(self.user_agent)

    def to_dict(self):
        return {
            'endpoint': self.endpoint,
            'keys': {'p256dh': self.p256dh, 'auth': self.auth},
        }


class SiteSettings(models.Model):
    wikidata_check_interval_hours = models.PositiveIntegerField(
        default=24,
        help_text="Periodo-obiettivo entro cui ogni giocatore viene ricontrollato su "
                  "Wikidata. I controlli sono distribuiti sui run dello scheduler.",
    )
    wikidata_check_schedule_hours = models.PositiveIntegerField(
        default=1,
        help_text="Ogni quante ore gira lo scheduler dei controlli (deve combaciare con "
                  "la cadenza reale del cron/compose). Usato per dimensionare la fetta di "
                  "giocatori controllati a ogni run e distribuire il carico su Wikidata.",
    )
    # Telemetria di check_deaths (game/monitoring.py): un decesso perso in
    # silenzio è il guasto peggiore che il gioco possa avere, quindi l'ultimo
    # esito si registra e un cron avvisa lo staff se i controlli si fermano.
    death_check_last_success_at = models.DateTimeField(null=True, blank=True, editable=False)
    death_check_last_failure_at = models.DateTimeField(null=True, blank=True, editable=False)
    death_check_consecutive_failures = models.PositiveIntegerField(default=0, editable=False)
    death_check_last_error = models.CharField(max_length=500, blank=True, editable=False)
    death_check_alerted_at = models.DateTimeField(null=True, blank=True, editable=False)

    class Meta:
        verbose_name = "Impostazioni sito"
        verbose_name_plural = "Impostazioni sito"

    def __str__(self):
        return "Impostazioni sito"

    @classmethod
    def get(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj


class SubstitutionReminder(models.Model):
    """Traccia i reminder di scadenza sostituzione già inviati per evitare duplicati."""
    team_member = models.ForeignKey(
        TeamMember, on_delete=models.CASCADE, related_name='reminders',
    )
    threshold_days = models.PositiveIntegerField(
        help_text='Soglia (giorni rimanenti) per cui questo reminder è stato inviato.',
    )
    sent_at = models.DateTimeField(auto_now_add=True)
    push_sent = models.BooleanField(default=False)
    email_sent = models.BooleanField(default=False)

    class Meta:
        verbose_name = 'Reminder sostituzione'
        verbose_name_plural = 'Reminder sostituzione'
        unique_together = [('team_member', 'threshold_days')]
        indexes = [models.Index(fields=['team_member', 'threshold_days'])]

    def __str__(self):
        return f'Reminder T-{self.threshold_days} per {self.team_member}'


class Notification(models.Model):
    """Notifica persistente nel feed in-app di un utente (stile inbox).

    È la sorgente di verità: ogni evento crea prima una riga qui, poi push ed
    email sono canali di consegna costruiti sopra (vedi game/notifications.py).
    I campi title/body/url sono denormalizzati: il feed non ricalcola nulla e
    resta stabile anche se i dati sorgente cambiano in seguito.
    """
    KIND_DEATH = 'death'
    KIND_DEATH_TEAM = 'death_team'
    KIND_SUBSTITUTION = 'substitution_reminder'
    KIND_PRESEASON_REMOVED = 'preseason_removed'
    KIND_LEAGUE_JOINED = 'league_joined'
    KIND_LEAGUE_STARTED = 'league_started'
    KIND_LEAGUE_ENDED = 'league_ended'
    KIND_TEAM_LOCKED = 'team_locked'
    KIND_LEAGUE_INVITE = 'league_invite'
    KIND_CHOICES = [
        (KIND_DEATH, 'Decesso'),
        (KIND_DEATH_TEAM, 'Decesso nella tua squadra'),
        (KIND_SUBSTITUTION, 'Reminder sostituzione'),
        (KIND_PRESEASON_REMOVED, 'Membro rimosso (decesso pre-stagione)'),
        (KIND_LEAGUE_JOINED, 'Nuovo iscritto alla lega'),
        (KIND_LEAGUE_STARTED, 'Lega iniziata'),
        (KIND_LEAGUE_ENDED, 'Lega conclusa'),
        (KIND_TEAM_LOCKED, 'Squadra bloccata'),
        (KIND_LEAGUE_INVITE, 'Invito a una nuova lega'),
    ]

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='notifications')
    kind = models.CharField(max_length=32, choices=KIND_CHOICES)
    title = models.CharField(max_length=255)
    body = models.TextField(blank=True)
    url = models.CharField(max_length=500, blank=True, help_text='Link relativo al target.')
    is_urgent = models.BooleanField(default=False)
    is_read = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    # Riferimenti opzionali per dedup e navigazione (non vincolano il testo salvato).
    death = models.ForeignKey(Death, null=True, blank=True, on_delete=models.SET_NULL, related_name='notifications')
    league = models.ForeignKey(League, null=True, blank=True, on_delete=models.SET_NULL, related_name='notifications')

    class Meta:
        verbose_name = 'Notifica'
        verbose_name_plural = 'Notifiche'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['user', 'is_read']),
            models.Index(fields=['user', '-created_at']),
        ]

    def __str__(self):
        return f'[{self.kind}] {self.title} → {self.user.username}'
