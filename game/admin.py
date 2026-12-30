from django.contrib import admin
from django.utils import timezone
from django.contrib import messages
from .models import (
    WikipediaPerson, BonusType, Team, TeamMember,
    Death, DeathBonus, UserProfile, PushSubscription,
    League, LeagueMembership, LeagueBonus, SiteSettings,
    Notification,
)
from . import person_sync, scoring


class LeagueMembershipInline(admin.TabularInline):
    model = LeagueMembership
    extra = 0
    fields = ('user', 'role', 'joined_at')
    readonly_fields = ('joined_at',)


class LeagueBonusInline(admin.TabularInline):
    model = LeagueBonus
    extra = 0
    fields = ('bonus_type', 'is_active', 'override_points', 'override_formula')
    autocomplete_fields = ('bonus_type',)


@admin.register(League)
class LeagueAdmin(admin.ModelAdmin):
    list_display = ('name', 'owner', 'visibility', 'start_date', 'end_date',
                    'max_non_captains', 'substitution_deadline_days', 'is_locked')
    list_filter = ('visibility', 'is_locked')
    search_fields = ('name', 'slug', 'owner__username')
    prepopulated_fields = {'slug': ('name',)}
    inlines = [LeagueMembershipInline, LeagueBonusInline]


@admin.register(LeagueMembership)
class LeagueMembershipAdmin(admin.ModelAdmin):
    list_display = ('user', 'league', 'role', 'joined_at')
    list_filter = ('role',)
    search_fields = ('user__username', 'league__name')


@admin.register(LeagueBonus)
class LeagueBonusAdmin(admin.ModelAdmin):
    list_display = ('league', 'bonus_type', 'is_active', 'override_points', 'override_formula')
    list_filter = ('is_active', 'league')
    search_fields = ('league__name', 'bonus_type__name')


class DeathBonusInline(admin.TabularInline):
    model = DeathBonus
    extra = 1
    fields = ('bonus_type', 'points_awarded', 'is_auto_detected', 'notes')


class TeamMemberInline(admin.TabularInline):
    model = TeamMember
    extra = 0
    fields = ('person', 'is_captain', 'is_original', 'replaced_by')
    raw_id_fields = ('person', 'replaced_by')
    readonly_fields = ('added_at',)
    fk_name = 'team'


@admin.register(WikipediaPerson)
class WikidataPersonAdmin(admin.ModelAdmin):
    list_display = ('name_it', 'wikidata_id', 'birth_date', 'death_date', 'is_dead', 'data_frozen', 'occupation', 'last_checked')
    list_filter = ('is_dead', 'data_frozen')
    search_fields = ('name_it', 'wikidata_id')
    readonly_fields = (
        'last_checked', 'summary_fetched_at', 'claims_cache',
        'alive_watermark_date', 'alive_watermark_precision',
        'alive_watermark_source', 'alive_watermark_source_id',
    )
    actions = ['refresh_from_wikidata']

    @admin.action(description='Aggiorna da Wikidata (forza anche dati congelati)')
    def refresh_from_wikidata(self, request, queryset):
        """Operator-requested refresh through the shared synchronization core.

        ``data_frozen`` protects automatic/background refreshes. A superuser
        explicitly selecting this admin action is the manual override, so the
        domain service is called with ``force=True`` and a success is counted
        only after the sync returns without error.
        """
        from wikidata_api.client import WikidataClient
        client = WikidataClient()
        updated = 0
        failed = 0
        for person in queryset:
            try:
                entity = client.get_entity(person.wikidata_id)
                person_sync.sync_person_from_entity(
                    person, entity, client=client, force=True,
                )
                updated += 1
            except Exception as e:
                failed += 1
                self.message_user(
                    request,
                    f'Errore per {person.wikidata_id}: {e}',
                    messages.WARNING,
                )
        level = messages.SUCCESS if failed == 0 else messages.WARNING
        self.message_user(
            request,
            f'{updated} persone aggiornate; {failed} errori.',
            level,
        )


@admin.register(BonusType)
class BonusTypeAdmin(admin.ModelAdmin):
    list_display = ('name', 'league', 'points', 'points_formula', 'detection_method',
                    'wikidata_property', 'wikidata_value', 'age_formula',
                    'is_active', 'ordering')
    list_editable = ('ordering', 'is_active', 'points')
    list_filter = ('detection_method', 'is_active', 'league')
    search_fields = ('name',)


@admin.register(Team)
class TeamAdmin(admin.ModelAdmin):
    list_display = ('name', 'manager', 'league', 'jolly_month', 'member_count', 'team_score', 'is_locked')
    list_filter = ('league', 'is_locked')
    search_fields = ('name', 'manager__username', 'league__name')
    autocomplete_fields = ('league',)
    raw_id_fields = ('manager',)
    inlines = [TeamMemberInline]
    readonly_fields = ('team_score',)

    def member_count(self, obj):
        return obj.members.filter(replaced_by=None).count()
    member_count.short_description = 'Membri attivi'

    def team_score(self, obj):
        return scoring.compute_team_total_score(obj)
    team_score.short_description = 'Punteggio'


@admin.register(Death)
class DeathAdmin(admin.ModelAdmin):
    list_display = ('person', 'death_date', 'death_age', 'source', 'is_confirmed', 'confirmed_by')
    list_filter = ('is_confirmed', 'source')
    search_fields = ('person__name_it',)
    readonly_fields = ('created_at',)
    inlines = [DeathBonusInline]
    actions = ['confirm_deaths', 'unconfirm_deaths', 'detect_bonuses_action']

    @admin.action(description='Conferma morti selezionati')
    def confirm_deaths(self, request, queryset):
        count = 0
        for death in queryset.filter(is_confirmed=False):
            death.is_confirmed = True
            death.confirmed_at = timezone.now()
            death.confirmed_by = request.user
            death.save()
            death.person.is_dead = True
            death.person.save(update_fields=['is_dead'])
            count += 1
        self.message_user(request, f'{count} decessi confermati.')

    @admin.action(description='Revoca conferma morti selezionati')
    def unconfirm_deaths(self, request, queryset):
        # update() non passa dai signal: nessuna notifica alla revoca.
        # Per escludere la persona dai check automatici successivi impostare
        # anche data_frozen=True sulla WikipediaPerson.
        count = queryset.filter(is_confirmed=True).update(
            is_confirmed=False, confirmed_at=None, confirmed_by=None,
        )
        self.message_user(request, f'{count} conferme revocate.')

    @admin.action(description='Auto-rileva bonus da Wikidata')
    def detect_bonuses_action(self, request, queryset):
        from wikidata_api.client import WikidataClient
        client = WikidataClient()
        bonus_types = BonusType.objects.filter(
            is_active=True,
            detection_method__in=['wikidata', 'age']
        )
        total = 0
        for death in queryset:
            person = death.person
            detected = client.detect_bonuses(person.wikidata_id, person.claims_cache, bonus_types)
            for bt in detected:
                _, created = DeathBonus.objects.get_or_create(
                    death=death, bonus_type=bt,
                    defaults={'points_awarded': bt.points, 'is_auto_detected': True}
                )
                if created:
                    total += 1
            # Age-based
            age = person.get_age_at_death()
            if age is not None:
                for bt in bonus_types.filter(detection_method='age'):
                    if client.detect_age_bonus(age, bt):
                        _, created = DeathBonus.objects.get_or_create(
                            death=death, bonus_type=bt,
                            defaults={'points_awarded': bt.points, 'is_auto_detected': True}
                        )
                        if created:
                            total += 1
        self.message_user(request, f'{total} bonus rilevati.')


@admin.register(DeathBonus)
class DeathBonusAdmin(admin.ModelAdmin):
    list_display = ('death', 'bonus_type', 'points_awarded', 'is_auto_detected')
    list_filter = ('bonus_type', 'is_auto_detected')
    search_fields = ('death__person__name_it',)


@admin.register(UserProfile)
class UserProfileAdmin(admin.ModelAdmin):
    list_display = ('user', 'theme_preference')
    list_filter = ('theme_preference',)
    search_fields = ('user__username', 'user__email')


@admin.register(Notification)
class NotificationAdmin(admin.ModelAdmin):
    list_display = ('user', 'kind', 'title', 'is_urgent', 'is_read', 'created_at')
    list_filter = ('kind', 'is_read', 'is_urgent')
    search_fields = ('user__username', 'title', 'body')
    date_hierarchy = 'created_at'
    raw_id_fields = ('user', 'death', 'league')


@admin.register(PushSubscription)
class PushSubscriptionAdmin(admin.ModelAdmin):
    list_display = ('user', 'device_label', 'endpoint_short', 'created_at', 'last_used_at')
    search_fields = ('user__username', 'endpoint')
    readonly_fields = ('created_at', 'last_used_at')

    def endpoint_short(self, obj):
        return obj.endpoint[:60] + '…' if len(obj.endpoint) > 60 else obj.endpoint
    endpoint_short.short_description = 'Endpoint'


@admin.register(SiteSettings)
class SiteSettingsAdmin(admin.ModelAdmin):
    fields = (
        'wikidata_check_interval_hours', 'wikidata_check_schedule_hours',
        'death_check_status', 'death_check_last_success_at', 'death_check_last_failure_at',
        'death_check_consecutive_failures', 'death_check_last_error',
    )
    readonly_fields = (
        'death_check_status', 'death_check_last_success_at', 'death_check_last_failure_at',
        'death_check_consecutive_failures', 'death_check_last_error',
    )

    @admin.display(description='Stato controlli decessi')
    def death_check_status(self, obj):
        from .monitoring import death_check_health
        return death_check_health(obj)['status']

    def has_add_permission(self, request):
        return not SiteSettings.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False
