"""Bluesky auth drop-in. Supports both app password login and OAuth.

Use :class:`PasswordStart` and :class:`PasswordCallback` for app password,
class:`OAuthStart` and :class:`OAuthCallback` for OAuth.

OAuth clients are public by default. Confidential clients get longer-lived
sessions, eg on the reference PDS, tokens can be refreshed up to 2y instead of
only 2 weeks. To use a confidential client, generate a private key into a
``bluesky_oauth_private_jwk`` file in your app's directory, eg (fill in `kid`!)::

  python -c "from jwskate import Jwk; print(Jwk.generate(alg='ES256', kid='...').to_json())" > bluesky_oauth_private_jwk

If that file exists, :data:`CLIENT_METADATA_TEMPLATE` declares a confidential
client with its public key, and OAuth requests are signed with it. Keep the key
stable; changing or removing it may invalidate existing sessions.

https://atproto.com/specs/oauth#confidential-client-authentication
https://atproto.com/specs/oauth#tokens-and-session-lifetime
https://atproto.com/specs/xrpc#:~:text=App,passwords
https://docs.bsky.app/docs/advanced-guides/oauth-client
https://atproto.com/specs/oauth
https://guillp.github.io/requests_oauth2client/
https://github.com/guillp/requests_oauth2client?tab=readme-ov-file#using-dpop
"""
from datetime import timedelta
import logging
import os
import re
from urllib.parse import quote, urljoin, urlparse

import arroba.did
from flask import redirect, request
from google.cloud import ndb
from jwskate import Jwk
from lexrpc import Client
from markupsafe import Markup
import requests
from requests_oauth2client import (
  AuthorizationRequestSerializer,
  OAuth2Client,
  OAuth2Error,
  OAuth2AccessTokenAuth,
  PrivateKeyJwt,
  TokenSerializer,
)
from webutil import flask_util, util
from webutil.models import JsonProperty, Lease
from webutil.util import json_dumps, json_loads

from . import views, models

logger = logging.getLogger(__name__)

# https://github.com/snarfed/arroba/#configuration
os.environ.setdefault('PLC_HOST', 'plc.directory')
os.environ.setdefault('APPVIEW_HOST', 'api.bsky.app')

# https://docs.bsky.app/docs/advanced-guides/oauth-client#client-and-server-metadata
PROTECTED_RESOURCE_PATH = '/.well-known/oauth-protected-resource'
RESOURCE_METADATA_PATH = '/.well-known/oauth-authorization-server'
CLIENT_METADATA_TEMPLATE = {
  # Clients must fill these in
  'client_id': None,      # eg 'https://app.example.com/oauth/client-metadata.json'
  'client_name': None,    # eg 'My Example App'
  'client_uri': None,     # eg 'https://app.example.com'
  'redirect_uris': None,  # eg ['https://app.example.com/oauth/callback'],

  # standard
  'application_type': 'web',
  'dpop_bound_access_tokens': True,
  'grant_types': [
    'authorization_code',
    'refresh_token',
  ],
  'response_types': ['code'],
  'scope': 'atproto',
  'token_endpoint_auth_method': 'none',
}

# Private key for confidential clients. See module docstring.
PRIVATE_JWK = None
if private_jwk := util.read('bluesky_oauth_private_jwk'):
  PRIVATE_JWK = Jwk(util.json_loads(private_jwk))
  CLIENT_METADATA_TEMPLATE.update({
    'token_endpoint_auth_method': 'private_key_jwt',
    'token_endpoint_auth_signing_alg': PRIVATE_JWK.alg,
    'jwks': {'keys': [dict(PRIVATE_JWK.public_jwk())]},
  })
  logger.info(f'Using confidential OAuth client with key {PRIVATE_JWK.kid}')
else:
  logger.info('No bluesky_oauth_private_jwk file, using public OAuth client')

# Refreshing makes up to two token requests, the second if we need a new DPoP nonce.
# requests_oauth2client's timeout for each one is 10s.
REFRESH_LEASE_EXPIRATION = timedelta(seconds=60)
REFRESH_LEASE_TIMEOUT = timedelta(seconds=30)

_APP_CLIENT_METADATA = {
  **CLIENT_METADATA_TEMPLATE,
  'client_id': 'https://oauth-dropins.appspot.com/bluesky/client-metadata.json',
  'client_name': 'oauth-dropins demo',
  'client_uri': 'https://oauth-dropins.appspot.com/',
  'redirect_uris': ['https://oauth-dropins.appspot.com/bluesky/oauth_callback'],
}

def headers():
  """Returns the HTTP headers to send with Bluesky XRPC requests.

  Function instead of a constant so that it reads :data:`util.user_agent`
  at call time.

  ``atproto-proxy`` should be safe to include on all requests.
  https://atproto.com/specs/xrpc#service-proxying
  """
  return {
    'User-Agent': util.user_agent,
    'atproto-proxy': 'did:web:api.bsky.app#bsky_appview',
  }


def error(msg):
  logger.warning(msg)
  raise ValueError(msg)


class BlueskyLogin(ndb.Model):
  """An in-progress Bluesky OAuth login. Ephemeral.

  Stores a serialized :class:`requests_oauth2client.AuthorizationRequest` across
  HTTP requests.

  Note that this is bound to the OAuth client id that created it! If you try to
  use it to make authenticated requests with a different client id,
  eg prod vs localhost, it won't work.
  """
  state = ndb.TextProperty()
  did = ndb.StringProperty(required=True)
  authz_request = ndb.TextProperty(required=True)
  """Serialized :class:`requests_oauth2client.AuthorizationRequest`.

  Uses :meth:`requests_oauth2client.AuthorizationRequestSerializer.default_dumper` /
  :meth:`requests_oauth2client.AuthorizationRequestSerializer.default_loader`.
  """

  @classmethod
  def load(cls, id):
    if not util.is_int(id) or int(id) <= 0:
      error(f'State {id} not found')

    login = cls.get_by_id(int(id))
    if not login:
      error(f'State {id} not found')

    return login


class BlueskyAuth(models.BaseAuth):
  """An authenticated Bluesky user.

  Key id is DID.
  """
  password = ndb.StringProperty()
  pds_url = ndb.StringProperty()
  user_json = ndb.TextProperty(required=True)
  """app.bsky.actor.defs#profileViewDetailed"""
  session = JsonProperty()
  dpop_token = ndb.TextProperty()

  def site_name(self):
    return 'Bluesky'

  def access_token(self):
    """
    Returns:
      str:
    """
    if self.session:
      return self.session.get('accessJwt')
    elif self.dpop_token:
      return TokenSerializer().loads(self.dpop_token).access_token

  def scope(self):
    """
    Returns:
      str: space-separated scopes granted to the OAuth token, or None if there's no
      OAuth token or its scopes are unknown
    """
    if self.dpop_token:
      return TokenSerializer().loads(self.dpop_token).scope

  def user_display_name(self):
    """
    Returns:
      str:
    """
    return json_loads(self.user_json).get('handle')

  def image_url(self):
    """
    Returns:
      str:
    """
    return json_loads(self.user_json).get('avatar')

  def oauth_api(self, client_metadata):
    """Returns an OAuth-based :class:`lexrpc.Client` for this user.

    Requires :attr:`dpop_token` to be set.

    TODO: unify with :meth:`granary.bluesky.Bluesky.from_auth`?

    Args:
      client_metadata (dict): client info metadata,
        https://docs.bsky.app/docs/advanced-guides/oauth-client#client-and-server-metadata

    Returns:
      lexrpc.Client:
    """
    assert self.dpop_token
    pds_url = self.pds_url or pds_for_did(self.key.id())
    oauth_client = oauth_client_for_pds(client_metadata, pds_url)
    return Client(pds_url, auth=StoredTokenAuth(oauth_client, self),
                  requests_session=util.session, headers=headers())

  def _api(self, **kwargs):
    """Returns an app password based :class:`lexrpc.Client` for this user.

    Backs :meth:`models.BaseAuth.api`. Only supports app passwords, ie
    :attr:`session` or :attr:`password`, not OAuth! For OAuth, use
    :meth:`oauth_api`.

    Args:
      kwargs: passed to the :class:`lexrpc.Client` constructor

    Returns:
      lexrpc.Client:
    """
    did = self.key.id()
    client = Client(address=self.pds_url, requests_session=util.session,
                    headers=headers(), **kwargs)

    if self.session and (self.session.get('accessJwt')
                         or self.session.get('refreshJwt')):
      client.session = self.session
    elif self.password:
      client.com.atproto.server.createSession({
        'identifier': did,
        'password': self.password,
      })
    else:
      raise ValueError(f'No tokens or password for {did}')

    return client

  @staticmethod
  def _api_from_password(handle, password, **kwargs):
    """
    Args:
      handle (str)
      password (str)
      kwargs: passed to the :class:`lexrpc.Client` constructor

    Returns:
      lexrpc.Client:
    """
    did = arroba.did.resolve_handle(handle, get_fn=util.requests_get)
    if not did:
      error(f"Couldn't resolve {handle} as a Bluesky handle")
    logger.info(f'resolved {handle} to {did}')
    pds_url = pds_for_did(did)

    logger.info(f'Logging into {pds_url} as {did}...')
    client = Client(address=pds_url, requests_session=util.session,
                    headers=headers(), **kwargs)
    client.com.atproto.server.createSession({
      'identifier': handle,
      'password': password,
    })
    if (session_did := client.session.get('did')) != did:
      error(f'{pds_url} returned session for {session_did}, expected {did}')

    return client


class StoredTokenAuth(OAuth2AccessTokenAuth):
  """Refreshes and stores a :class:`BlueskyAuth`'s OAuth token when it expires.

  ATProto refresh tokens are single use, and if one is reused, the reference PDS
  revokes the entire session. So, this uses a lease to make sure that only one
  request refreshes a given user's token at a time.

  Refreshing must happen inside an ndb context, but not inside a transaction.

  https://atproto.com/specs/oauth#tokens-and-session-lifetime

  Attributes:
    auth_entity (BlueskyAuth)
  """
  def __init__(self, client, auth_entity):
    """Constructor.

    Args:
      client (requests_oauth2client.OAuth2Client)
      auth_entity (BlueskyAuth): must have :attr:`BlueskyAuth.dpop_token` set
    """
    super().__init__(client, TokenSerializer().loads(auth_entity.dpop_token))
    self.auth_entity = auth_entity

  def renew_token(self):
    """Gets a new token, either from the datastore or by refreshing.

    Raises:
      requests.Timeout: if another request is refreshing and doesn't finish in time
      requests_oauth2client.InvalidGrant: if the session has expired or been revoked
    """
    key = self.auth_entity.key
    did = key.id()
    old = None

    @ndb.transactional()
    def store(new):
      stored = key.get()
      # don't overwrite a new login
      if old and stored and stored.dpop_token == old:
        stored.dpop_token = new
        stored.put()
      else:
        logger.warning(f'Login for {did} changed while we were refreshing its OAuth token, not storing')

    try:
      with Lease.hold(f'bluesky-refresh-{did}', expiration=REFRESH_LEASE_EXPIRATION,
                      timeout=REFRESH_LEASE_TIMEOUT):
        stored = key.get(use_cache=False, use_global_cache=False)
        if stored and stored.dpop_token:
          # also update auth_entity so that if our caller stores it later, they don't
          # overwrite the new token
          old = self.auth_entity.dpop_token = stored.dpop_token
          self.token = TokenSerializer().loads(old)
          if not self.token.is_expired(self.leeway):
            logger.info(f'Another request already refreshed the OAuth token for {did}')
            return

        logger.info(f'Refreshing OAuth token for {did}')
        super().renew_token()
        self.auth_entity.dpop_token = TokenSerializer().dumps(self.token)
        store(self.auth_entity.dpop_token)

    except TimeoutError as e:
      raise requests.Timeout(f'Another request is refreshing the OAuth token for {did}') from e


class StartBase(views.Start):
  """Base class for starting Bluesky auth; only used to provide the button.
  """
  NAME = 'bluesky'
  LABEL = 'Bluesky'

  @classmethod
  def button_html(cls, *args, handle=None, **kwargs):
    if handle:
      input = Markup('<input name="handle" type="hidden" value="{}" />').format(handle)
    else:
      input = Markup('<input name="handle" type="text" class="form-control" placeholder="{} handle" required style="width: 135px; height: 50px; display:inline;" />').format(cls.LABEL)

    form_extra = kwargs.get('form_extra', Markup(''))
    assert isinstance(form_extra, Markup), form_extra
    kwargs['form_extra'] = form_extra + input
    return super().button_html(
      *args,
      image_file='bluesky_logotype.png' if handle else 'bluesky_logo.png',
      input_style='background-color: #EEEEEE',
      **kwargs)

Start = StartBase


class PasswordCallback(views.Callback):
  """
  App password login callback stub.
  """
  def dispatch_request(self):
    handle = util.remove_invisible_chars(request.values['username'])\
                 .strip().lower().removeprefix('@')
    password = request.values['password'].strip()
    state = request.values.get('state')

    # get the DID (portable user ID)
    try:
      client = BlueskyAuth._api_from_password(handle, password)
    except ValueError as e:
      logger.warning(f'Login failed: {e}')
      return self.finish(None, state=state)

    did = client.session['did']
    profile = {
      '$type': 'app.bsky.actor.defs#profileViewDetailed',
      **client.app.bsky.actor.getProfile(actor=did)
    }
    if profile.get('did') != did:
      flask_util.error(f"Profile DID {profile.get('did')} doesn't match {did}")

    auth = BlueskyAuth(
      id=did,
      password=password,
      pds_url=client.address,
      user_json=util.json_dumps(profile),
      session=client.session,
    )
    auth.put()
    return self.finish(auth, state=state)

Callback = PasswordCallback


def pds_for_did(did):
  """Resolves a DID document and extracts its PDS URL.

  https://atproto.com/specs/did#did-documents

  Args:
    did (str)

  Returns:
    str: PDS URL

  Raises:
    ValueError: if the DID couldn't be resolved, or if its DID document has no
    ATProto PDS endpoint
  """
  did_doc = arroba.did.resolve(did, get_fn=util.requests_get)
  if not did_doc:
    error(f"Couldn't resolve DID {did}")

  # based on bridgy_fed.atproto.ATProto.pds_for
  for service in did_doc.get('service', []):
    if service.get('id') in ('#atproto_pds', f'{did}#atproto_pds'):
      pds = service.get('serviceEndpoint')
      logger.info(f'{did} has PDS {pds}')
      return pds

  error(f"{did}'s DID doc has no ATProto PDS")


def oauth_client_for_pds(client_metadata, pds_url, redirect_uri=None):
  """Discovers a PDS's OAuth endpoints and creates a client.

  If ``client_metadata``'s ``token_endpoint_auth_method`` is ``private_key_jwt``,
  the client is confidential and authenticates with :data:`PRIVATE_JWK`.

  Args:
    client_metadata (dict)
    pds_url (str)
    redirect_uri (str): if not provided, defaults to the first element in
      ``redirect_uris`` in ``client_metadata`

  Returns:
    OAuth2Client:

  Raises:
    ValueError: if the DID couldn't be resolved, or if its DID document has no
    ATProto PDS endpoint
  """
  resp = util.requests_get(urljoin(pds_url, PROTECTED_RESOURCE_PATH))
  resp.raise_for_status()
  auth_server = resp.json()['authorization_servers'][0]
  logger.info(f'PDS {pds_url} has auth server {auth_server}')

  # OAuth special case for localhost client_id and redirect_uri
  # https://atproto.com/specs/oauth#:~:text=Localhost%20Client%20Development
  client_id = client_metadata['client_id']
  if not redirect_uri:
    redirect_uri = client_metadata['redirect_uris'][0]

  # localhost clients are always public
  auth = client_id
  if request.host.split(':')[0] in ('localhost', '127.0.0.1'):
    redirect_uri = urljoin('http://127.0.0.1:8080', urlparse(redirect_uri).path)
    scope = quote(client_metadata['scope'])
    auth = f'http://localhost?redirect_uri={redirect_uri}&scope={scope}'
  elif client_metadata.get('token_endpoint_auth_method') == 'private_key_jwt':
    assert PRIVATE_JWK, 'to use a confidential client, generate a key in the bluesky_oauth_private_jwk file'
    auth = PrivateKeyJwt(client_id, PRIVATE_JWK, aud=auth_server)

  return OAuth2Client.from_discovery_endpoint(
    urljoin(auth_server, RESOURCE_METADATA_PATH),
    auth=auth,
    redirect_uri=redirect_uri,
    dpop_bound_access_tokens=True,
  )


class OAuthStart(StartBase):
  """Starts the OAuth flow.

  Subclasses must populate:
    * :attr:`CLIENT_METADATA` (dict): client info metadata,
      https://docs.bsky.app/docs/advanced-guides/oauth-client#client-and-server-metadata
  """
  CLIENT_METADATA = None
  SCOPE = CLIENT_METADATA_TEMPLATE['scope']

  # https://atproto.com/specs/permission
  DEFAULT_SCOPE = 'atproto'
  SCOPE_SEPARATOR = ' '

  def redirect_url(self, state=None, handle=None):
    """Returns the URL for Bluesky to redirect back to after the OAuth prompt.

    Args:
      state (str): user-provided value to be returned as a query parameter in
        the return redirect
      handle (str): Bluesky domain handle. If ````None``, uses the ``handle``
        parameter in POST form data.

    Raises:
      ValueError, RequestException: if handle isn't a valid domain
    """
    assert self.CLIENT_METADATA
    client_id = self.CLIENT_METADATA['client_id']

    if not handle:
      handle = request.form['handle']

    handle = util.remove_invisible_chars(handle).strip().lstrip('@')
    if not re.fullmatch(util.DOMAIN_RE, handle):
      error(f"{handle} doesn't look like a domain")

    # resolve handle to DID doc and PDS base URL
    # https://atproto.com/specs/handle#handle-resolution
    did = arroba.did.resolve_handle(handle, get_fn=util.requests_get)
    if not did:
      error(f"Couldn't resolve {handle} as a Bluesky handle")
    logger.info(f'resolved {handle} to {did}')

    # generate authz URL, store session, redirect
    redirect_uri = self.to_url()
    if request.host.split(':')[0] in ('localhost', '127.0.0.1'):
      redirect_uri = urljoin('http://127.0.0.1:8080', urlparse(redirect_uri).path)

    client = oauth_client_for_pds(self.CLIENT_METADATA, pds_for_did(did),
                                  redirect_uri=redirect_uri)
    login_key = BlueskyLogin.allocate_ids(1)[0]

    try:
      authz_request = client.authorization_request(
        redirect_uri=redirect_uri, scope=self.SCOPE, state=login_key.id())
      par_request = client.pushed_authorization_request(authz_request)
    except OAuth2Error as e:
      error(e)

    serialized = AuthorizationRequestSerializer().dumps(authz_request)
    BlueskyLogin(key=login_key, state=state, did=did, authz_request=serialized).put()
    self.save_state(str(login_key.id()))

    return par_request.uri


class OAuthCallback(views.Callback):
  """Finishes the OAuth flow.

  Subclasses must populate:
    * :attr:`CLIENT_METADATA` (dict): client info metadata,
      https://docs.bsky.app/docs/advanced-guides/oauth-client#client-and-server-metadata
  """
  CLIENT_METADATA = None

  def dispatch_request(self):
    login = None
    if state_id := request.values.get('state'):
      login = BlueskyLogin.load(state_id)

    # handle errors
    err = request.values.get('error')
    desc = request.values.get('error_description')
    if err:
      msg = f'Error: {err}: {desc}'
      logger.info(msg)
      if err == 'access_denied':
        return self.finish(None, state=login.state if login else None)
      else:
        error(msg)

    if not login:
      error('Missing login')
    self.pop_state(state_id)

    pds_url = pds_for_did(login.did)
    client = oauth_client_for_pds(self.CLIENT_METADATA, pds_url,
                                  redirect_uri=request.url)

    # validate authz response, get access token
    try:
      authz_request = AuthorizationRequestSerializer().loads(login.authz_request)
      authz_resp = authz_request.validate_callback(request.url)
      token = client.authorization_code(authz_resp, validate=True)
    except OAuth2Error as e:
      error(e)

    if token.sub != login.did:
      error(f'Started login with {login.did} but authenticated {token.sub}')

    # get user profile
    appview = Client(f'https://{os.getenv("APPVIEW_HOST")}',
                     requests_session=util.session, headers=headers())
    try:
      profile = appview.app.bsky.actor.getProfile(actor=login.did)
    except BaseException as e:
      code, body = util.interpret_http_exception(e)
      if code:
        error(f'{code} {body}')
      raise

    # don't let a login with narrower scopes, eg just atproto, clobber an existing
    # token with broader scopes
    dpop_token = TokenSerializer().dumps(token)
    existing = BlueskyAuth.get_by_id(login.did)
    if (existing and existing.pds_url == pds_url
        and set((existing.scope() or '').split()) > set((token.scope or '').split())):
      logger.info(f'Keeping existing token with broader scope {existing.scope()} , not {token.scope}')
      dpop_token = existing.dpop_token

    profile['$type'] = 'app.bsky.actor.defs#profileViewDetailed'
    auth = BlueskyAuth(id=login.did,
                       pds_url=pds_url,
                       dpop_token=dpop_token,
                       user_json=util.json_dumps(profile))
    auth.put()
    return self.finish(auth, state=login.state)


def make_session_callback(auth_entity):
    """Returns a ``session_callback`` for storing refreshed tokens to the datastore.

    Used with :class:`granary.Bluesky` and :class:`lexrpc.Client`. Only for app
    password sessions. For OAuth, use :class:`StoredTokenAuth`.

    Args:
      auth_entity (BlueskyAuth)

    Returns:
      callable (dict) => None:
    """
    def callback(session):
        if session != auth_entity.session:
          logger.info(f'Storing session for {auth_entity.key.id()}')
          auth_entity.session = session
          auth_entity.put()

    return callback
