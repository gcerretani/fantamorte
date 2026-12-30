"""Test unitari del client Wikidata, senza alcuna richiesta di rete.

Coprono solo le funzioni pure/whitelist (`detect_age_bonus`,
`_parse_date_claim`, validazione QID di `get_entity`). Qualsiasi chiamata di
rete viene bloccata patchando `WikidataClient._get` così un eventuale bug
che la invocasse comunque farebbe fallire il test.
"""
import calendar
import random
from datetime import date
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.test import TestCase

from game.models import BonusType
from . import client as client_module
from . import sparql as sparql_templates
from .client import WikidataClient


class DetectAgeBonusTest(TestCase):
    """`WikidataClient.detect_age_bonus`: whitelist di eval sulla formula età."""

    def setUp(self):
        self.client = WikidataClient()

    def _bonus(self, detection_method=BonusType.DETECTION_AGE, age_formula='age < 60'):
        # Istanza in memoria: non serve salvarla, la funzione legge solo gli attributi.
        return BonusType(
            name='Test', points=10,
            detection_method=detection_method, age_formula=age_formula,
        )

    def test_formula_vera_per_eta_sotto_soglia(self):
        bonus = self._bonus(age_formula='age < 60')
        self.assertTrue(self.client.detect_age_bonus(50, bonus))

    def test_formula_falsa_per_eta_sopra_soglia(self):
        bonus = self._bonus(age_formula='age < 60')
        self.assertFalse(self.client.detect_age_bonus(70, bonus))

    def test_formula_con_caratteri_fuori_whitelist_torna_false(self):
        bonus = self._bonus(age_formula='__import__("os").system("echo hack")')
        self.assertFalse(self.client.detect_age_bonus(50, bonus))

    def test_detection_method_diverso_da_age_torna_false(self):
        bonus = self._bonus(
            detection_method=BonusType.DETECTION_MANUAL, age_formula='age < 60',
        )
        self.assertFalse(self.client.detect_age_bonus(50, bonus))

    def test_formula_vuota_torna_false(self):
        bonus = self._bonus(age_formula='')
        self.assertFalse(self.client.detect_age_bonus(50, bonus))


class GetEntityInvalidQidTest(TestCase):
    """`get_entity` deve validare il QID PRIMA di fare qualunque richiesta HTTP."""

    def setUp(self):
        self.client = WikidataClient()

    def _assert_rejected_without_network(self, qid):
        with patch.object(
            self.client, '_get',
            side_effect=AssertionError('_get non deve essere chiamato per un QID non valido'),
        ):
            with self.assertRaises(ValueError):
                self.client.get_entity(qid)

    def test_qid_con_path_traversal_viene_rifiutato(self):
        self._assert_rejected_without_network('../evil')

    def test_qid_con_sql_injection_viene_rifiutato(self):
        self._assert_rejected_without_network('Q12; DROP TABLE')

    def test_qid_senza_prefisso_q_viene_rifiutato(self):
        self._assert_rejected_without_network('12345')

    def test_qid_vuoto_viene_rifiutato(self):
        self._assert_rejected_without_network('')


class ParseDateClaimTest(TestCase):
    """`_parse_date_claim` interpreta le date Wikidata (formato +YYYY-MM-DDT...)."""

    def setUp(self):
        self.client = WikidataClient()

    def test_claim_ben_formato_con_precisione_giorno(self):
        claims = [{
            'mainsnak': {
                'snaktype': 'value',
                'datavalue': {'value': {'time': '+1990-05-12T00:00:00Z', 'precision': 11}},
            },
        }]
        result_date, result_year = self.client._parse_date_claim(claims)
        self.assertEqual(result_date, date(1990, 5, 12))
        self.assertEqual(result_year, 1990)

    def test_claim_con_sola_precisione_anno(self):
        claims = [{
            'mainsnak': {
                'snaktype': 'value',
                'datavalue': {'value': {'time': '+1990-00-00T00:00:00Z', 'precision': 9}},
            },
        }]
        result_date, result_year = self.client._parse_date_claim(claims)
        self.assertIsNone(result_date)
        self.assertEqual(result_year, 1990)

    def test_claim_lista_vuota(self):
        result_date, result_year = self.client._parse_date_claim([])
        self.assertIsNone(result_date)
        self.assertIsNone(result_year)

    def test_claim_con_snaktype_novalue(self):
        claims = [{'mainsnak': {'snaktype': 'novalue'}}]
        result_date, result_year = self.client._parse_date_claim(claims)
        self.assertIsNone(result_date)
        self.assertIsNone(result_year)

    def test_claim_senza_campo_time(self):
        claims = [{
            'mainsnak': {
                'snaktype': 'value',
                'datavalue': {'value': {'time': '', 'precision': 11}},
            },
        }]
        result_date, result_year = self.client._parse_date_claim(claims)
        self.assertIsNone(result_date)
        self.assertIsNone(result_year)


class HierarchicalBonusCheckTest(TestCase):
    """_check_wikidata_bonus: match esatto in cache, poi gerarchico via SPARQL."""

    class FakeBonus:
        def __init__(self, prop, value):
            self.wikidata_property = prop
            self.wikidata_value = value

    def setUp(self):
        cache.clear()  # gli ASK gerarchici sono cachati tra i test

    def _claims(self, prop, qid):
        return {prop: [{'mainsnak': {'snaktype': 'value', 'datavalue': {
            'type': 'wikibase-entityid', 'value': {'id': qid}}}}]}

    def test_match_esatto_senza_rete(self):
        client = WikidataClient()
        with patch.object(WikidataClient, '_sparql', side_effect=AssertionError('rete non attesa')):
            ok = client._check_wikidata_bonus(
                'Q937', self.FakeBonus('P166', 'Q7191'), self._claims('P166', 'Q7191'))
        self.assertTrue(ok)

    def test_match_gerarchico_via_sparql(self):
        # Einstein: P166=Q38104 (Nobel per la fisica), bonus generico Q7191.
        client = WikidataClient()
        with patch.object(WikidataClient, '_sparql', return_value={'boolean': True}) as mock_sparql:
            ok = client._check_wikidata_bonus(
                'Q937', self.FakeBonus('P166', 'Q7191'), self._claims('P166', 'Q38104'))
        self.assertTrue(ok)
        query = mock_sparql.call_args[0][0]
        self.assertIn('wd:Q937', query)
        self.assertIn('wdt:P166', query)
        self.assertIn('wd:Q7191', query)

    def test_gerarchia_negativa(self):
        client = WikidataClient()
        with patch.object(WikidataClient, '_sparql', return_value={'boolean': False}):
            ok = client._check_wikidata_bonus(
                'Q937', self.FakeBonus('P166', 'Q99999'), self._claims('P166', 'Q38104'))
        self.assertFalse(ok)

    def test_proprieta_o_valore_malformati_rifiutati(self):
        client = WikidataClient()
        claims = self._claims('P166', 'Q38104')
        with patch.object(WikidataClient, '_sparql', side_effect=AssertionError('rete non attesa')):
            self.assertFalse(client._check_wikidata_bonus(
                'Q937', self.FakeBonus('P166} UNION {evil', 'Q7191'), claims))
            self.assertFalse(client._check_wikidata_bonus(
                'Q937', self.FakeBonus('P166', 'Q7191 . ?x ?y ?z'), claims))

    def test_solo_presenza_proprieta(self):
        client = WikidataClient()
        ok = WikidataClient()._check_wikidata_bonus(
            'Q937', self.FakeBonus('P39', ''), self._claims('P39', 'Q11696'))
        self.assertTrue(ok)

    def test_multi_qid_match_esatto_su_secondo_valore(self):
        """Value con più QID (Q7191,Q47170): il claim che punta al secondo
        target matcha in modo esatto, senza rete. Copre il Nobel Economia
        (Q47170), che su Wikidata non è sottoclasse di "Premio Nobel"."""
        client = WikidataClient()
        with patch.object(WikidataClient, '_sparql', side_effect=AssertionError('rete non attesa')):
            ok = client._check_wikidata_bonus(
                'Q1', self.FakeBonus('P166', 'Q7191,Q47170'), self._claims('P166', 'Q47170'))
        self.assertTrue(ok)

    def test_multi_qid_query_gerarchica_include_tutti_i_target(self):
        client = WikidataClient()
        with patch.object(WikidataClient, '_sparql', return_value={'boolean': True}) as mock_sparql:
            ok = client._check_wikidata_bonus(
                'Q1', self.FakeBonus('P166', 'Q7191,Q47170'), self._claims('P166', 'Q999'))
        self.assertTrue(ok)
        query = mock_sparql.call_args[0][0]
        self.assertIn('wd:Q7191', query)
        self.assertIn('wd:Q47170', query)

    def test_multi_qid_con_token_malformato_rifiutato(self):
        client = WikidataClient()
        claims = self._claims('P166', 'Q47170')
        with patch.object(WikidataClient, '_sparql', side_effect=AssertionError('rete non attesa')):
            self.assertFalse(client._check_wikidata_bonus(
                'Q1', self.FakeBonus('P166', 'Q7191,evil'), claims))

    def test_ask_gerarchico_cachato(self):
        """La seconda chiamata con gli stessi argomenti non tocca SPARQL."""
        client = WikidataClient()
        bonus = self.FakeBonus('P166', 'Q7191')
        claims = self._claims('P166', 'Q38104')
        with patch.object(WikidataClient, '_sparql', return_value={'boolean': True}) as mock_sparql:
            self.assertTrue(client._check_wikidata_bonus('Q937', bonus, claims))
        self.assertEqual(mock_sparql.call_count, 1)
        with patch.object(WikidataClient, '_sparql', side_effect=AssertionError('rete non attesa')):
            self.assertTrue(client._check_wikidata_bonus('Q937', bonus, claims))

    def test_ask_fallito_non_viene_cachato(self):
        """Un errore SPARQL torna False ma non avvelena la cache."""
        client = WikidataClient()
        bonus = self.FakeBonus('P166', 'Q7191')
        claims = self._claims('P166', 'Q38104')
        with patch.object(WikidataClient, '_sparql', side_effect=RuntimeError('timeout')):
            self.assertFalse(client._check_wikidata_bonus('Q937', bonus, claims))
        with patch.object(WikidataClient, '_sparql', return_value={'boolean': True}):
            self.assertTrue(client._check_wikidata_bonus('Q937', bonus, claims))

    def test_oscar_categoria_specifica_matcha_gerarchia(self):
        # NON un esempio reale verificato: una versione precedente di questo
        # test attribuiva Q41421/Q103360 a una persona/categoria Oscar reali
        # a memoria, ma erano sbagliati (Q41421 non è chi si credeva).
        # QID segnaposto: il punto del test è solo che, se il claim P166
        # punta a una categoria specifica invece che al bonus generico
        # configurato in BonusType, il match deve avvenire per via
        # gerarchica (SPARQL), non per uguaglianza diretta.
        client = WikidataClient()
        with patch.object(WikidataClient, '_sparql', return_value={'boolean': True}) as mock_sparql:
            ok = client._check_wikidata_bonus(
                'Q1', self.FakeBonus('P166', 'Q19020'), self._claims('P166', 'Q2'))
        self.assertTrue(ok)
        query = mock_sparql.call_args[0][0]
        self.assertIn('wd:Q1', query)
        self.assertIn('wdt:P166', query)
        self.assertIn('wd:Q19020', query)

    def test_senatore_a_vita_valore_corretto_matcha_esatto(self):
        """Regressione per il fix del valore Wikidata di "Senatore a vita".

        Q3373168 era il valore sbagliato per P39; il corretto è Q826589
        (migrazione 0017). Un claim P39 con il valore giusto deve matchare
        in match esatto, senza richieste di rete.
        """
        client = WikidataClient()
        with patch.object(WikidataClient, '_sparql', side_effect=AssertionError('rete non attesa')):
            ok = client._check_wikidata_bonus(
                'Q12345', self.FakeBonus('P39', 'Q826589'), self._claims('P39', 'Q826589'))
        self.assertTrue(ok)

    def test_p166_assente_non_matcha_campione_olimpico(self):
        """Motivo per cui "Campione olimpico" (P166=Q27020041) è stato
        rimosso dai bonus di sistema (migrazione 0018): un admin di lega può
        ricrearlo come bonus personalizzato con lo stesso P/Q, ma la
        detection resta inaffidabile.

        Marcell Jacobs (oro nei 100 m a Tokyo 2020, QID reale Q25366209):
        molti risultati olimpici recenti sono codificati su Wikidata con
        "participant in" (P1344) + qualificatore "ranking" (P1352), non con
        "award received" (P166) — non verificato dal vivo in questa sandbox,
        ma è il pattern noto del WikiProject Olympics. Con P166 assente dai
        claim, la detection non può rilevare il bonus: nessuna richiesta di
        rete, nessun match.
        """
        client = WikidataClient()
        claims = {'P1344': [{'mainsnak': {'snaktype': 'value', 'datavalue': {
            'type': 'wikibase-entityid', 'value': {'id': 'Q106506757'}}}}]}
        with patch.object(WikidataClient, '_sparql', side_effect=AssertionError('rete non attesa')):
            ok = client._check_wikidata_bonus(
                'Q25366209', self.FakeBonus('P166', 'Q27020041'), claims)
        self.assertFalse(ok)


class ThrottleTest(TestCase):
    """_throttle: mai prima della prima richiesta, sì tra richieste ravvicinate."""

    def setUp(self):
        client_module._reset_session_for_tests()

    def tearDown(self):
        client_module._reset_session_for_tests()

    def test_prima_richiesta_senza_attesa(self):
        with patch.object(client_module.time, 'sleep') as mock_sleep:
            client_module._throttle(0.5)
        mock_sleep.assert_not_called()

    def test_seconda_richiesta_ravvicinata_attende(self):
        client_module._throttle(0.5)
        with patch.object(client_module.time, 'sleep') as mock_sleep:
            client_module._throttle(0.5)
        mock_sleep.assert_called_once()
        self.assertGreater(mock_sleep.call_args[0][0], 0)

    def test_delay_zero_non_attende_mai(self):
        client_module._throttle(0.5)
        with patch.object(client_module.time, 'sleep') as mock_sleep:
            client_module._throttle(0)
        mock_sleep.assert_not_called()


class SharedSessionAndTimeoutTest(TestCase):
    """Session condivisa a livello di modulo e timeout sovrascrivibili."""

    def setUp(self):
        client_module._reset_session_for_tests()

    def tearDown(self):
        client_module._reset_session_for_tests()

    def test_due_client_condividono_la_session(self):
        self.assertIs(WikidataClient().session, WikidataClient().session)

    def test_timeout_override_arriva_alla_session(self):
        client = WikidataClient()
        client.delay = 0
        client.timeout = 5
        fake_resp = MagicMock()
        fake_resp.json.return_value = {}
        with patch.object(client.session, 'get', return_value=fake_resp) as mock_get:
            client._get('https://example.org/api')
        self.assertEqual(mock_get.call_args.kwargs['timeout'], 5)

    def test_sparql_timeout_override(self):
        client = WikidataClient()
        client.delay = 0
        client.sparql_timeout = 8
        fake_resp = MagicMock()
        fake_resp.json.return_value = {}
        with patch.object(client.session, 'post', return_value=fake_resp) as mock_post:
            client._sparql('ASK { }')
        self.assertEqual(mock_post.call_args.kwargs['timeout'], 8)

    def test_sparql_usa_post_con_query_nel_body(self):
        """La query viaggia nel body, non nell'URL: niente tetto di lunghezza URI."""
        client = WikidataClient()
        client.delay = 0
        fake_resp = MagicMock()
        fake_resp.json.return_value = {}
        with patch.object(client.session, 'post', return_value=fake_resp) as mock_post:
            client._sparql('ASK { wd:Q42 wdt:P570 ?d }')
        self.assertEqual(mock_post.call_args.args[0], client.SPARQL_URL)
        self.assertEqual(mock_post.call_args.kwargs['data'], {'query': 'ASK { wd:Q42 wdt:P570 ?d }'})
        self.assertNotIn('query', mock_post.call_args.kwargs.get('params', {}))

    def test_retry_include_429_e_post(self):
        """WDQS risponde 429 al throttling con Retry-After: va rispettato, non
        fatto fallire subito. Deve valere anche per POST, non solo GET."""
        adapter = client_module._shared_session().get_adapter('https://query.wikidata.org/sparql')
        self.assertIn(429, adapter.max_retries.status_forcelist)
        self.assertIn('POST', adapter.max_retries.allowed_methods)


class CheckDeathsBatchChunkingTest(TestCase):
    """check_deaths_batch spezza lotti grandi in più richieste."""

    def setUp(self):
        client_module._reset_session_for_tests()

    def tearDown(self):
        client_module._reset_session_for_tests()

    def test_lotto_piccolo_una_sola_chiamata(self):
        client = WikidataClient()
        client.delay = 0
        with patch.object(client, '_sparql', return_value={'results': {'bindings': []}}) as mock_sparql:
            client.check_deaths_batch(['Q1', 'Q2', 'Q3'])
        self.assertEqual(mock_sparql.call_count, 1)

    def test_lotto_grande_si_spezza_in_blocchi(self):
        client = WikidataClient()
        client.delay = 0
        chunk_size = client.DEATH_CHECK_CHUNK_SIZE
        ids = [f'Q{i}' for i in range(chunk_size + 1)]
        with patch.object(client, '_sparql', return_value={'results': {'bindings': []}}) as mock_sparql:
            client.check_deaths_batch(ids)
        self.assertEqual(mock_sparql.call_count, 2)
        first_query = mock_sparql.call_args_list[0].args[0]
        second_query = mock_sparql.call_args_list[1].args[0]
        self.assertEqual(first_query.count('wd:Q'), chunk_size)
        self.assertEqual(second_query.count('wd:Q'), 1)

    def test_risultati_di_piu_blocchi_si_uniscono(self):
        client = WikidataClient()
        client.delay = 0
        chunk_size = client.DEATH_CHECK_CHUNK_SIZE
        ids = [f'Q{i}' for i in range(chunk_size + 1)]
        # Un morto per blocco: le due risposte vanno unite, non solo l'ultima.
        responses = [
            {'results': {'bindings': [
                {'item': {'value': 'http://www.wikidata.org/entity/Q0'}}
            ]}},
            {'results': {'bindings': [
                {'item': {'value': f'http://www.wikidata.org/entity/{ids[-1]}'}}
            ]}},
        ]
        with patch.object(client, '_sparql', side_effect=responses) as mock_sparql:
            dead = client.check_deaths_batch(ids)
        self.assertEqual(mock_sparql.call_count, 2)
        self.assertEqual(set(dead), {'Q0', ids[-1]})


class ImageCreditsTest(TestCase):
    """get_image_credits: autore/licenza da extmetadata, titoli normalizzati."""

    def test_parsing(self):
        client = WikidataClient()
        client.delay = 0
        data = {'query': {
            'normalized': [{'from': 'File:Foo_bar.jpg', 'to': 'File:Foo bar.jpg'}],
            'pages': {
                '1': {'title': 'File:Foo bar.jpg', 'imageinfo': [{
                    'descriptionurl': 'https://commons.wikimedia.org/wiki/File:Foo_bar.jpg',
                    'extmetadata': {
                        'Artist': {'value': '<a href="//x">Mario &amp; Co</a>\n'},
                        'LicenseShortName': {'value': 'CC BY-SA 4.0'},
                        'LicenseUrl': {'value': 'https://creativecommons.org/licenses/by-sa/4.0'},
                    }}]},
                '-1': {'title': 'File:Sparito.jpg', 'missing': ''},
            }}}
        with patch.object(client, '_get', return_value=data) as mock_get:
            credits = client.get_image_credits(['Foo_bar.jpg', 'Sparito.jpg'])
        self.assertEqual(mock_get.call_args.args[1]['titles'], 'File:Foo_bar.jpg|File:Sparito.jpg')
        self.assertEqual(credits, {'Foo_bar.jpg': {
            'author': 'Mario & Co', 'license': 'CC BY-SA 4.0',
            'license_url': 'https://creativecommons.org/licenses/by-sa/4.0',
            'page_url': 'https://commons.wikimedia.org/wiki/File:Foo_bar.jpg',
        }})

    def test_blocchi_da_50(self):
        client = WikidataClient()
        client.delay = 0
        with patch.object(client, '_get', return_value={'query': {}}) as mock_get:
            client.get_image_credits([f'F{i}.jpg' for i in range(51)])
        self.assertEqual(mock_get.call_count, 2)


class SearchFotoENascitaTest(TestCase):
    """La ricerca porta foto (P18) e anno di nascita per distinguere gli omonimi."""

    def setUp(self):
        client_module._reset_session_for_tests()

    def tearDown(self):
        client_module._reset_session_for_tests()

    def test_risultati_con_thumbnail_e_anno(self):
        client = WikidataClient()
        client.delay = 0
        search = {'search': [
            {'id': 'Q1', 'label': 'Mario Rossi', 'description': 'calciatore'},
            {'id': 'Q2', 'label': 'Mario Rossi', 'description': 'attore'},
        ]}
        sparql = {'results': {'bindings': [
            {'item': {'value': 'http://www.wikidata.org/entity/Q1'},
             'image': {'value': 'http://commons.wikimedia.org/wiki/Special:FilePath/Mario%20Rossi.jpg'},
             'birthDate': {'value': '1950-03-01T00:00:00Z'}},
            {'item': {'value': 'http://www.wikidata.org/entity/Q2'}},
        ]}}
        with patch.object(client, '_get', return_value=search), \
                patch.object(client, '_sparql', return_value=sparql) as mock_sparql:
            results, failed = client.search_by_italian_name('Mario Rossi')
        self.assertFalse(failed)
        self.assertIn('GROUP BY ?item', mock_sparql.call_args.args[0])
        first, second = results
        self.assertEqual(
            first['image_url'],
            'https://commons.wikimedia.org/wiki/Special:FilePath/Mario%20Rossi.jpg?width=120')
        self.assertEqual(first['birth_year'], 1950)
        self.assertEqual((second['image_url'], second['birth_year']), ('', None))

    def test_anno_avanti_cristo_ignorato(self):
        self.assertIsNone(client_module._year_of('-0063-09-23T00:00:00Z'))
        self.assertIsNone(client_module._year_of('t123'))


class QidsWithSitelinksTest(TestCase):
    """qids_with_sitelinks: filtro per wiki usato dall'import squadra."""

    def setUp(self):
        client_module._reset_session_for_tests()

    def tearDown(self):
        client_module._reset_session_for_tests()

    def test_query_con_siti_e_risultato(self):
        client = WikidataClient()
        client.delay = 0
        resp = {'results': {'bindings': [
            {'item': {'value': 'http://www.wikidata.org/entity/Q2'}},
        ]}}
        with patch.object(client, '_sparql', return_value=resp) as mock_sparql:
            found = client.qids_with_sitelinks(['Q1', 'Q2'], ['itwiki', 'enwiki'])
        self.assertEqual(found, {'Q2'})
        query = mock_sparql.call_args.args[0]
        self.assertIn('<https://it.wikipedia.org/>', query)
        self.assertIn('<https://en.wikipedia.org/>', query)
        self.assertIn('wd:Q1 wd:Q2', query)

    def test_input_non_valido_scartato_senza_rete(self):
        client = WikidataClient()
        with patch.object(client, '_sparql') as mock_sparql:
            self.assertEqual(client.qids_with_sitelinks(['Q1 }'], ['itwiki']), set())
            self.assertEqual(client.qids_with_sitelinks(['Q1'], ['it> }']), set())
        mock_sparql.assert_not_called()


class MulLabelFallbackTest(TestCase):
    """Fallback label it → mul → en → QID.

    La lingua speciale `mul` è la label "di default per tutte le lingue" di
    Wikidata: alcune entità (es. Q22686) hanno SOLO quella, e senza fallback
    l'app mostrerebbe il QID nudo.
    """

    def _payload(self, labels, descriptions=None):
        return {'entities': {'Q22686': {
            'labels': labels,
            'descriptions': descriptions or {},
            'claims': {},
            'sitelinks': {},
        }}}

    def _entity(self, labels, descriptions=None):
        client = WikidataClient()
        with patch.object(client, '_get', return_value=self._payload(labels, descriptions)):
            return client.get_entity('Q22686')

    def test_label_mul_usata_se_manca_it(self):
        entity = self._entity({'mul': {'value': 'Donald Trump'}})
        self.assertEqual(entity['name_it'], 'Donald Trump')

    def test_it_ha_precedenza_su_mul(self):
        entity = self._entity({
            'it': {'value': 'Nome Italiano'},
            'mul': {'value': 'Default Name'},
        })
        self.assertEqual(entity['name_it'], 'Nome Italiano')

    def test_mul_ha_precedenza_su_en(self):
        entity = self._entity({
            'mul': {'value': 'Default Name'},
            'en': {'value': 'English Name'},
        })
        self.assertEqual(entity['name_it'], 'Default Name')

    def test_qid_solo_come_ultima_spiaggia(self):
        entity = self._entity({})
        self.assertEqual(entity['name_it'], 'Q22686')

    def test_descrizione_con_fallback_mul(self):
        entity = self._entity(
            {'mul': {'value': 'Donald Trump'}},
            descriptions={'mul': {'value': 'presidente USA'}},
        )
        self.assertEqual(entity['description_it'], 'presidente USA')

    def test_fetch_labels_fallback_mul(self):
        client = WikidataClient()
        payload = {'entities': {
            'Q1': {'labels': {'mul': {'value': 'Solo Mul'}}},
            'Q2': {'labels': {'it': {'value': 'Anche It'}, 'mul': {'value': 'ignorata'}}},
        }}
        with patch.object(client, '_get', return_value=payload) as mock_get:
            labels = client._fetch_labels(['Q1', 'Q2'])
        self.assertEqual(labels, {'Q1': 'Solo Mul', 'Q2': 'Anche It'})
        # `mul` va anche richiesta esplicitamente a wbgetentities.
        self.assertIn('mul', mock_get.call_args[0][1]['languages'].split('|'))


class CombinedLabelsFetchTest(TestCase):
    """get_entity risolve occupazione e cittadinanza con UNA sola wbgetentities."""

    def _entity_payload(self):
        def entity_claim(prop_qid):
            return [{'mainsnak': {'snaktype': 'value', 'datavalue': {
                'type': 'wikibase-entityid', 'value': {'id': prop_qid}}}}]
        return {'entities': {'Q937': {
            'labels': {'it': {'value': 'Albert Einstein'}},
            'descriptions': {},
            'claims': {'P106': entity_claim('Q169470'), 'P27': entity_claim('Q39')},
            'sitelinks': {},
        }}}

    def _labels_payload(self):
        return {'entities': {
            'Q169470': {'labels': {'it': {'value': 'fisico'}}},
            'Q39': {'labels': {'it': {'value': 'Svizzera'}}},
        }}

    def test_una_sola_chiamata_labels(self):
        client = WikidataClient()
        responses = [self._entity_payload(), self._labels_payload()]
        with patch.object(client, '_get', side_effect=responses) as mock_get:
            entity = client.get_entity('Q937')
        # 1 chiamata EntityData + 1 sola wbgetentities per P106+P27 insieme.
        self.assertEqual(mock_get.call_count, 2)
        ids = mock_get.call_args_list[1][0][1]['ids']
        self.assertEqual(set(ids.split('|')), {'Q169470', 'Q39'})
        self.assertEqual(entity['occupation'], 'fisico')
        self.assertEqual(entity['nationality'], 'Svizzera')

    def test_errore_labels_azzera_entrambi(self):
        client = WikidataClient()
        responses = [self._entity_payload(), RuntimeError('timeout')]
        with patch.object(client, '_get', side_effect=responses):
            entity = client.get_entity('Q937')
        self.assertIsNone(entity['occupation'])
        self.assertIsNone(entity['nationality'])


class ParseWikidataTimeConservativeTest(TestCase):
    """Parsing conservativo delle date Wikidata per precisione giorno/mese/anno."""

    def test_day_month_year_and_subday_precision(self):
        self.assertEqual(
            client_module.parse_wikidata_time_conservative('+2026-09-20T00:00:00Z', 11),
            (date(2026, 9, 20), 11),
        )
        # Precision > 11 (hour/minute/second) normalizes to day precision (11)
        self.assertEqual(
            client_module.parse_wikidata_time_conservative('+2026-09-20T14:30:00Z', 14),
            (date(2026, 9, 20), 11),
        )
        # Month precision always clamps day to 1 even if nominal day is non-zero
        self.assertEqual(
            client_module.parse_wikidata_time_conservative('+2026-10-00T00:00:00Z', 10),
            (date(2026, 10, 1), 10),
        )
        self.assertEqual(
            client_module.parse_wikidata_time_conservative('+2026-10-15T00:00:00Z', 10),
            (date(2026, 10, 1), 10),
        )
        # Year precision always clamps month & day to Jan 1 even if nominal month/day are non-zero
        self.assertEqual(
            client_module.parse_wikidata_time_conservative('+2027-00-00T00:00:00Z', 9),
            (date(2027, 1, 1), 9),
        )
        self.assertEqual(
            client_module.parse_wikidata_time_conservative('+2027-08-22T00:00:00Z', 9),
            (date(2027, 1, 1), 9),
        )

    def test_invalid_or_low_precision_rejected(self):
        for bad_time, bad_prec in [
            ('+2020-00-00T00:00:00Z', 8),    # decade
            ('+2000-00-00T00:00:00Z', 7),    # century
            ('+2026-09-20T00:00:00Z', 0),
            ('+2026-09-20T00:00:00Z', True), # bool must not pass int check
            ('-0044-03-15T00:00:00Z', 11),   # BCE
            ('+0000-01-01T00:00:00Z', 11),   # year 0
            ('+2026-02-30T00:00:00Z', 11),   # invalid calendar day
            ('+2026-00-15T00:00:00Z', 11),   # zero month for day precision
            ('+2026-00-00T00:00:00Z', 10),   # zero month for month precision
            ('', 11),
            ('not-a-date', 11),
        ]:
            self.assertIsNone(
                client_module.parse_wikidata_time_conservative(bad_time, bad_prec),
                f'Expected None for ({bad_time!r}, {bad_prec!r})',
            )


class ExtractAliveEvidenceClaimsTest(TestCase):
    """Estrazione prove di vita da claim Wikidata (P1317/P570), rank, conflitti e incertezza."""

    TODAY = date(2026, 12, 30)

    def _time_claim(
        self, time_str, precision, *, rank='normal', claim_id='Q1$c1',
        qualifiers=None, before=0,
    ):
        claim = {
            'id': claim_id,
            'rank': rank,
            'mainsnak': {
                'snaktype': 'value',
                'datavalue': {
                    'type': 'time',
                    'value': {'time': time_str, 'precision': precision, 'before': before},
                },
            },
        }
        if qualifiers is not None:
            claim['qualifiers'] = qualifiers
        return claim

    def _qualifier(self, prop, qid='Q5727902'):
        return {
            prop: [{
                'snaktype': 'value',
                'property': prop,
                'datavalue': {'type': 'wikibase-entityid', 'value': {'id': qid}},
            }],
        }

    def test_missing_p570_and_p1317_returns_none(self):
        self.assertIsNone(
            client_module.extract_alive_evidence_from_claims({}, wikidata_id='Q42', today=self.TODAY),
        )

    def test_deprecated_claim_is_ignored_and_preferred_wins_over_normal(self):
        claims = {
            'P1317': [
                self._time_claim('+2028-01-01T00:00:00Z', 11, rank='deprecated', claim_id='Q42$dep'),
                self._time_claim('+2025-05-01T00:00:00Z', 11, rank='normal', claim_id='Q42$norm'),
                self._time_claim('+2026-08-14T00:00:00Z', 11, rank='preferred', claim_id='Q42$pref'),
            ],
        }
        ev = client_module.extract_alive_evidence_from_claims(
            claims, wikidata_id='Q42', today=self.TODAY,
        )
        self.assertEqual(ev, {
            'date': date(2026, 8, 14),
            'precision': 11,
            'source': client_module.ALIVE_SOURCE_WIKIDATA_P1317,
            'source_id': 'Q42$pref',
        })

    def test_multiple_normal_p1317_claims_picks_strongest(self):
        claims = {
            'P1317': [
                self._time_claim('+2020-00-00T00:00:00Z', 9, claim_id='Q42$y2020'),
                self._time_claim('+2026-10-00T00:00:00Z', 10, claim_id='Q42$m202610'),
                {'mainsnak': {'snaktype': 'novalue'}},
            ],
        }
        ev = client_module.extract_alive_evidence_from_claims(
            claims, wikidata_id='Q42', today=self.TODAY,
        )
        self.assertEqual(ev['date'], date(2026, 10, 1))
        self.assertEqual(ev['precision'], 10)
        self.assertEqual(ev['source_id'], 'Q42$m202610')

    def test_future_p1317_claim_is_rejected_and_does_not_shadow_valid_past_claim(self):
        claims = {
            'P1317': [
                self._time_claim('+2026-09-20T00:00:00Z', 11, claim_id='Q42$valid'),
                self._time_claim('+2027-00-00T00:00:00Z', 9, claim_id='Q42$future'),
            ],
        }
        ev = client_module.extract_alive_evidence_from_claims(
            claims, wikidata_id='Q42', today=date(2026, 10, 1),
        )
        self.assertEqual(ev['date'], date(2026, 9, 20))
        self.assertEqual(ev['source_id'], 'Q42$valid')

        only_future = {'P1317': [self._time_claim('+2027-00-00T00:00:00Z', 9, claim_id='Q42$future')]}
        self.assertIsNone(
            client_module.extract_alive_evidence_from_claims(
                only_future, wikidata_id='Q42', today=date(2026, 10, 1),
            ),
        )

    def test_uncertain_qualifiers_and_before_tolerance_are_rejected(self):
        for prop in ('P1480', 'P5102', 'P1319', 'P1326'):
            claim = self._time_claim(
                '+2026-10-01T00:00:00Z', 11, qualifiers=self._qualifier(prop),
            )
            self.assertIsNone(
                client_module.extract_alive_evidence_from_claims({'P1317': [claim]}, today=self.TODAY),
                f'Expected P1317 with {prop} qualifier to be rejected',
            )
            self.assertIsNone(
                client_module.extract_alive_evidence_from_claims({'P570': [claim]}, today=self.TODAY),
                f'Expected P570 with {prop} qualifier to be rejected',
            )

        for bad_before in (1, -1, True, '1'):
            with_before = self._time_claim('+2026-10-01T00:00:00Z', 11, before=bad_before)
            self.assertIsNone(
                client_module.extract_alive_evidence_from_claims({'P1317': [with_before]}, today=self.TODAY),
            )
            self.assertIsNone(
                client_module.extract_alive_evidence_from_claims({'P570': [with_before]}, today=self.TODAY),
            )

        # An uncertain P1317 must not shadow another certain P1317
        mixed_p1317 = {
            'P1317': [
                self._time_claim('+2025-05-01T00:00:00Z', 11, claim_id='Q42$certain'),
                self._time_claim(
                    '+2026-10-01T00:00:00Z', 11, claim_id='Q42$circa',
                    qualifiers=self._qualifier('P1480', 'Q5727902'),
                ),
            ],
        }
        ev = client_module.extract_alive_evidence_from_claims(mixed_p1317, today=self.TODAY)
        self.assertEqual(ev['date'], date(2025, 5, 1))
        self.assertEqual(ev['source_id'], 'Q42$certain')

    def test_conflicting_p570_claims_use_earliest_conservative_bound(self):
        claims = {
            'P570': [
                self._time_claim('+2025-06-15T00:00:00Z', 11, claim_id='Q42$late'),
                self._time_claim('+2024-03-10T00:00:00Z', 11, claim_id='Q42$early'),
            ],
        }
        ev = client_module.extract_alive_evidence_from_claims(
            claims, wikidata_id='Q42', today=self.TODAY,
        )
        self.assertEqual(ev, {
            'date': date(2024, 3, 10),
            'precision': 11,
            'source': client_module.ALIVE_SOURCE_WIKIDATA_P570,
            'source_id': 'Q42$early',
        })

        # Same lower bound: lower (more conservative) precision wins for conflicting P570
        tie_claims = {
            'P570': [
                self._time_claim('+2025-01-01T00:00:00Z', 11, claim_id='Q42$day'),
                self._time_claim('+2025-00-00T00:00:00Z', 9, claim_id='Q42$year'),
            ],
        }
        ev_tie = client_module.extract_alive_evidence_from_claims(tie_claims, today=self.TODAY)
        self.assertEqual(ev_tie['date'], date(2025, 1, 1))
        self.assertEqual(ev_tie['precision'], 9)

        # Preferred P570 still wins over normal
        pref_claims = {
            'P570': [
                self._time_claim('+2024-03-10T00:00:00Z', 11, rank='normal', claim_id='Q42$norm'),
                self._time_claim('+2025-06-15T00:00:00Z', 11, rank='preferred', claim_id='Q42$pref'),
            ],
        }
        ev_pref = client_module.extract_alive_evidence_from_claims(pref_claims, today=self.TODAY)
        self.assertEqual(ev_pref['date'], date(2025, 6, 15))
        self.assertEqual(ev_pref['source_id'], 'Q42$pref')

        # Conflicting P1317 later than earliest possible P570 must NOT override P570
        combined = {
            'P570': claims['P570'],
            'P1317': [self._time_claim('+2024-08-01T00:00:00Z', 11, claim_id='Q42$fl')],
        }
        ev_comb = client_module.extract_alive_evidence_from_claims(combined, today=self.TODAY)
        self.assertEqual(ev_comb['date'], date(2024, 3, 10))
        self.assertEqual(ev_comb['source'], client_module.ALIVE_SOURCE_WIKIDATA_P570)

    def test_p1317_does_not_override_uncertain_or_earlier_truthy_p570_but_works_with_deprecated_or_novalue_p570(self):
        p1317 = [self._time_claim('+2026-10-01T00:00:00Z', 11, claim_id='Q42$fl')]

        # Uncertain, sub-year, or somevalue truthy P570 -> P1317 must NOT be accepted
        for bad_p570 in (
            self._time_claim(
                '+2026-08-01T00:00:00Z', 11, qualifiers=self._qualifier('P1480', 'Q5727902'),
            ),
            self._time_claim('+2020-00-00T00:00:00Z', 8),
            {'id': 'Q42$unk', 'rank': 'normal', 'mainsnak': {'snaktype': 'somevalue'}},
        ):
            self.assertIsNone(
                client_module.extract_alive_evidence_from_claims(
                    {'P570': [bad_p570], 'P1317': p1317}, today=self.TODAY,
                ),
            )

        # Single certain P570 earlier than conflicting P1317 -> uses P570, not P1317
        ev_conflict = client_module.extract_alive_evidence_from_claims(
            {
                'P570': [self._time_claim('+2026-08-01T00:00:00Z', 11, claim_id='Q42$d')],
                'P1317': p1317,
            },
            today=self.TODAY,
        )
        self.assertEqual(ev_conflict['date'], date(2026, 8, 1))
        self.assertEqual(ev_conflict['source'], client_module.ALIVE_SOURCE_WIKIDATA_P570)

        # Deprecated or novalue P570 does not block valid P1317
        for benign_p570 in (
            self._time_claim('+2026-08-01T00:00:00Z', 11, rank='deprecated'),
            {'id': 'Q42$none', 'rank': 'normal', 'mainsnak': {'snaktype': 'novalue'}},
        ):
            ev_ok = client_module.extract_alive_evidence_from_claims(
                {'P570': [benign_p570], 'P1317': p1317}, today=self.TODAY,
            )
            self.assertEqual(ev_ok['date'], date(2026, 10, 1))
            self.assertEqual(ev_ok['source'], client_module.ALIVE_SOURCE_WIKIDATA_P1317)

    def test_p570_rejected_if_any_truthy_claim_is_uncertain_low_precision_somevalue_or_future(self):
        valid = self._time_claim('+2025-06-15T00:00:00Z', 11, claim_id='Q42$valid')
        for bad_claim in (
            self._time_claim(
                '+2024-03-10T00:00:00Z', 11, claim_id='Q42$circa',
                qualifiers=self._qualifier('P1480', 'Q5727902'),
            ),
            self._time_claim('+2020-00-00T00:00:00Z', 8, claim_id='Q42$decade'),
            {'id': 'Q42$unknown', 'rank': 'normal', 'mainsnak': {'snaktype': 'somevalue'}},
            self._time_claim('+2027-06-01T00:00:00Z', 11, claim_id='Q42$future'),
        ):
            self.assertIsNone(
                client_module.extract_conservative_death_evidence(
                    [valid, bad_claim], today=self.TODAY,
                ),
            )

    def test_property_conflicting_p570_bound_never_exceeds_any_truthy_claim_interval(self):
        rng = random.Random(5702026)
        today = date(2026, 12, 30)
        for _ in range(200):
            count = rng.randint(1, 4)
            claims = []
            for idx in range(count):
                year = rng.randint(2015, 2028)
                month = rng.randint(1, 12)
                day = rng.randint(1, calendar.monthrange(year, month)[1])
                prec = rng.choice([8, 9, 10, 11])
                qual = self._qualifier('P1480') if rng.random() < 0.15 else None
                rank = rng.choice(['normal', 'normal', 'normal', 'preferred', 'deprecated'])
                claims.append(
                    self._time_claim(
                        f'+{year:04d}-{month:02d}-{day:02d}T00:00:00Z',
                        prec,
                        rank=rank,
                        claim_id=f'Q1$c{idx}',
                        qualifiers=qual,
                    )
                )
            ev = client_module.extract_conservative_death_evidence(claims, today=today)
            truthy = client_module.select_truthy_claims(claims)
            if ev is not None:
                self.assertLessEqual(ev['date'], today)
                for c in truthy:
                    self.assertFalse(client_module._has_uncertain_time_qualifiers(c))
                    parsed = client_module._parse_time_claim_conservative(c)
                    self.assertIsNotNone(parsed)
                    earliest, norm_prec = parsed
                    self.assertLessEqual(earliest, today)
                    self.assertLessEqual((ev['date'], ev['precision']), (earliest, norm_prec))

    def test_get_entity_includes_alive_evidence_from_p1317(self):
        client = WikidataClient()
        payload = {'entities': {'Q42': {
            'labels': {'it': {'value': 'Persona P1317'}},
            'descriptions': {},
            'claims': {
                'P1317': [self._time_claim('+2026-10-00T00:00:00Z', 10, claim_id='Q42$fl')],
            },
            'sitelinks': {},
        }}}
        with patch.object(client, '_get', return_value=payload):
            entity = client.get_entity('Q42')
        self.assertEqual(entity['alive_evidence'], {
            'date': date(2026, 10, 1),
            'precision': 10,
            'source': client_module.ALIVE_SOURCE_WIKIDATA_P1317,
            'source_id': 'Q42$fl',
        })


class CheckAliveEvidenceBatchTest(TestCase):
    """Batch SPARQL `check_alive_evidence_batch` per P1317 con verifica JSON via wbgetentities."""

    def _p1317_claim(self, time_str, precision, *, claim_id='Q1$c1', before=0, rank='normal', qualifiers=None):
        claim = {
            'id': claim_id,
            'rank': rank,
            'mainsnak': {
                'snaktype': 'value',
                'datavalue': {
                    'type': 'time',
                    'value': {'time': time_str, 'precision': precision, 'before': before},
                },
            },
        }
        if qualifiers is not None:
            claim['qualifiers'] = qualifiers
        return claim

    def test_sparql_query_excludes_uncertain_qualifiers_and_formats_cleanly(self):
        rendered = sparql_templates.ALIVE_EVIDENCE_CHECK_QUERY.format(values='wd:Q1 wd:Q2')
        for prop in ('P1480', 'P5102', 'P1319', 'P1326'):
            self.assertIn(f'FILTER NOT EXISTS {{ ?stmt pq:{prop} ', rendered)

    def test_parses_precision_keeps_strongest_and_chunks(self):
        client = WikidataClient()
        chunk_size = client.DEATH_CHECK_CHUNK_SIZE
        qids = [f'Q{i}' for i in range(1, chunk_size + 5)]
        second_qid = f'Q{chunk_size + 1}'
        resp1 = {'results': {'bindings': [
            {
                'item': {'value': 'http://www.wikidata.org/entity/Q1'},
                'stmt': {'value': 'http://www.wikidata.org/entity/statement/Q1-old'},
                'time': {'value': '2026-09-15T00:00:00Z'},
                'precision': {'value': '10'},
            },
            {
                'item': {'value': 'http://www.wikidata.org/entity/Q1'},
                'stmt': {'value': 'http://www.wikidata.org/entity/statement/Q1-new'},
                'time': {'value': '2026-10-05T00:00:00Z'},
                'precision': {'value': '10'},
            },
        ]}}
        resp2 = {'results': {'bindings': [
            {
                'item': {'value': f'http://www.wikidata.org/entity/{second_qid}'},
                'stmt': {'value': f'http://www.wikidata.org/entity/statement/{second_qid}-y'},
                'time': {'value': '2026-06-01T00:00:00Z'},
                'precision': {'value': '9'},
            },
        ]}}
        wb_payload = {'entities': {
            'Q1': {'claims': {'P1317': [
                self._p1317_claim('+2026-09-15T00:00:00Z', 10, claim_id='Q1-old'),
                self._p1317_claim('+2026-10-05T00:00:00Z', 10, claim_id='Q1-new'),
            ]}},
            second_qid: {'claims': {'P1317': [
                self._p1317_claim('+2026-06-01T00:00:00Z', 9, claim_id=f'{second_qid}-y'),
            ]}},
        }}
        with patch.object(client, '_sparql', side_effect=[resp1, resp2]) as mock_sparql, \
                patch.object(client, '_get', return_value=wb_payload) as mock_get:
            result = client.check_alive_evidence_batch(qids, today=date(2026, 12, 30))
        self.assertEqual(mock_sparql.call_count, 2)
        mock_get.assert_called_once()
        # Only the 2 SPARQL candidates are verified via wbgetentities, not all 204 QIDs
        self.assertEqual(mock_get.call_args.args[1]['ids'], f'Q1|{second_qid}')
        self.assertEqual(result['Q1'], {
            'date': date(2026, 10, 1),
            'precision': 10,
            'source': client_module.ALIVE_SOURCE_WIKIDATA_P1317,
            'source_id': 'Q1-new',
        })
        self.assertEqual(result[second_qid], {
            'date': date(2026, 1, 1),
            'precision': 9,
            'source': client_module.ALIVE_SOURCE_WIKIDATA_P1317,
            'source_id': f'{second_qid}-y',
        })

    def test_batch_rejects_p1317_with_before_tolerance_via_json_verification(self):
        client = WikidataClient()
        sparql_resp = {'results': {'bindings': [
            {
                'item': {'value': 'http://www.wikidata.org/entity/Q1'},
                'stmt': {'value': 'http://www.wikidata.org/entity/statement/Q1-tol'},
                'time': {'value': '2026-09-14T00:00:00Z'},
                'precision': {'value': '11'},
            },
            {
                'item': {'value': 'http://www.wikidata.org/entity/Q2'},
                'stmt': {'value': 'http://www.wikidata.org/entity/statement/Q2-tol'},
                'time': {'value': '2026-09-14T00:00:00Z'},
                'precision': {'value': '11'},
            },
        ]}}
        wb_payload = {'entities': {
            'Q1': {'claims': {'P1317': [
                self._p1317_claim('+2026-09-14T00:00:00Z', 11, claim_id='Q1-tol', before=1),
            ]}},
            'Q2': {'claims': {'P1317': [
                self._p1317_claim('+2026-09-14T00:00:00Z', 11, claim_id='Q2-tol', before=1),
                self._p1317_claim('+2026-09-10T00:00:00Z', 11, claim_id='Q2-clean', before=0),
            ]}},
        }}
        with patch.object(client, '_sparql', return_value=sparql_resp), \
                patch.object(client, '_get', return_value=wb_payload):
            result = client.check_alive_evidence_batch(['Q1', 'Q2'], today=date(2026, 10, 1))
        self.assertNotIn('Q1', result)
        self.assertEqual(result['Q2'], {
            'date': date(2026, 9, 10),
            'precision': 11,
            'source': client_module.ALIVE_SOURCE_WIKIDATA_P1317,
            'source_id': 'Q2-clean',
        })

    def test_batch_skips_wbgetentities_when_sparql_finds_no_valid_candidates(self):
        client = WikidataClient()
        only_future = {'results': {'bindings': [
            {
                'item': {'value': 'http://www.wikidata.org/entity/Q1'},
                'stmt': {'value': 'http://www.wikidata.org/entity/statement/Q1-f'},
                'time': {'value': '2027-01-01T00:00:00Z'},
                'precision': {'value': '9'},
            },
        ]}}
        with patch.object(client, '_sparql', return_value=only_future), \
                patch.object(client, '_get', side_effect=AssertionError('wbgetentities must not be called')):
            self.assertEqual(
                client.check_alive_evidence_batch(['Q1'], today=date(2026, 10, 1)),
                {},
            )

    def test_batch_chunks_wbgetentities_requests_at_50(self):
        client = WikidataClient()
        qids = [f'Q{i}' for i in range(1, 56)]
        sparql_resp = {'results': {'bindings': [
            {
                'item': {'value': f'http://www.wikidata.org/entity/{qid}'},
                'stmt': {'value': f'http://www.wikidata.org/entity/statement/{qid}-s'},
                'time': {'value': '2026-09-20T00:00:00Z'},
                'precision': {'value': '11'},
            }
            for qid in qids
        ]}}

        def fake_get(url, params=None, timeout=None):
            batch_ids = params['ids'].split('|')
            return {'entities': {
                qid: {'claims': {'P1317': [
                    self._p1317_claim('+2026-09-20T00:00:00Z', 11, claim_id=f'{qid}-s'),
                ]}}
                for qid in batch_ids
            }}

        with patch.object(client, '_sparql', return_value=sparql_resp), \
                patch.object(client, '_get', side_effect=fake_get) as mock_get:
            result = client.check_alive_evidence_batch(qids, today=date(2026, 10, 1))
        self.assertEqual(mock_get.call_count, 2)
        self.assertEqual(len(mock_get.call_args_list[0].args[1]['ids'].split('|')), 50)
        self.assertEqual(len(mock_get.call_args_list[1].args[1]['ids'].split('|')), 5)
        self.assertEqual(len(result), 55)

    def test_future_bindings_are_ignored_without_shadowing_valid_bindings(self):
        client = WikidataClient()
        resp = {'results': {'bindings': [
            {
                'item': {'value': 'http://www.wikidata.org/entity/Q1'},
                'stmt': {'value': 'http://www.wikidata.org/entity/statement/Q1-past'},
                'time': {'value': '2026-09-20T00:00:00Z'},
                'precision': {'value': '11'},
            },
            {
                'item': {'value': 'http://www.wikidata.org/entity/Q1'},
                'stmt': {'value': 'http://www.wikidata.org/entity/statement/Q1-future'},
                'time': {'value': '2027-01-01T00:00:00Z'},
                'precision': {'value': '9'},
            },
            {
                'item': {'value': 'http://www.wikidata.org/entity/Q2'},
                'stmt': {'value': 'http://www.wikidata.org/entity/statement/Q2-future'},
                'time': {'value': '2027-05-01T00:00:00Z'},
                'precision': {'value': '11'},
            },
        ]}}
        wb_payload = {'entities': {
            'Q1': {'claims': {'P1317': [
                self._p1317_claim('+2026-09-20T00:00:00Z', 11, claim_id='Q1-past'),
                self._p1317_claim('+2027-01-01T00:00:00Z', 9, claim_id='Q1-future'),
            ]}},
        }}
        with patch.object(client, '_sparql', return_value=resp), \
                patch.object(client, '_get', return_value=wb_payload) as mock_get:
            result = client.check_alive_evidence_batch(['Q1', 'Q2'], today=date(2026, 10, 1))
        mock_get.assert_called_once()
        self.assertEqual(mock_get.call_args.args[1]['ids'], 'Q1')
        self.assertEqual(list(result.keys()), ['Q1'])
        self.assertEqual(result['Q1']['date'], date(2026, 9, 20))
        self.assertEqual(result['Q1']['source_id'], 'Q1-past')

    def test_batch_withholds_proof_of_life_when_fresh_json_has_truthy_p570(self):
        client = WikidataClient()
        sparql_resp = {'results': {'bindings': [
            {
                'item': {'value': f'http://www.wikidata.org/entity/{qid}'},
                'stmt': {'value': f'http://www.wikidata.org/entity/statement/{qid}-fl'},
                'time': {'value': '2026-10-01T00:00:00Z'},
                'precision': {'value': '11'},
            }
            for qid in ('Q1', 'Q2', 'Q3', 'Q4')
        ]}}
        p1317 = [self._p1317_claim('+2026-10-01T00:00:00Z', 11, claim_id='fl')]
        wb_payload = {'entities': {
            # Q1: fresh in-season P570 alongside post-season P1317 -> must withhold
            'Q1': {'claims': {
                'P1317': p1317,
                'P570': [self._p1317_claim('+2026-08-01T00:00:00Z', 11, claim_id='Q1-d')],
            }},
            # Q2: fresh somevalue P570 -> must withhold
            'Q2': {'claims': {
                'P1317': p1317,
                'P570': [{'id': 'Q2-d', 'rank': 'normal', 'mainsnak': {'snaktype': 'somevalue'}}],
            }},
            # Q3: only deprecated P570 -> P1317 allowed
            'Q3': {'claims': {
                'P1317': [self._p1317_claim('+2026-10-01T00:00:00Z', 11, claim_id='Q3-fl')],
                'P570': [self._p1317_claim('+2026-08-01T00:00:00Z', 11, rank='deprecated', claim_id='Q3-d')],
            }},
            # Q4: only novalue P570 -> P1317 allowed
            'Q4': {'claims': {
                'P1317': [self._p1317_claim('+2026-10-01T00:00:00Z', 11, claim_id='Q4-fl')],
                'P570': [{'id': 'Q4-d', 'rank': 'normal', 'mainsnak': {'snaktype': 'novalue'}}],
            }},
        }}
        with patch.object(client, '_sparql', return_value=sparql_resp), \
                patch.object(client, '_get', return_value=wb_payload):
            result = client.check_alive_evidence_batch(['Q1', 'Q2', 'Q3', 'Q4'], today=date(2026, 12, 30))
        self.assertEqual(set(result.keys()), {'Q3', 'Q4'})
        self.assertEqual(result['Q3']['date'], date(2026, 10, 1))
        self.assertEqual(result['Q4']['date'], date(2026, 10, 1))

    def test_empty_or_invalid_qids_make_no_network_call(self):
        client = WikidataClient()
        with patch.object(client, '_sparql', side_effect=AssertionError('should not call')), \
                patch.object(client, '_get', side_effect=AssertionError('should not call')):
            self.assertEqual(client.check_alive_evidence_batch([]), {})
            self.assertEqual(client.check_alive_evidence_batch(['invalid', '../Q1']), {})
