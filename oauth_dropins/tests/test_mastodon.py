"""Unit tests for mastodon.py."""
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from flask import Flask
from google.api_core.exceptions import InvalidArgument
from webutil import util
from webutil.testutil import requests_response
from webutil.util import json_dumps, json_loads

from ..mastodon import Callback, MastodonApp, MastodonAuth, MastodonLogin, Start
from ..views import STATES_SESSION_KEY
from . import testutil

REDIRECT_URI = 'http://localhost/callback?instance=mastodon.social'

USER = {
  'id': '123',
  'username': 'alice',
  'uri': 'https://mastodon.social/users/alice',
}

app = Flask(__name__)
app.secret_key = 'sooper seekret'
app.add_url_rule('/start', view_func=Start.as_view('start', '/callback'),
                 methods=['POST'])
app.add_url_rule('/callback', view_func=Callback.as_view('callback', '/done'))


class MastodonTest(testutil.TestCase):

  def setUp(self):
    super().setUp()
    self.client = app.test_client()
    self.app = MastodonApp(instance='https://mastodon.social/',
                           app_name='oauth-dropins demo', app_url='http://localhost/',
                           data=json_dumps({
                             'client_id': 'cli_id',
                             'client_secret': 'cli_seekret',
                           }))
    self.app.put()
    self.old_app = MastodonApp(instance='https://mastodon.social/', data='{}',
                               app_name='old').put()

  def callback(self, status, instance='mastodon.social', scope=None):
    login = MastodonLogin(app=self.app.key, state='foo', scope=scope).put()
    with self.client.session_transaction() as session:
      session[STATES_SESSION_KEY] = [str(login.id())]

    resp = self.client.get(f'/callback?instance={instance}&code=my_code&state={login.id()}')
    self.assertEqual(status, resp.status_code, resp.get_data(as_text=True))
    return resp

  def test_button_html_str_form_extra(self):
    with self.assertRaises(AssertionError):
      Start.button_html('/start', form_extra='<b>')

  @patch.object(util.session, 'post', return_value=requests_response({
    'access_token': 'towkin',
  }))
  @patch.object(util.session, 'get', return_value=requests_response(USER))
  def test_callback(self, *_):
    resp = self.callback(302)
    self.assertTrue(resp.headers['Location'].startswith('/done?'))

    auth = MastodonAuth.get_by_id('@alice@mastodon.social')
    self.assertEqual('https://mastodon.social/users/alice', auth.actor_id())
    self.assertEqual('towkin', auth.access_token_str)

  @patch.object(util.session, 'post', return_value=requests_response({
    'access_token': 'towkin',
    'scope': 'read:accounts',
  }))
  @patch.object(util.session, 'get', return_value=requests_response(USER))
  def test_callback_stores_granted_scope(self, *_):
    self.callback(302, scope='read:accounts write:statuses')
    self.assertEqual('read:accounts',
                     MastodonAuth.get_by_id('@alice@mastodon.social').scope)

  @patch.object(util.session, 'post', return_value=requests_response({
    'access_token': 'towkin',
  }))
  @patch.object(util.session, 'get', return_value=requests_response(USER))
  def test_callback_scope_omitted_defaults_to_requested(self, *_):
    self.callback(302, scope='read write')
    self.assertEqual('read write',
                     MastodonAuth.get_by_id('@alice@mastodon.social').scope)

  def check_second_login(self, old_scope, expected_token, expected_app,
                         expected_scope):
    MastodonAuth(id='@alice@mastodon.social', app=self.old_app, user_json='{}',
                 access_token_str='old', scope=old_scope).put()
    self.callback(302)

    auth = MastodonAuth.get_by_id('@alice@mastodon.social')
    self.assertEqual(expected_token, auth.access_token_str)
    self.assertEqual(expected_app, auth.app)
    self.assertEqual(expected_scope, auth.scope)
    self.assertEqual(USER, json_loads(auth.user_json))

  @patch.object(util.session, 'post', return_value=requests_response({
    'access_token': 'new',
    'scope': 'read:accounts',
  }))
  @patch.object(util.session, 'get', return_value=requests_response(USER))
  def test_callback_narrower_scope_keeps_existing_token(self, *_):
    self.check_second_login('write:statuses read:accounts', 'old', self.old_app,
                            'write:statuses read:accounts')

  @patch.object(util.session, 'post', return_value=requests_response({
    'access_token': 'new',
    'scope': 'read:accounts write:statuses',
  }))
  @patch.object(util.session, 'get', return_value=requests_response(USER))
  def test_callback_replaces_existing_token(self, *_):
    for old_scope in (None, 'read:accounts', 'write:statuses read:accounts',
                      'read:accounts write:media'):
      with self.subTest(old_scope=old_scope):
        self.check_second_login(old_scope, 'new', self.app.key,
                                'read:accounts write:statuses')

  @patch.object(util.session, 'post', return_value=requests_response({
    'access_token': 'towkin',
  }))
  @patch.object(util.session, 'get', return_value=requests_response({
    **USER,
    'uri': 'https://other.social/users/alice',
  }))
  def test_callback_uri_on_other_host(self, *_):
    self.callback(400)
    self.assertIsNone(MastodonAuth.get_by_id('@alice@mastodon.social'))

  @patch.object(util.session, 'post', side_effect=[
    requests_response({'client_id': 'cli_id', 'client_secret': 'cli_seekret'}),
    requests_response({'access_token': 'cred_towkin'}),
    requests_response({'access_token': 'towkin'}),
  ])
  @patch.object(util.session, 'get', side_effect=[
    requests_response({'version': '4.3.0'}, url='https://mastodon.social/api/v1/instance'),
    requests_response(USER),
  ])
  def test_start_and_callback(self, _, mock_post):
    resp = self.client.post('/start', data={'instance': 'mastodon.social'})
    self.assertEqual(302, resp.status_code)
    query = parse_qs(urlparse(resp.headers['Location']).query)
    self.assertEqual([REDIRECT_URI], query['redirect_uri'])
    state = query['state'][0]

    register = parse_qs(mock_post.call_args_list[0].kwargs['data'])
    self.assertEqual([REDIRECT_URI], register['redirect_uris'])

    self.assertEqual('read:accounts', MastodonLogin.load(state).scope)

    with self.client.session_transaction() as session:
      self.assertEqual([state], session[STATES_SESSION_KEY])

    resp = self.client.get(f'{REDIRECT_URI}&code=my_code&state={state}')
    self.assertEqual(302, resp.status_code, resp.get_data(as_text=True))
    self.assertIsNotNone(MastodonAuth.get_by_id('@alice@mastodon.social'))
    self.assertEqual(REDIRECT_URI, mock_post.call_args.kwargs['data']['redirect_uri'])

  @patch.object(util.session, 'post')
  @patch.object(util.session, 'get', return_value=requests_response(
    {'version': '4.3.0'}, url='https://mastodon.social/api/v1/instance'))
  def test_start_reuses_app(self, _, mock_post):
    MastodonAuth(id='@alice@mastodon.social', app=self.app.key,
                 access_token_str='towkin').put()

    resp = self.client.post('/start', data={'instance': 'mastodon.social'})
    self.assertEqual(302, resp.status_code)
    query = parse_qs(urlparse(resp.headers['Location']).query)
    self.assertEqual(['cli_id'], query['client_id'])
    mock_post.assert_not_called()

  @patch.object(util.session, 'post', side_effect=[
    requests_response({'client_id': 'new_id', 'client_secret': 'new_seekret'}),
    requests_response({'access_token': 'cred_towkin'}),
  ])
  @patch.object(util.session, 'get', return_value=requests_response(
    {'version': '3.0.0 (compatible; Sharkey 2025.4.8; like Akkoma)'},
    url='https://mastodon.social/api/v1/instance'))
  def test_start_sharkey_doesnt_reuse_app(self, *_):
    MastodonAuth(id='@alice@mastodon.social', app=self.app.key,
                 access_token_str='towkin').put()

    resp = self.client.post('/start', data={'instance': 'mastodon.social'})
    self.assertEqual(302, resp.status_code)
    query = parse_qs(urlparse(resp.headers['Location']).query)
    self.assertEqual(['new_id'], query['client_id'])

    login = MastodonLogin.load(query['state'][0])
    self.assertNotEqual(self.app.key, login.app)
    self.assertEqual('new_seekret', json_loads(login.app.get().data)['client_secret'])

    # existing logins still need the old app
    self.assertIsNotNone(self.app.key.get())

  @patch.object(util.session, 'post')
  def test_callback_wrong_instance(self, mock_post):
    for instance in 'other.social', '':
      with self.subTest(instance=instance):
        self.callback(400, instance=instance)
        mock_post.assert_not_called()

  @patch.object(util.session, 'post')
  def test_callback_started_in_other_browser(self, mock_post):
    login = MastodonLogin(app=self.app.key, state='foo').put()
    resp = self.client.get(f'/callback?instance=mastodon.social&code=my_code&state={login.id()}')
    self.assertEqual(400, resp.status_code)
    mock_post.assert_not_called()

  def test_callback_declined(self):
    login = MastodonLogin(app=self.app.key, state='foo').put()
    resp = self.client.get(f'/callback?error=access_denied&state={login.id()}')
    self.assertEqual(302, resp.status_code)
    self.assertEqual('/done?declined=True', resp.headers['Location'])

  def test_callback_declined_no_state(self):
    resp = self.client.get('/callback?error=access_denied')
    self.assertEqual(302, resp.status_code)
    self.assertEqual('/done?declined=True', resp.headers['Location'])

  # the datastore emulator allows incomplete keys in lookups, prod doesn't
  @patch.object(MastodonLogin, 'get_by_id',
                side_effect=InvalidArgument('Key path element must not be incomplete'))
  def test_callback_zero_state(self, _):
    resp = self.client.get('/callback?code=my_code&state=0')
    self.assertEqual(400, resp.status_code)

  @patch.object(MastodonLogin, 'get_by_id',
                side_effect=InvalidArgument('Key path element must not be incomplete'))
  def test_callback_negative_state(self, _):
    resp = self.client.get('/callback?code=my_code&state=-1')
    self.assertEqual(400, resp.status_code)
