"""Unit tests for indieauth.py."""
from unittest.mock import patch
from urllib.parse import parse_qs, parse_qsl, urlparse

from flask import Flask
from google.api_core.exceptions import InvalidArgument
from requests_oauth2client import PkceUtils
from webutil import util
from webutil.testutil import requests_response
from webutil.util import json_dumps, json_loads

from ..indieauth import (
  Callback,
  IndieAuth,
  INDIELOGIN_CLIENT_ID,
  INDIELOGIN_ISSUER,
  INDIELOGIN_TOKEN_URL,
  INDIELOGIN_URL,
  Start,
)
from ..models import PkceCode
from ..views import LOGINS_SESSION_KEY, MAX_STATES, STATES_SESSION_KEY
from . import testutil

AUTH_ENDPOINT_ONLY = """
<html><head><link rel="authorization_endpoint" href="http://auth/"></head></html>
"""
AUTH_AND_TOKEN_ENDPOINTS = """
<html><head>
<link rel="authorization_endpoint" href="http://auth/">
<link rel="token_endpoint" href="http://token/">
</head></html>
"""

app = Flask(__name__)
app.secret_key = 'sooper seekret'
app.add_url_rule('/start',view_func=Start.as_view('start', '/callback'),
                 methods=['POST'])
app.add_url_rule('/callback', view_func=Callback.as_view('callback', '/done'))


class IndieAuthTest(testutil.TestCase):

  def setUp(self):
    super().setUp()
    self.client = app.test_client()
    self.post_headers = {
      'Accept': 'application/json',
      'User-Agent': util.user_agent,
    }

  def assert_post(self, mock_post, url, data):
    mock_post.assert_called_once_with(url, data=data, headers=self.post_headers,
                                      stream=True, timeout=util.HTTP_TIMEOUT)

  def callback(self, status=302, iss=INDIELOGIN_ISSUER, **stored):
    stored = {
      'auth_endpoint': INDIELOGIN_URL,
      'token_endpoint': INDIELOGIN_TOKEN_URL,
      **stored,
    }
    PkceCode(id='my_state', verifier='my_verifier', challenge='my_challenge',
             me='http://snarfed.org', state='towkin', **stored).put()
    with self.client.session_transaction() as session:
      session[STATES_SESSION_KEY] = ['my_state']

    resp = self.client.get('/callback', query_string={
      'code': 'my_code',
      'state': 'my_state',
      'iss': iss,
    })
    self.assertEqual(status, resp.status_code, resp.get_data(as_text=True))
    return resp

  def check_start(self, expected_endpoint, expected_token_endpoint):
    resp = self.client.post('/start', data={
      'me': 'http://snarfed.org',
      'state': 'foo',
    })
    self.assertEqual(302, resp.status_code)

    url, query = resp.headers['Location'].split('?')
    self.assertEqual(expected_endpoint, url)

    params = dict(parse_qsl(query))
    stored = PkceCode.get_by_id(params['state'])
    self.assertEqual({
      'me': 'http://snarfed.org',
      'client_id': INDIELOGIN_CLIENT_ID,
      'redirect_uri': 'http://localhost/callback',
      'code_challenge': stored.challenge,
      'code_challenge_method': 'S256',
      'response_type': 'code',
      'scope': 'profile',
      'state': stored.key.id(),
    }, params)
    self.assertEqual(expected_token_endpoint, stored.token_endpoint)
    self.assertEqual(PkceUtils.derive_challenge(stored.verifier), stored.challenge)

  @patch.object(util.session, 'get', return_value=requests_response(''))
  def test_start_default_endpoints(self, _):
    self.check_start(INDIELOGIN_URL, INDIELOGIN_TOKEN_URL)

  @patch.object(util.session, 'get', return_value=requests_response('', status=500))
  def test_start_site_fetch_fails(self, _):
    self.check_start(INDIELOGIN_URL, INDIELOGIN_TOKEN_URL)

  @patch.object(util.session, 'get', return_value=requests_response(AUTH_ENDPOINT_ONLY))
  def test_start_auth_endpoint_only(self, _):
    self.check_start('http://auth/', None)

  @patch.object(util.session, 'get', return_value=requests_response("""
<html><head><link rel="token_endpoint" href="http://token/"></head></html>
"""))
  def test_start_token_endpoint_only(self, _):
    self.check_start(INDIELOGIN_URL, INDIELOGIN_TOKEN_URL)

  @patch.object(util.session, 'get', return_value=requests_response(AUTH_AND_TOKEN_ENDPOINTS))
  def test_start_auth_and_token_endpoints(self, _):
    self.check_start('http://auth/', 'http://token/')

  @patch.object(util.session, 'get', return_value=requests_response(''))
  def test_start_no_scheme_defaults_to_https(self, mock_get):
    resp = self.client.post('/start', data={'me': 'snarfed.org'})
    self.assertEqual(302, resp.status_code)
    self.assertEqual('https://snarfed.org', mock_get.call_args.args[0])

    params = parse_qs(urlparse(resp.headers['Location']).query)
    self.assertEqual(['https://snarfed.org'], params['me'])

  @patch.object(util.session, 'get', return_value=requests_response("""
<html><body><a rel="authorization_endpoint" href="http://evil/">foo</a></body></html>
"""))
  def test_start_ignores_a_tag_endpoint(self, _):
    self.check_start(INDIELOGIN_URL, INDIELOGIN_TOKEN_URL)

  @patch.object(util.session, 'get', return_value=requests_response(AUTH_AND_TOKEN_ENDPOINTS))
  def test_start_stores_state(self, _):
    resp = self.client.post('/start', data={
      'me': 'http://snarfed.org',
      'state': 'foo',
    })
    self.assertEqual(302, resp.status_code)

    location = resp.headers['Location']
    state = parse_qs(urlparse(location).query)['state'][0]
    stored = PkceCode.get_by_id(state)
    self.assertEqual('http://auth/', stored.auth_endpoint)
    self.assertEqual('http://token/', stored.token_endpoint)
    self.assertEqual('http://snarfed.org', stored.me)
    self.assertEqual('foo', stored.state)
    self.assertEqual('profile', stored.scope)
    self.assertNotIn(stored.verifier, location)

    with self.client.session_transaction() as session:
      self.assertEqual([state], session[STATES_SESSION_KEY])

  @patch.object(util.session, 'post', return_value=requests_response(json_dumps({
    'me': 'http://snarfed.org',
    'access_token': 'a_towkin',
    'refresh_token': 'r_towkin',
  })))
  @patch.object(util.session, 'get', return_value=requests_response(''))
  def test_callback(self, mock_get, mock_post):
    resp = self.callback()

    self.assert_post(mock_post, INDIELOGIN_TOKEN_URL, {
      'grant_type': 'authorization_code',
      'code': 'my_code',
      'client_id': INDIELOGIN_CLIENT_ID,
      'redirect_uri': 'http://localhost/callback',
      'code_verifier': 'my_verifier',
    })
    self.assertEqual(['http://snarfed.org'],
                     [c.args[0] for c in mock_get.call_args_list])

    auth = IndieAuth.get_by_id('http://snarfed.org')
    self.assertEqual('a_towkin', auth.access_token_str)
    self.assertEqual('r_towkin', auth.refresh_token_str)
    self.assertEqual('http://snarfed.org', json_loads(auth.user_json)['me'])

    self.assertEqual({
      'auth_entity': [auth.key.urlsafe().decode()],
      'state': ['towkin'],
      'access_token': ['a_towkin'],
      'refresh_token': ['r_towkin'],
    }, parse_qs(urlparse(resp.headers['Location']).query))

    with self.client.session_transaction() as session:
      self.assertEqual([('IndieAuth', 'http://snarfed.org')],
                       session[LOGINS_SESSION_KEY])

  @patch.object(util.session, 'post', return_value=requests_response(json_dumps({
    'me': 'http://snarfed.org',
    'access_token': 'a_towkin',
    'scope': 'profile create',
  })))
  @patch.object(util.session, 'get', return_value=requests_response(''))
  def test_callback_stores_granted_scope(self, *_):
    self.callback(scope='profile create delete')
    self.assertEqual('profile create',
                     IndieAuth.get_by_id('http://snarfed.org').scope)

  @patch.object(util.session, 'post', return_value=requests_response(json_dumps({
    'me': 'http://snarfed.org',
    'access_token': 'a_towkin',
    'scope': '',
  })))
  @patch.object(util.session, 'get', return_value=requests_response(''))
  def test_callback_no_scopes_granted(self, *_):
    self.callback(scope='profile create')
    self.assertEqual('', IndieAuth.get_by_id('http://snarfed.org').scope)

  @patch.object(util.session, 'post', return_value=requests_response(json_dumps({
    'me': 'http://snarfed.org',
    'access_token': 'a_towkin',
  })))
  @patch.object(util.session, 'get', return_value=requests_response(''))
  def test_callback_scope_omitted_defaults_to_requested(self, *_):
    self.callback(scope='profile create')
    self.assertEqual('profile create',
                     IndieAuth.get_by_id('http://snarfed.org').scope)

  def check_second_login(self, old_scope, expected_token, expected_refresh_token,
                         expected_scope):
    IndieAuth(id='http://snarfed.org', user_json='{}', access_token_str='old',
              refresh_token_str='old_refresh', scope=old_scope).put()
    self.callback(scope='profile')

    auth = IndieAuth.get_by_id('http://snarfed.org')
    self.assertEqual(expected_token, auth.access_token_str)
    self.assertEqual(expected_refresh_token, auth.refresh_token_str)
    self.assertEqual(expected_scope, auth.scope)
    self.assertEqual('http://snarfed.org', json_loads(auth.user_json)['me'])

  @patch.object(util.session, 'post', return_value=requests_response(json_dumps({
    'me': 'http://snarfed.org',
    'access_token': 'new',
    'scope': 'profile',
  })))
  @patch.object(util.session, 'get', return_value=requests_response(''))
  def test_callback_narrower_scope_keeps_existing_token(self, *_):
    self.check_second_login('create profile', 'old', 'old_refresh', 'create profile')

  @patch.object(util.session, 'post', return_value=requests_response('me=http://snarfed.org'))
  @patch.object(util.session, 'get', return_value=requests_response(''))
  def test_callback_no_token_keeps_existing_token(self, *_):
    self.check_second_login('profile', 'old', 'old_refresh', 'profile')

  @patch.object(util.session, 'post', return_value=requests_response(json_dumps({
    'me': 'http://snarfed.org',
    'access_token': 'new',
    'scope': 'profile create',
  })))
  @patch.object(util.session, 'get', return_value=requests_response(''))
  def test_callback_replaces_existing_token(self, *_):
    for old_scope in (None, 'profile', 'create profile', 'profile delete'):
      with self.subTest(old_scope=old_scope):
        self.check_second_login(old_scope, 'new', None, 'profile create')

  @patch.object(util.session, 'post', return_value=requests_response('me=http://snarfed.org'))
  @patch.object(util.session, 'get', return_value=requests_response(''))
  def test_callback_no_tokens(self, *_):
    resp = self.callback(scope='profile')

    auth = IndieAuth.get_by_id('http://snarfed.org')
    self.assertIsNone(auth.scope)
    self.assertEqual({
      'auth_entity': [auth.key.urlsafe().decode()],
      'state': ['towkin'],
    }, parse_qs(urlparse(resp.headers['Location']).query))

  @patch.object(util.session, 'post', return_value=requests_response('me=http://snarfed.org'))
  @patch.object(util.session, 'get', return_value=requests_response(''))
  def test_callback_auth_endpoint_only(self, _, mock_post):
    self.callback(auth_endpoint='http://auth/', token_endpoint=None, iss=None)
    self.assert_post(mock_post, 'http://auth/', {
      'grant_type': 'authorization_code',
      'code': 'my_code',
      'client_id': INDIELOGIN_CLIENT_ID,
      'redirect_uri': 'http://localhost/callback',
      'code_verifier': 'my_verifier',
      'me': 'http://snarfed.org',
      'state': 'towkin',
    })

  @patch.object(util.session, 'post')
  def test_callback_missing_iss(self, mock_post):
    self.callback(status=400, iss=None)
    mock_post.assert_not_called()

  @patch.object(util.session, 'post')
  def test_callback_wrong_iss(self, mock_post):
    self.callback(status=400, iss='http://evil/')
    mock_post.assert_not_called()

  @patch.object(util.session, 'post')
  def test_callback_forged_state(self, mock_post):
    state = util.encode_oauth_state({
      'token_endpoint': 'http://evil/token',
      'me': 'http://snarfed.org',
      'state': 'towkin',
    })
    resp = self.client.get(f'/callback?code=my_code&state={state}')
    self.assertEqual(400, resp.status_code)

    mock_post.assert_not_called()
    self.assertEqual([], IndieAuth.query().fetch())

  @patch.object(util.session, 'post', return_value=requests_response('me=http://snarfed.org'))
  @patch.object(util.session, 'get', return_value=requests_response(''))
  def test_callback_started_in_other_browser(self, _, mock_post):
    resp = app.test_client().post('/start', data={'me': 'http://snarfed.org'})
    state = parse_qs(urlparse(resp.headers['Location']).query)['state'][0]

    resp = self.client.get('/callback', query_string={
      'code': 'my_code',
      'state': state,
      'iss': INDIELOGIN_ISSUER,
    })
    self.assertEqual(400, resp.status_code)
    mock_post.assert_not_called()
    self.assertEqual([], IndieAuth.query().fetch())
    self.assertIsNotNone(PkceCode.get_by_id(state))

  @patch.object(util.session, 'post', return_value=requests_response('me=http://snarfed.org'))
  @patch.object(util.session, 'get', return_value=requests_response(''))
  def test_concurrent_logins(self, *_):
    states = []
    for _ in range(2):
      resp = self.client.post('/start', data={'me': 'http://snarfed.org'})
      states.append(parse_qs(urlparse(resp.headers['Location']).query)['state'][0])

    for state in states:
      resp = self.client.get('/callback', query_string={
        'code': 'my_code',
        'state': state,
        'iss': INDIELOGIN_ISSUER,
      })
      self.assertEqual(302, resp.status_code, resp.get_data(as_text=True))

    with self.client.session_transaction() as session:
      self.assertEqual([], session[STATES_SESSION_KEY])

  @patch.object(util.session, 'get', return_value=requests_response(''))
  def test_start_limits_stored_states(self, _):
    states = []
    for _ in range(MAX_STATES + 1):
      resp = self.client.post('/start', data={'me': 'http://snarfed.org'})
      states.append(parse_qs(urlparse(resp.headers['Location']).query)['state'][0])

    with self.client.session_transaction() as session:
      self.assertEqual(states[1:], session[STATES_SESSION_KEY])

  @patch.object(util.session, 'post', return_value=requests_response('me=http://snarfed.org'))
  @patch.object(util.session, 'get', return_value=requests_response(''))
  def test_callback_state_is_single_use(self, *_):
    self.callback()
    self.assertIsNone(PkceCode.get_by_id('my_state'))

    resp = self.client.get('/callback', query_string={
      'code': 'my_code',
      'state': 'my_state',
      'iss': INDIELOGIN_ISSUER,
    })
    self.assertEqual(400, resp.status_code)

  @patch.object(util.session, 'post', return_value=requests_response('me=http://other.org'))
  @patch.object(util.session, 'get', return_value=requests_response(''))
  def test_callback_different_me_same_endpoints(self, *_):
    self.callback()
    self.assertEqual(['http://other.org'],
                     [a.key.id() for a in IndieAuth.query()])

  @patch.object(util.session, 'post', return_value=requests_response('me=http://other.org'))
  @patch.object(util.session, 'get', return_value=requests_response("""
<html><head><link rel="authorization_endpoint" href="http://other/auth"></head></html>
"""))
  def test_callback_different_me_different_auth_endpoint(self, *_):
    self.callback(status=400)
    self.assertEqual([], IndieAuth.query().fetch())

  @patch.object(util.session, 'post', return_value=requests_response('me=http://other.org'))
  @patch.object(util.session, 'get', return_value=requests_response(AUTH_ENDPOINT_ONLY))
  def test_callback_different_me_auth_endpoint_only(self, *_):
    self.callback(auth_endpoint='http://auth/', token_endpoint=None)
    self.assertEqual(['http://other.org'],
                     [a.key.id() for a in IndieAuth.query()])

  @patch.object(util.session, 'post', return_value=requests_response('me=http://other.org'))
  @patch.object(util.session, 'get', return_value=requests_response(AUTH_AND_TOKEN_ENDPOINTS))
  def test_callback_different_me_different_token_endpoint(self, *_):
    self.callback(status=400, auth_endpoint='http://auth/',
                  token_endpoint='http://evil/token')
    self.assertEqual([], IndieAuth.query().fetch())

  # the datastore emulator allows incomplete keys in lookups, prod doesn't
  @patch.object(PkceCode, 'get_by_id',
                side_effect=InvalidArgument('Key path element must not be incomplete'))
  def test_callback_empty_state(self, _):
    resp = self.client.get('/callback?code=my_code&state=')
    self.assertEqual(400, resp.status_code)
