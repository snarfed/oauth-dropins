"""Unit tests for bluesky.py."""
from unittest.mock import patch

from flask import Flask
from google.api_core.exceptions import InvalidArgument
from jwskate import Jwk
from markupsafe import Markup
import requests
from requests_oauth2client import (
  DPoPKey,
  DPoPToken,
  OAuth2AccessTokenAuth,
  OAuth2Client,
  PrivateKeyJwt,
  PublicApp,
  TokenSerializer,
)
from webutil import util
from webutil.testutil import requests_response

from ..bluesky import (
  BlueskyAuth,
  BlueskyLogin,
  CLIENT_METADATA_TEMPLATE,
  OAuthCallback,
  OAuthStart,
  Start,
  make_session_callback,
  oauth_client_for_pds,
  PasswordCallback,
)
from ..views import STATES_SESSION_KEY
from . import testutil

DID_DOC = {
  'id': 'did:plc:alice',
  'service': [{
    'id': '#atproto_pds',
    'type': 'AtprotoPersonalDataServer',
    'serviceEndpoint': 'https://pds.alice/',
  }],
}
SESSION = {
  'did': 'did:plc:alice',
  'handle': 'alice.com',
  'accessJwt': 'towkin',
  'refreshJwt': 'reephrush',
}
PROFILE = {
  'did': 'did:plc:alice',
  'handle': 'alice.com',
}
CLIENT_METADATA = {
  **CLIENT_METADATA_TEMPLATE,
  'client_id': 'https://app.example/client-metadata.json',
  'redirect_uris': ['https://app.example/callback'],
  'token_endpoint_auth_method': 'none',
}
PRIVATE_JWK = Jwk.generate(alg='ES256', kid='k1')
PROTECTED_RESOURCE = {
  'authorization_servers': ['https://auth.example'],
}
AUTH_SERVER_METADATA = {
  'issuer': 'https://auth.example',
  'authorization_endpoint': 'https://auth.example/oauth/authorize',
  'token_endpoint': 'https://auth.example/oauth/token',
  'pushed_authorization_request_endpoint': 'https://auth.example/oauth/par',
}

app = Flask(__name__)
app.secret_key = 'sooper seekret'
app.add_url_rule('/callback', methods=['POST'],
                 view_func=PasswordCallback.as_view('callback', '/done'))


class TestOAuthStart(OAuthStart):
  CLIENT_METADATA = CLIENT_METADATA


class TestOAuthCallback(OAuthCallback):
  CLIENT_METADATA = CLIENT_METADATA


app.add_url_rule('/oauth/start', methods=['POST'],
                 view_func=TestOAuthStart.as_view('oauth_start', '/oauth/callback'))
app.add_url_rule('/oauth/callback',
                 view_func=TestOAuthCallback.as_view('oauth_callback', '/done'))


class BlueskyTest(testutil.TestCase):

  def setUp(self):
    super().setUp()
    self.client = app.test_client()

  def password_callback(self, status):
    resp = self.client.post('/callback', data={
      'username': 'alice.com',
      'password': 'passwerd',
    })
    self.assertEqual(status, resp.status_code, resp.get_data(as_text=True))
    return resp

  def test_button_html(self):
    html = Start.button_html('/start', handle='a"><b>', form_classes='x"y',
                             form_extra=Markup('<input name="z" />'))
    self.assertIsInstance(html, Markup)
    self.assertEqual("""\
<form method="post" action="/start" class="x&#34;y">
  <nobr>
    <input name="z" /><input name="handle" type="hidden" value="a&#34;&gt;&lt;b&gt;" />
    <input type="image" height="50" title="Bluesky" class="shadow"
           src="bluesky_logotype.png" style="background-color: #EEEEEE" />
    <input name="scope" type="hidden" value="">
  </nobr>
</form>
""", html)

  def test_button_html_str_form_extra(self):
    with self.assertRaises(AssertionError):
      Start.button_html('/start', form_extra='<b>')

  def test_button_html_no_form_extra(self):
    html = Start.button_html('/start', outer_classes='o')
    self.assertEqual("""\
<div class="o"><form method="post" action="/start" class="">
  <nobr>
    <input name="handle" type="text" class="form-control" placeholder="Bluesky handle" required style="width: 135px; height: 50px; display:inline;" />
    <input type="image" height="50" title="Bluesky" class="shadow"
           src="bluesky_logo.png" style="background-color: #EEEEEE" />
    <input name="scope" type="hidden" value="">
  </nobr>
</form>
</div>""", html)

  @patch('arroba.did.resolve_handle', return_value='did:plc:alice')
  @patch('arroba.did.resolve', return_value=DID_DOC)
  @patch.object(util.session, 'post', return_value=requests_response(SESSION))
  @patch.object(util.session, 'get', return_value=requests_response(PROFILE))
  def test_password_callback(self, *_):
    resp = self.password_callback(302)
    self.assertTrue(resp.headers['Location'].startswith('/done?'))

    auth = BlueskyAuth.get_by_id('did:plc:alice')
    self.assertEqual('https://pds.alice/', auth.pds_url)
    self.assertEqual('passwerd', auth.password)
    self.assertEqual(SESSION, auth.session)

  @patch('arroba.did.resolve_handle', return_value='did:plc:alice')
  @patch('arroba.did.resolve', return_value=DID_DOC)
  @patch.object(util.session, 'post', return_value=requests_response({
    **SESSION,
    'did': 'did:plc:eve',
  }))
  @patch.object(util.session, 'get', return_value=requests_response(PROFILE))
  def test_password_callback_session_other_did(self, *_):
    self.password_callback(302)
    self.assertIsNone(BlueskyAuth.get_by_id('did:plc:alice'))
    self.assertIsNone(BlueskyAuth.get_by_id('did:plc:eve'))

  @patch('arroba.did.resolve_handle', return_value='did:plc:alice')
  @patch('arroba.did.resolve', return_value=DID_DOC)
  @patch.object(util.session, 'post', return_value=requests_response(SESSION))
  @patch.object(util.session, 'get', return_value=requests_response({
    **PROFILE,
    'did': 'did:plc:eve',
  }))
  def test_password_callback_profile_other_did(self, *_):
    self.password_callback(400)
    self.assertIsNone(BlueskyAuth.get_by_id('did:plc:alice'))
    self.assertIsNone(BlueskyAuth.get_by_id('did:plc:eve'))

  def test_app_password_session(self):
    auth_entity = BlueskyAuth(id='did:plc:alice', pds_url='https://bsky.social',
                              user_json='{}', session={'accessJwt': 'towkin'})
    auth_entity.put()

    make_session_callback(auth_entity)({'accessJwt': 'nu_towkin'})

    self.assertEqual({'accessJwt': 'nu_towkin'}, auth_entity.key.get().session)

  def test_dpop_token(self):
    dpop_token = DPoPToken(access_token='towkin', _dpop_key=DPoPKey.generate())
    auth_entity = BlueskyAuth(id='did:plc:alice', pds_url='https://bsky.social',
                              user_json='{}',
                              dpop_token=TokenSerializer().dumps(dpop_token))
    auth_entity.put()

    new_token = DPoPToken(access_token='nu_towkin', _dpop_key=DPoPKey.generate())
    client = OAuth2Client(token_endpoint='https://un/used', client_id='unused',
                          client_secret='unused')
    make_session_callback(auth_entity)(
      OAuth2AccessTokenAuth(client=client, token=new_token))

    self.assertEqual(new_token,
                     TokenSerializer().loads(auth_entity.key.get().dpop_token))

  @patch.object(requests.Session, 'get', side_effect=[
    requests_response(PROTECTED_RESOURCE),
    requests_response(AUTH_SERVER_METADATA),
  ])
  def test_oauth_client_for_pds_public(self, _):
    with app.test_request_context(base_url='https://app.example/'):
      client = oauth_client_for_pds(CLIENT_METADATA, 'https://pds.alice/')

    self.assertIsInstance(client.auth, PublicApp)
    self.assertEqual('https://app.example/client-metadata.json', client.client_id)

  @patch('oauth_dropins.bluesky.PRIVATE_JWK', PRIVATE_JWK)
  @patch.object(requests.Session, 'get', side_effect=[
    requests_response(PROTECTED_RESOURCE),
    requests_response(AUTH_SERVER_METADATA),
  ])
  def test_oauth_client_for_pds_confidential(self, _):
    with app.test_request_context(base_url='https://app.example/'):
      client = oauth_client_for_pds({
        **CLIENT_METADATA,
        'token_endpoint_auth_method': 'private_key_jwt',
      }, 'https://pds.alice/')

    self.assertEqual(PrivateKeyJwt(
      client_id='https://app.example/client-metadata.json',
      private_jwk=PRIVATE_JWK,
      aud='https://auth.example',
    ), client.auth)

  @patch('oauth_dropins.bluesky.PRIVATE_JWK', PRIVATE_JWK)
  @patch.object(requests.Session, 'get', side_effect=[
    requests_response(PROTECTED_RESOURCE),
    requests_response(AUTH_SERVER_METADATA),
  ])
  def test_oauth_client_for_pds_confidential_localhost(self, _):
    with app.test_request_context(base_url='http://localhost:8080/'):
      client = oauth_client_for_pds({
        **CLIENT_METADATA,
        'scope': 'atproto repo:app.example.post',
        'token_endpoint_auth_method': 'private_key_jwt',
      }, 'https://pds.alice/')

    self.assertIsInstance(client.auth, PublicApp)
    self.assertEqual('http://localhost?redirect_uri=http://127.0.0.1:8080/callback&scope=atproto%20repo%3Aapp.example.post',
                     client.client_id)

  def test_access_token_app_password(self):
    auth_entity = BlueskyAuth(id='did:plc:alice', session={'accessJwt': 'towkin'})
    self.assertEqual('towkin', auth_entity.access_token())

  def test_access_token_oauth(self):
    dpop_token = DPoPToken(access_token='towkin', _dpop_key=DPoPKey.generate())
    auth_entity = BlueskyAuth(id='did:plc:alice',
                              dpop_token=TokenSerializer().dumps(dpop_token))
    self.assertEqual('towkin', auth_entity.access_token())

  @patch.object(requests.Session, 'request', side_effect=[
    requests_response({
      'request_uri': 'urn:my-request',
      'expires_in': 60,
    }, status=201),
    requests_response({
      'access_token': 'towkin',
      'token_type': 'DPoP',
      'sub': 'did:plc:alice',
      'scope': 'atproto',
      'expires_in': 60,
    }),
  ])
  @patch.object(requests.Session, 'get', side_effect=[
    requests_response(PROTECTED_RESOURCE),
    requests_response(AUTH_SERVER_METADATA),
    requests_response(PROTECTED_RESOURCE),
    requests_response(AUTH_SERVER_METADATA),
    requests_response(PROFILE),
  ])
  @patch('arroba.did.resolve', return_value=DID_DOC)
  @patch('arroba.did.resolve_handle', return_value='did:plc:alice')
  def oauth_login(self, *_):
    """Runs a full OAuth login that returns access token towkin, scope atproto."""
    base_url = 'https://app.example/'
    resp = self.client.post('/oauth/start', base_url=base_url,
                            data={'handle': 'alice.com'})
    self.assertEqual(302, resp.status_code, resp.get_data(as_text=True))

    state = str(BlueskyLogin.query().get().key.id())
    with self.client.session_transaction(base_url=base_url) as session:
      self.assertEqual([state], session[STATES_SESSION_KEY])

    resp = self.client.get('/oauth/callback', base_url=base_url, query_string={
      'code': 'my_code',
      'state': state,
      'iss': 'https://auth.example',
    })
    self.assertEqual(302, resp.status_code, resp.get_data(as_text=True))

  def test_oauth_start_and_callback(self):
    self.oauth_login()
    auth = BlueskyAuth.get_by_id('did:plc:alice')
    self.assertEqual('towkin', auth.access_token())
    self.assertEqual('atproto', auth.scope())

  def test_oauth_callback_existing_token(self):
    for scope, pds_url, expected in (
        ('atproto repo:app.example.post', 'https://pds.alice/', 'existing'),
        # not broader
        ('atproto', 'https://pds.alice/', 'towkin'),
        ('repo:app.example.post', 'https://pds.alice/', 'towkin'),
        (None, 'https://pds.alice/', 'towkin'),
        # account has since migrated
        ('atproto repo:app.example.post', 'https://old.pds/', 'towkin'),
    ):
      with self.subTest(scope=scope, pds_url=pds_url):
        for login in BlueskyLogin.query():
          login.key.delete()
        self.client = app.test_client()

        token = DPoPToken(access_token='existing', scope=scope,
                          _dpop_key=DPoPKey.generate())
        BlueskyAuth(id='did:plc:alice', pds_url=pds_url, user_json='{}',
                    dpop_token=TokenSerializer().dumps(token)).put()

        self.oauth_login()
        auth = BlueskyAuth.get_by_id('did:plc:alice')
        self.assertEqual(expected, auth.access_token())
        self.assertEqual('https://pds.alice/', auth.pds_url)
        self.assertEqual('alice.com', auth.user_display_name())

  def test_scope_no_oauth_token(self):
    self.assertIsNone(BlueskyAuth(id='did:plc:alice', password='x').scope())

  @patch.object(requests.Session, 'get')
  def test_oauth_callback_started_in_other_browser(self, mock_get):
    login = BlueskyLogin(did='did:plc:alice', authz_request='x').put()
    resp = self.client.get(f'/oauth/callback?code=my_code&state={login.id()}')
    self.assertEqual(400, resp.status_code)
    mock_get.assert_not_called()

  # the datastore emulator allows incomplete keys in lookups, prod doesn't
  @patch.object(BlueskyLogin, 'get_by_id',
                side_effect=InvalidArgument('Key path element must not be incomplete'))
  def test_login_load_zero_or_negative(self, _):
    for id in '0', '-1':
      with self.subTest(id=id), self.assertRaises(ValueError):
        BlueskyLogin.load(id)
