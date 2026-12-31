import logging
import re
import threading
import time
import requests
from datetime import date
from typing import NamedTuple
from django.conf import settings
from django.core.cache import cache
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from . import sparql as sparql_templates


class DateClaim(NamedTuple):
    day: date | None = None
    year: int | None = None
    time: str | None = None
    precision: int | None = None
    rank: str | None = None


logger = logging.getLogger(__name__)

# Session condivisa a livello di modulo: riusa connessioni/TLS tra richieste
# consecutive nello stesso processo. requests.Session non è formalmente
# thread-safe, ma qui gli header sono impostati una sola volta, non ci sono
# cookie (GET stateless) e il PoolManager urllib3 sottostante è thread-safe;
# con i worker sync di Gunicorn non c'è comunque concorrenza intra-processo.
_session = None
_session_lock = threading.Lock()

# Timestamp (monotonic) dell'ultima richiesta: il throttle si applica solo
# tra richieste consecutive, mai prima della prima.
_last_request_ts = 0.0
_throttle_lock = threading.Lock()


def _shared_session():
    global _session
    with _session_lock:
        if _session is None:
            ua = getattr(settings, 'WIKIDATA_USER_AGENT', 'Fantamorte/1.0')
            s = requests.Session()
            s.headers.update({'User-Agent': ua, 'Accept': 'application/json'})
            retry = Retry(
                total=1, connect=1, read=0,
                # 429 = throttling di WDQS, che indica quanto aspettare in
                # `Retry-After`: senza, la richiesta fallirebbe e il run del
                # cron salterebbe la rilevazione per quel giro.
                status_forcelist=(429, 500, 502, 503, 504),
                # POST incluso perché le SPARQL si mandano in POST (query
                # lunghe): è pur sempre una lettura, ripeterla è sicuro.
                allowed_methods=frozenset(['GET', 'POST']),
                backoff_factor=0.5,
                respect_retry_after_header=True,
            )
            s.mount('https://', HTTPAdapter(max_retries=retry, pool_maxsize=10))
            _session = s
    return _session


def _reset_session_for_tests():
    global _session, _last_request_ts
    with _session_lock:
        _session = None
    with _throttle_lock:
        _last_request_ts = 0.0


def _throttle(delay):
    global _last_request_ts
    if delay <= 0:
        return
    with _throttle_lock:
        wait = delay - (time.monotonic() - _last_request_ts)
        if wait > 0:
            time.sleep(wait)
        _last_request_ts = time.monotonic()


SEARCH_THUMB_WIDTH = 120


def _search_thumb(uri):
    """URI P18 restituito da WDQS (`http://commons…/Special:FilePath/X.jpg`)
    → thumbnail https piccola per la lista dei risultati."""
    if not uri or 'Special:FilePath/' not in uri:
        return ''
    if uri.startswith('http://'):
        uri = 'https://' + uri[len('http://'):]
    return f'{uri}?width={SEARCH_THUMB_WIDTH}'


def _year_of(xsd_datetime):
    match = re.match(r'^(-?\d{1,4})-', xsd_datetime or '')
    if not match:
        return None
    year = int(match.group(1))
    return year if year > 0 else None


class WikidataClient:
    ENTITY_URL = 'https://www.wikidata.org/wiki/Special:EntityData/{}.json'
    SPARQL_URL = 'https://query.wikidata.org/sparql'
    IT_WIKI_API = 'https://it.wikipedia.org/w/api.php'

    # TTL della cache dei check gerarchici bonus: la gerarchia dei claim
    # Wikidata è quasi immutabile, 7 giorni evitano ri-ASK costosi.
    BONUS_CHECK_CACHE_TTL = 7 * 24 * 3600

    def __init__(self):
        self.delay = getattr(settings, 'WIKIDATA_REQUEST_DELAY', 0.5)
        # Timeout sovrascrivibili per-istanza: le viste interattive possono
        # abbassarli per fallire in fretta (vedi PersonSearchView).
        self.timeout = 15
        self.sparql_timeout = 30
        self.session = _shared_session()

    def _get(self, url, params=None, timeout=None):
        _throttle(self.delay)
        resp = self.session.get(url, params=params, timeout=timeout or self.timeout)
        resp.raise_for_status()
        return resp.json()

    def _sparql(self, query, timeout=None):
        """Esegue una SPARQL in POST.

        In GET la query viaggia nella query string e si sbatte contro il tetto
        di lunghezza dell'URI (~8 KB sui server Wikimedia): con un `VALUES` da
        qualche centinaio di QID ci si arriva. In POST il limite non c'è.
        """
        _throttle(self.delay)
        resp = self.session.post(
            self.SPARQL_URL,
            params={'format': 'json'},
            data={'query': query},
            timeout=timeout or self.sparql_timeout,
        )
        resp.raise_for_status()
        return resp.json()

    def search_by_italian_name(self, name, require_wikis=None):
        """Cerca persone su Wikidata per nome.

        Ritorna `(results, sparql_failed)`: una lista di dict e un flag che
        indica se il filtro SPARQL ha fallito (in tal caso i risultati non sono
        filtrati per umano/lingua).
        """
        # Step 1: search Wikidata entities by Italian label/alias
        data = self._get('https://www.wikidata.org/w/api.php', {
            'action': 'wbsearchentities',
            'search': name,
            'language': 'it',
            'type': 'item',
            'limit': 20,
            'format': 'json',
        })
        candidates = data.get('search', [])
        if not candidates:
            return [], False

        # Step 2: SPARQL to filter P31=Q5 (human) and get itwiki title in one shot.
        # This is much lighter than wbgetentities with props=claims.
        values = ' '.join(f'wd:{c["id"]}' for c in candidates)
        if require_wikis:
            union_clauses = ' UNION '.join(
                f'{{ ?wp schema:about ?item ; schema:isPartOf <https://{w[:-4]}.wikipedia.org/> . }}'
                for w in require_wikis
            )
            wiki_filter = f'  FILTER EXISTS {{ {union_clauses} }}'
        else:
            wiki_filter = ''
        query = sparql_templates.HUMAN_SEARCH_QUERY.format(values=values, wiki_filter=wiki_filter)
        try:
            sparql_data = self._sparql(query)
        except Exception:
            logger.warning(
                'SPARQL timeout/error during search for %r, returning unfiltered wbsearchentities results', name
            )
            fallback = [
                {
                    'wikidata_id': c['id'],
                    'name_it': c.get('label', c['id']),
                    'description': c.get('description', ''),
                    'wikipedia_url_it': '',
                }
                for c in candidates
            ]
            return fallback, True

        human_map = {}  # qid -> (itwiki_title, image_url, birth_year)
        for binding in sparql_data.get('results', {}).get('bindings', []):
            qid = binding['item']['value'].split('/')[-1]
            human_map[qid] = (
                binding.get('itwikiTitle', {}).get('value', ''),
                _search_thumb(binding.get('image', {}).get('value', '')),
                _year_of(binding.get('birthDate', {}).get('value', '')),
            )

        results = []
        for candidate in candidates:
            qid = candidate['id']
            if qid not in human_map:
                continue
            wiki_title, image_url, birth_year = human_map[qid]
            results.append({
                'wikidata_id': qid,
                'name_it': candidate.get('label', qid),
                'description': candidate.get('description', ''),
                'wikipedia_url_it': f'https://it.wikipedia.org/wiki/{wiki_title.replace(" ", "_")}' if wiki_title else '',
                'image_url': image_url,
                'birth_year': birth_year,
            })
        return results, False

    def get_entity(self, wikidata_id):
        if not re.fullmatch(r'Q\d+', str(wikidata_id)):
            raise ValueError(f'QID Wikidata non valido: {wikidata_id!r}')
        data = self._get(self.ENTITY_URL.format(wikidata_id))
        entity = data.get('entities', {}).get(wikidata_id, {})
        labels = entity.get('labels', {})
        descriptions = entity.get('descriptions', {})
        claims = entity.get('claims', {})

        # Fallback label: it → mul → en → QID. La lingua speciale `mul` è la
        # label "di default per tutte le lingue" di Wikidata: certe entità
        # (es. Q22686) hanno SOLO quella, senza il fallback resterebbe il QID.
        name_it = (
            labels.get('it', {}).get('value')
            or labels.get('mul', {}).get('value')
            or labels.get('en', {}).get('value')
            or wikidata_id
        )
        name_en = labels.get('en', {}).get('value', '')
        description_it = (
            descriptions.get('it', {}).get('value')
            or descriptions.get('mul', {}).get('value')
            or descriptions.get('en', {}).get('value')
            or ''
        )

        birth = self._select_date_claim(claims.get('P569', []))
        death = self._select_date_claim(claims.get('P570', []))

        sitelinks = entity.get('sitelinks', {})
        wiki_title = sitelinks.get('itwiki', {}).get('title', '')
        wikipedia_url = f'https://it.wikipedia.org/wiki/{wiki_title.replace(" ", "_")}' if wiki_title else ''

        image_url = self._build_commons_image_url(claims.get('P18', []))
        # Occupazione e cittadinanza risolte con UNA sola wbgetentities.
        occ_qids = self._qids_from_claims(claims.get('P106', []), limit=4)
        nat_qids = self._qids_from_claims(claims.get('P27', []), limit=2)
        try:
            labels = self._fetch_labels(list(dict.fromkeys(occ_qids + nat_qids)))
            occupation = ', '.join(labels[q] for q in occ_qids if q in labels)
            nationality = ', '.join(labels[q] for q in nat_qids if q in labels)
        except Exception:
            # None = non determinabile (es. timeout label lookup); il diff lo ignora.
            logger.warning('Recupero label occupation/nationality fallito per %s',
                           wikidata_id, exc_info=True)
            occupation = None
            nationality = None

        return {
            'name_it': name_it,
            'name_en': name_en,
            'description_it': description_it,
            'birth_date': birth.day,
            'birth_year': birth.year,
            'birth_precision': birth.precision,
            'birth_time': birth.time,
            'birth_rank': birth.rank,
            'death_date': death.day,
            'death_year': death.year,
            'death_precision': death.precision,
            'death_time': death.time,
            'death_rank': death.rank,
            'wikipedia_url_it': wikipedia_url,
            'wiki_title_it': wiki_title,
            'image_url': image_url,
            'occupation': occupation,
            'nationality': nationality,
            'claims_cache': {k: v for k, v in claims.items()},
        }

    def get_summary(self, wiki_title):
        """Restituisce l'estratto introduttivo della pagina Wikipedia italiana."""
        if not wiki_title:
            return ''
        data = self._get(self.IT_WIKI_API, {
            'action': 'query',
            'titles': wiki_title,
            'prop': 'extracts',
            'exintro': 1,
            'explaintext': 1,
            'redirects': 1,
            'format': 'json',
        })
        pages = data.get('query', {}).get('pages', {})
        for page in pages.values():
            extract = page.get('extract')
            if extract:
                return extract.strip()
        return ''

    COMMONS_API = 'https://commons.wikimedia.org/w/api.php'
    COMMONS_BATCH = 50  # limite di `titles` per richiesta dell'API MediaWiki

    def get_image_credits(self, filenames):
        """Autore, licenza e pagina di una lista di file Commons.

        Ritorna `{filename: {author, license, license_url, page_url}}`, in
        blocchi da 50 titoli per richiesta. I file inesistenti mancano dal
        dict. `Artist` in extmetadata è HTML: si tiene solo il testo.
        """
        from django.utils.html import strip_tags
        import html as html_lib

        credits = {}
        names = [f for f in dict.fromkeys(filenames) if f]
        for i in range(0, len(names), self.COMMONS_BATCH):
            chunk = names[i:i + self.COMMONS_BATCH]
            data = self._get(self.COMMONS_API, {
                'action': 'query',
                'titles': '|'.join(f'File:{n}' for n in chunk),
                'prop': 'imageinfo',
                'iiprop': 'extmetadata|url',
                'iiextmetadatafilter': 'Artist|LicenseShortName|LicenseUrl',
                'format': 'json',
            })
            query = data.get('query', {})
            # L'API normalizza i titoli (underscore → spazio, iniziale
            # maiuscola): si rimappa sul nome richiesto.
            back = {n['to']: n['from'] for n in query.get('normalized', [])}
            for page in query.get('pages', {}).values():
                info = (page.get('imageinfo') or [None])[0]
                if not info:
                    continue
                title = back.get(page.get('title', ''), page.get('title', ''))
                name = title.split(':', 1)[-1]
                meta = info.get('extmetadata', {})
                author = html_lib.unescape(strip_tags(meta.get('Artist', {}).get('value', ''))).strip()
                credits[name] = {
                    'author': ' '.join(author.split())[:200],
                    'license': meta.get('LicenseShortName', {}).get('value', '')[:100],
                    'license_url': meta.get('LicenseUrl', {}).get('value', ''),
                    'page_url': info.get('descriptionurl', ''),
                }
        return credits

    def _build_commons_image_url(self, claim_list):
        if not claim_list:
            return ''
        snak = claim_list[0].get('mainsnak', {})
        if snak.get('snaktype') != 'value':
            return ''
        filename = snak.get('datavalue', {}).get('value')
        if not filename:
            return ''
        # Special:FilePath ridireziona all'immagine reale, gestendo redirect e dimensioni.
        from urllib.parse import quote
        return f'https://commons.wikimedia.org/wiki/Special:FilePath/{quote(filename)}?width=400'

    def _qids_from_claims(self, claim_list, limit=4):
        """Estrae i QID delle entità referenziate da una lista di claims."""
        qids = []
        for claim in claim_list[:limit]:
            snak = claim.get('mainsnak', {})
            if snak.get('snaktype') != 'value':
                continue
            dv = snak.get('datavalue', {})
            if dv.get('type') != 'wikibase-entityid':
                continue
            qid = dv.get('value', {}).get('id')
            if qid:
                qids.append(qid)
        return qids

    def _fetch_labels(self, qids, lang='it'):
        """Risolve le label di una lista di QID con una sola wbgetentities.

        Ritorna un dict {qid: label}; i QID senza label vengono omessi.
        """
        if not qids:
            return {}
        params = {
            'action': 'wbgetentities',
            'ids': '|'.join(qids),
            'props': 'labels',
            'languages': f'{lang}|mul|en',
            'format': 'json',
        }
        data = self._get('https://www.wikidata.org/w/api.php', params)
        entities = data.get('entities', {})
        labels = {}
        for qid in qids:
            lbls = entities.get(qid, {}).get('labels', {})
            lbl = (lbls.get(lang) or lbls.get('mul') or lbls.get('en') or {}).get('value')
            if lbl:
                labels[qid] = lbl
        return labels

    def _parse_date_claim(self, claim_list):
        selected = self._select_date_claim(claim_list)
        return selected.day, selected.year

    @staticmethod
    def _select_date_claim(claim_list):
        """Preferisci il rango, poi la precisione e infine la data originale."""
        candidates = []
        for claim in claim_list:
            rank = claim.get('rank', 'normal')
            snak = claim.get('mainsnak', {})
            if rank not in ('preferred', 'normal') or snak.get('snaktype') != 'value':
                continue
            value = snak.get('datavalue', {}).get('value')
            if not isinstance(value, dict):
                continue
            raw = value.get('time')
            precision = value.get('precision')
            if not isinstance(raw, str) or not isinstance(precision, int) or precision < 9:
                continue
            try:
                year, month, day = map(int, raw.lstrip('+').split('T')[0].split('-'))
                if not 1 <= year <= 9999 or (precision >= 10 and not 1 <= month <= 12):
                    continue
                exact = date(year, month, day) if precision >= 11 else None
            except ValueError:
                continue
            candidates.append(DateClaim(exact, year, raw, precision, rank))

        return max(candidates, default=DateClaim(),
                   key=lambda c: (c.rank == 'preferred', c.precision, c.time))

    # Dimensione massima del blocco `VALUES` per richiesta. Il POST toglie il
    # tetto di lunghezza dell'URI, ma una query con migliaia di QID nel
    # `VALUES` resta comunque più lenta e più a rischio di timeout lato WDQS:
    # con --force (niente rotazione a fette) il pool può superare facilmente
    # questa soglia su un'istanza con molte leghe storiche.
    DEATH_CHECK_CHUNK_SIZE = 200

    def check_deaths_batch(self, wikidata_ids):
        """QID, tra quelli passati, che su Wikidata hanno una data di morte."""
        if not wikidata_ids:
            return []
        dead = []
        for i in range(0, len(wikidata_ids), self.DEATH_CHECK_CHUNK_SIZE):
            chunk = wikidata_ids[i:i + self.DEATH_CHECK_CHUNK_SIZE]
            values = ' '.join(f'wd:{qid}' for qid in chunk)
            query = sparql_templates.DEATH_CHECK_QUERY.format(values=values)
            data = self._sparql(query)
            for binding in data.get('results', {}).get('bindings', []):
                uri = binding.get('item', {}).get('value', '')
                qid = uri.split('/')[-1]
                if qid:
                    dead.append(qid)
        return dead

    def qids_with_sitelinks(self, wikidata_ids, wikis):
        """QID, tra quelli passati, con una pagina in almeno una delle wiki
        (codici `itwiki`, `enwiki`…). Stesso spezzamento in lotti di
        `check_deaths_batch`."""
        qids = [q for q in wikidata_ids if re.fullmatch(r'Q\d+', str(q))]
        langs = [w[:-4] for w in wikis if re.fullmatch(r'[a-z_]+wiki', w)]
        if not qids or not langs:
            return set()
        sites = ' '.join(
            f'<https://{lang.replace("_", "-")}.wikipedia.org/>' for lang in langs)
        found = set()
        for i in range(0, len(qids), self.DEATH_CHECK_CHUNK_SIZE):
            chunk = qids[i:i + self.DEATH_CHECK_CHUNK_SIZE]
            values = ' '.join(f'wd:{qid}' for qid in chunk)
            query = sparql_templates.SITELINK_FILTER_QUERY.format(values=values, sites=sites)
            data = self._sparql(query)
            for binding in data.get('results', {}).get('bindings', []):
                qid = binding.get('item', {}).get('value', '').split('/')[-1]
                if qid:
                    found.add(qid)
        return found

    def detect_bonuses(self, wikidata_id, claims_cache, bonus_types):
        detected = []
        for bt in bonus_types:
            if bt.detection_method == 'wikidata':
                if self._check_wikidata_bonus(wikidata_id, bt, claims_cache):
                    detected.append(bt)
            elif bt.detection_method == 'age':
                pass  # age-based detection happens in check_deaths command with actual age
        return detected

    def _check_wikidata_bonus(self, wikidata_id, bonus_type, claims_cache):
        prop = bonus_type.wikidata_property
        value = bonus_type.wikidata_value
        # I P/Q id possono arrivare da input utente (bonus personalizzati di
        # lega): il formato va validato prima di interpolarli nella SPARQL.
        if not prop or not re.fullmatch(r'P\d+', prop):
            return False
        if prop not in claims_cache:
            return False
        if not value:
            return True
        # `value` può contenere più QID separati da virgola (es. Q7191,Q47170):
        # il bonus scatta se il claim soddisfa uno qualsiasi dei target. Serve
        # per premi che su Wikidata non condividono una radice comune — es. il
        # Nobel per l'Economia (Q47170) non è sottoclasse di "Premio Nobel"
        # (Q7191). Ogni QID è validato prima di finire nella SPARQL.
        targets = [v for v in (t.strip() for t in value.split(',')) if v]
        if not targets or not all(re.fullmatch(r'Q\d+', v) for v in targets):
            return False
        target_set = set(targets)
        # 1) Match esatto sui claim in cache: nessuna richiesta di rete.
        claims = claims_cache.get(prop, [])
        for claim in claims:
            snak = claim.get('mainsnak', {})
            if snak.get('snaktype') == 'value':
                dv = snak.get('datavalue', {})
                if dv.get('type') == 'wikibase-entityid':
                    if dv.get('value', {}).get('id') in target_set:
                        return True
        # 2) Match gerarchico via SPARQL: il claim può puntare a una
        # istanza/sottoclasse/parte di uno dei target (es. P166=Q38104 "Nobel
        # per la fisica" per il bonus generico Q7191 "Premio Nobel").
        # Il risultato è cachato: il property path (P31|P279|P361)* è la
        # query più a rischio timeout su WDQS, meglio non ripeterla. La chiave
        # usa `value` grezzo (tutta la lista) → resta allineata con
        # invalidate_person_bonus_caches in game/scoring.py.
        cache_key = f'wd_bonus:{wikidata_id}:{prop}:{value}'
        cached = cache.get(cache_key)
        if cached is not None:
            return cached
        query = sparql_templates.PROPERTY_VALUE_CHECK_QUERY.format(
            qid=wikidata_id, prop=prop,
            targets=' '.join(f'wd:{v}' for v in targets),
        )
        try:
            result = self._sparql(query)
            found = bool(result.get('boolean', False))
        except Exception:
            logger.warning('Check gerarchico %s %s=%s fallito', wikidata_id, prop, value, exc_info=True)
            return False
        cache.set(cache_key, found, self.BONUS_CHECK_CACHE_TTL)
        return found

    def detect_age_bonus(self, age, bonus_type):
        if bonus_type.detection_method != 'age' or not bonus_type.age_formula:
            return False
        formula = bonus_type.age_formula.strip()
        # Safe eval: only allow simple comparisons with `age`
        allowed = set('age<>=!0123456789 ')
        if not all(c in allowed for c in formula):
            return False
        try:
            return bool(eval(formula, {'age': age, '__builtins__': {}}))  # noqa: S307
        except Exception:
            return False
