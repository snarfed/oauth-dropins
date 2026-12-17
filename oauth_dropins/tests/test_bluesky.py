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
  Start,
  make_session_callback,
  oauth_client_for_pds,
  PasswordCallback,
)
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

  # the datastore emulator allows incomplete keys in lookups, prod doesn't
  @patch.object(BlueskyLogin, 'get_by_id',
                side_effect=InvalidArgument('Key path element must not be incomplete'))
  def test_login_load_zero_or_negative(self, _):
    for id in '0', '-1':
      with self.subTest(id=id), self.assertRaises(ValueError):
        BlueskyLogin.load(id)
