"""Mastodon OAuth drop-in.

Mastodon is an ActivityPub implementation, but it also has a REST + OAuth 2 API
independent of AP.

API docs: https://docs.joinmastodon.org/api/

Interestingly: as usual w/OAuth, they require registering apps beforehand...but
since AP and Mastodon are decentralized, there's no single place to register an
app. So they have an API for registering apps, per instance:
https://docs.joinmastodon.org/api/authentication/
Surprising, and unusual, but makes sense.
"""
import logging
from urllib.parse import quote_plus, unquote, urlencode, urljoin, urlparse, urlunparse

from flask import request
from google.cloud import ndb
from markupsafe import Markup
import requests
from webutil import appengine_info, flask_util, util
from webutil.util import (
  decode_oauth_state,
  encode_oauth_state,
  json_dumps,
  json_loads,
)

from . import views
from .models import BaseAuth

logger = logging.getLogger(__name__)

# https://docs.joinmastodon.org/api/oauth-scopes/
#
# TODO: use https://docs.joinmastodon.org/methods/oauth/#authorization-server-metadata
# to discover per-server scopes automatically
ALL_SCOPES = (
  # 'profile',  # added in 4.3.8, which many Mastodon instances aren't on yet
  # https://github.com/mastodon/mastodon/commit/e02d23b5499318432981b16d8968e109ebeca18c
  'read',
  'read:accounts',
  'read:blocks',
  'read:bookmarks',
  'read:favourites',
  'read:filters',
  'read:follows',
  'read:lists',
  'read:mutes',
  'read:notifications',
  'read:search',
  'read:statuses',
  'write',
  'write:accounts',
  'write:blocks',
  'write:bookmarks',
  'write:favourites',
  'write:filters',
  'write:follows',
  'write:lists',
  'write:media',
  'write:mutes',
  'write:notifications',
  'write:reports',
  'write:statuses',
  # 'follow',  # deprecated
  'push',
)

INSTANCE_API = '/api/v1/instance'
REGISTER_APP_API = '/api/v1/apps'
VERIFY_API = '/api/v1/accounts/verify_credentials'

# URL templates. Can't (easily) use urlencode() because I want to keep
# the %(...)s placeholders as is and fill them in later in code.
AUTH_CODE_API = '&'.join((
  '/oauth/authorize?'
  'response_type=code',
  'client_id=%(client_id)s',
  # https://docs.microsoft.com/en-us/linkedin/shared/integrations/people/profile-api?context=linkedin/consumer/context#permissions
  'scope=%(scope)s',
  # must be the same in the access token request
  'redirect_uri=%(redirect_uri)s',
  'state=%(state)s',
))

ACCESS_TOKEN_API = '/oauth/token'


def add_instance_param(url, instance):
  """Adds an instance to a callback URL, so that each instance's is different.

  Otherwise, a malicious instance could send a user to a different instance to log
  in, and we'd send that other instance's auth code to the malicious one.
  https://datatracker.ietf.org/doc/html/rfc9700#section-4.4

  Args:
    url (str): callback URL
    instance (str): instance base URL, eg https://mastodon.social/

  Returns:
    str:
  """
  return util.add_query_params(url, [('instance', urlparse(instance).netloc)])


class MastodonApp(ndb.Model):
  """A Mastodon API OAuth2 app registered with a specific instance."""
  instance = ndb.StringProperty(required=True)  # URL, eg https://mastodon.social/
  data = ndb.TextProperty(required=True)  # JSON; includes client id/secret
  instance_info = ndb.TextProperty()  # JSON; from /api/v1/instance
  app_url = ndb.StringProperty()
  app_name = ndb.StringProperty()
  created_at = ndb.DateTimeProperty(auto_now_add=True, required=True)


class MastodonLogin(ndb.Model):
  """An in-progress Mastodon OAuth login. Ephemeral.

  Stores the state query parameter across the three-way OAuth user login
  process. Only needed as a workaround for a long-standing Mastodon/Doorkeeper
  configuration bug:
  https://github.com/snarfed/bridgy/issues/911
  https://github.com/mastodon/mastodon/issues/12915
  """
  app = ndb.KeyProperty(required=True)
  state = ndb.TextProperty(required=True)
  scope = ndb.TextProperty()

  @classmethod
  def load(cls, id):
    if not util.is_int(id) or int(id) <= 0:
      flask_util.error(f'State {id} not found')

    login = cls.get_by_id(int(id))
    if not login:
      flask_util.error(f'State {id} not found')

    return login


class MastodonAuth(BaseAuth):
  """An authenticated Mastodon user.

  Provides methods that return information about this user and make OAuth-signed
  requests to the Mastodon REST API. Stores OAuth credentials in the datastore.
  See models.BaseAuth for usage details.

  Key name is the fully qualified actor address, ie @username@instance.tld.

  Mastodon scopes are per access token, so :attr:`SCOPES_RESET` is True.

  * https://github.com/snarfed/bridgy/issues/1015
  * https://github.com/snarfed/bridgy/issues/1342

  Implements get() and post() but not urlopen() or api().
  """
  SCOPES_RESET = True

  app = ndb.KeyProperty()
  access_token_str = ndb.StringProperty(required=True)
  user_json = ndb.TextProperty()
  scope = ndb.TextProperty()
  'Space-separated scopes granted to the access token. None if unknown.'

  def site_name(self):
    return 'Mastodon'

  def user_display_name(self):
    """Returns the user's full ActivityPub address, eg @ryan@mastodon.social."""
    return self.key.id()

  def instance(self):
    """Returns the instance base URL, eg https://mastodon.social/.

    Raises:
      RuntimeError: when the :class:`MastodonApp` can't be loaded
    """
    if not (app := self.app.get()):
      views.logout(self)
      msg = f'{self.key} app {self.app} is missing! logging it out'
      logger.error(msg)
      raise RuntimeError(msg)

    return app.instance

  def username(self):
    """Returns the user's username, eg ryan."""
    return json_loads(self.user_json).get('username')

  def user_id(self):
    """Returns the user's id, eg 123."""
    return json_loads(self.user_json).get('id')

  def actor_id(self):
    """Returns the user's ActivityPub actor id URL.

    Example: ``https://mastodon.social/users/ryan``
    """
    return json_loads(self.user_json).get('uri')

  def image_url(self):
    """Returns the user's profile picture URL, if any."""
    return json_loads(self.user_json).get('avatar_static')

  def access_token(self):
    """Returns the OAuth access token string."""
    return self.access_token_str

  def get(self, *args, **kwargs):
    """Wraps requests.get() and adds instance base URL and Bearer token header."""
    url = urljoin(self.instance(), args[0])
    return self._requests_call(util.requests_get, url, *args[1:], **kwargs)

  def post(self, *args, **kwargs):
    """Wraps requests.post() and adds the Bearer token header."""
    return self._requests_call(util.requests_post, *args, **kwargs)

  def _requests_call(self, fn, *args, **kwargs):
    headers = kwargs.setdefault('headers', {})
    headers['Authorization'] = 'Bearer ' + self.access_token_str

    resp = fn(*args, **kwargs)
    try:
      resp.raise_for_status()
    except BaseException as e:
      util.interpret_http_exception(e)
      raise
    return resp


class Start(views.Start):
  """Starts Mastodon auth. Requests an auth code and expects a redirect back.

  Attributes:
    DEFAULT_SCOPE: string, default OAuth scope(s) to request
    REDIRECT_PATHS: sequence of string URL paths (on this host) to register as
      OAuth callback (aka redirect) URIs in the OAuth app
    SCOPE_SEPARATOR: string, used to separate multiple scopes
    APP_CLASS: API app datastore class
    EXPIRE_APPS_BEFORE: datetime, if the API client app was created before this,
      it will be discarded and a new one will be created. Set to the last time
      you changed something material about the client, eg redirect URLs or scopes.
  """
  NAME = 'mastodon'
  LABEL = 'Mastodon'
  DEFAULT_SCOPE = 'read:accounts'
  REDIRECT_PATHS = ()
  SCOPE_SEPARATOR = ' '
  APP_CLASS = MastodonApp
  # https://github.com/snarfed/bridgy/issues/1344
  EXPIRE_APPS_BEFORE = None

  def app_name(self):
    """Returns the user-visible name of this application.

    To be overridden by subclasses. Displayed in Mastodon's OAuth prompt.
    """
    return 'oauth-dropins demo'

  def app_url(self):
    """Returns this application's web site.

    To be overridden by subclasses. Displayed in Mastodon's OAuth prompt.
    """
    # normalize trailing slash. oddly sometimes request.host_url has it,
    # sometimes it doesn't.
    return urljoin(request.host_url, '/')

  @classmethod
  def _version_ok(cls, version):
    return not version or 'Pixelfed' not in version

  def redirect_url(self, state=None, instance=None):
    """Returns the local URL for Mastodon to redirect back to after OAuth prompt.

    Args:
      state: string, user-provided value to be returned as a query parameter in
        the return redirect
      instance: string, Mastodon instance base URL, e.g.
        'https://mastodon.social'. May also be provided in the 'instance'
        request as a URL query parameter or POST body.

    Raises: ValueError if instance isn't a Mastodon instance.
    """
    # normalize instance to URL
    if not instance:
      instance = request.values['instance']

    instance = instance.strip()
    is_web = util.is_web(instance)
    parts = instance.split('@')

    if is_web:
      # it's a URL, use the hostname
      instance = urlparse(instance).netloc.split('@')[-1].split(':')[0]
    elif len(parts) == 3:
      # it's probably a handle/address, eg @user@host.com
      instance = parts[-1]

    if not util.is_web(instance):
      instance = 'https://' + instance

    # fetch instance info from this instance's API (mostly to test that it's
    # actually a Mastodon instance)
    try:
      resp = util.requests_get(urljoin(instance, INSTANCE_API))
      resp.raise_for_status()
    except requests.RequestException:
      logger.info('Error', exc_info=True)
      resp = None

    is_json = resp and util.content_type(resp) == 'application/json'
    if is_json:
      logger.debug(resp.text)
    if (not resp or not resp.ok or not is_json or
        not self._version_ok(resp.json().get('version'))):
      msg = f"Couldn't connect to {instance}, or it doesn't look like a {self.LABEL} instance."
      logger.info(resp)
      logger.info(msg)
      raise ValueError(msg)

    # if we got redirected, update instance URL
    parsed = list(urlparse(resp.url))
    parsed[2] = '/'  # path
    instance = urlunparse(parsed)

    app_name = self.app_name()
    app_url = self.app_url()
    query = self.APP_CLASS.query(self.APP_CLASS.instance == instance,
                                 self.APP_CLASS.app_url == app_url)
    if appengine_info.DEBUG:
      # disambiguate different apps in dev_appserver, since their app_url will
      # always be localhost
      query = query.filter(self.APP_CLASS.app_name == app_name)

    app = max(query.fetch(), key=lambda app: app.created_at, default=None)
    if app:
      if self.EXPIRE_APPS_BEFORE and app.created_at < self.EXPIRE_APPS_BEFORE:
        logging.info(f'Creating new client app for {instance} because existing app {app.key} was created before EXPIRE_APPS_BEFORE {self.EXPIRE_APPS_BEFORE}')
        app = None
      elif 'Sharkey' in (resp.json().get('version') or ''):
        # Sharkey's client_id is actually a Misskey auth session URL, base64 encoded.
        # sessions only work for one login, so we can't reuse it. determined from
        # Sharkey's code and Misskey's docs
        # https://activitypub.software/TransFem-org/Sharkey/-/blob/2025.4.8/packages/backend/src/server/api/mastodon/endpoints/apps.ts#L107
        # https://activitypub.software/TransFem-org/Sharkey/-/blob/2025.4.8/packages/backend/src/server/api/endpoints/auth/session/userkey.ts#L115-L116
        # https://misskey-hub.net/en/docs/for-developers/api/token/app/#_3-obtaining-an-accesstoken
        # https://github.com/snarfed/bridgy-fed/issues/1955
        logging.info(f"Creating new client app for {instance} because Sharkey apps can't be reused")
        app = None
      elif MastodonAuth.query(MastodonAuth.app == app.key).get() == None:
        # we haven't used this OAuth app to get an access token yet, and
        # Mastodon garbage collects unused apps, so check that it still exists
        # first. https://github.com/mastodon/mastodon/issues/27740
        logging.info(f'Existing app {app.key.id()} got garbage collected! Creating new one.')
        app = None

    if not app:
      app = self._register_app(instance, app_name, app_url)
      app.instance_info = resp.text
      app.put()

    logger.info(f'Starting OAuth for {self.LABEL} instance {instance}')
    app_data = json_loads(app.data)
    login = MastodonLogin(app=app.key, state=state or '', scope=self.scope)
    login.put()
    self.save_state(str(login.key.id()))
    return urljoin(instance, AUTH_CODE_API % {
      'client_id': app_data['client_id'],
      'redirect_uri': quote_plus(add_instance_param(self.to_url(), instance)),
      'state': str(login.key.id()),
      'scope': self.scope,
    })

  def _register_app(self, instance, app_name, app_url):
    """Register a Mastodon API app on a specific instance.

    https://docs.joinmastodon.org/methods/apps/

    Args:
      instance: string
      app_name: string
      app_url: string

    Returns:
      :class:`APP_CLASS`
    """
    logger.info(f"first time we've seen {self.LABEL} instance {instance} with app {app_name} {app_url}! registering an API app.")

    urls = {urljoin(request.host_url, path) for path in self.REDIRECT_PATHS}
    urls.add(self.to_url())
    redirect_uris = {add_instance_param(url, instance) for url in urls}

    resp = util.requests_post(
      urljoin(instance, REGISTER_APP_API),
      data=urlencode({
        'client_name': app_name,
        # Mastodon uses Doorkeeper for OAuth, which allows registering
        # multiple redirect URIs, separated by newlines.
        # https://github.com/doorkeeper-gem/doorkeeper/pull/298
        # https://docs.joinmastodon.org/methods/apps/
        'redirect_uris': '\n'.join(redirect_uris),
        'website': app_url,
        # https://docs.joinmastodon.org/api/oauth-scopes/
        'scopes': self.SCOPE_SEPARATOR.join(ALL_SCOPES),
      }),
      # Pixelfed requires this
      headers={'Content-Type': 'application/x-www-form-urlencoded'})
    resp.raise_for_status()

    app_data = json_loads(resp.text)
    logger.info(f'Got {util.redact(app_data)}')

    # generate a client_credential token (without expiration) to
    # prevent Mastodon from garbage collecting this OAuth client
    # https://github.com/mastodon/mastodon/issues/27740
    data = {
      'grant_type': 'client_credentials',
      'client_id': app_data['client_id'],
      'client_secret': app_data['client_secret'],
    }
    resp = util.requests_post(urljoin(instance, ACCESS_TOKEN_API), data=data)
    if resp.ok:
      resp_json = resp.json()
      logger.info(f'Got client_credential: {util.redact(resp_json)}')
      if token := resp_json.get('access_token'):
        app_data['client_credentials_token'] = token

    return self.APP_CLASS(instance=instance, app_name=app_name,
                          app_url=app_url, data=json_dumps(app_data))

  @classmethod
  def button_html(cls, *args, **kwargs):
    form_extra = kwargs.get('form_extra', Markup(''))
    assert isinstance(form_extra, Markup), form_extra
    kwargs['form_extra'] = form_extra + Markup("""
<input type="url" name="instance" class="form-control" placeholder="{} instance" scheme="https" required style="width: 135px; height: 50px; display:inline;" />""").format(cls.LABEL)
    return super(Start, cls).button_html(
      *args, input_style='background-color: #EBEBEB; padding: 5px', **kwargs)


class Callback(views.Callback):
  """The OAuth callback. Fetches an access token and stores it."""
  AUTH_CLASS = MastodonAuth

  def dispatch_request(self):
    # handle errors
    error = request.values.get('error')
    desc = request.values.get('error_description')
    if error:
      # user_cancelled_login and user_cancelled_authorize are non-standard.
      # https://tools.ietf.org/html/rfc6749#section-4.1.2.1
      if error in ('user_cancelled_login', 'user_cancelled_authorize', 'access_denied'):
        logger.info(f"User declined: {request.values.get('error_description')}")
        state = request.values.get('state')
        if state:
          state = MastodonLogin.load(state).state
        return self.finish(None, state=state)
      else:
        flask_util.error(f'{error} {desc}')

    login = MastodonLogin.load(request.values['state'])
    self.pop_state(request.values['state'])
    app = login.app.get()
    assert app
    app_data = json_loads(app.data)

    # check that this came from the instance that we sent the user to
    host = urlparse(app.instance).netloc
    if request.args.get('instance') != host:
      flask_util.error(f'Expected login from {host}. Please try again.')

    # extract auth code and request access token
    auth_code = request.values['code']
    data = {
      'grant_type': 'authorization_code',
      'code': auth_code,
      'client_id': app_data['client_id'],
      'client_secret': app_data['client_secret'],
      # redirect_uri here must be the same in the oauth code request!
      # (the value here doesn't actually matter since it's requested server side.)
      'redirect_uri': add_instance_param(request.base_url, app.instance),
    }
    resp = util.requests_post(
      urljoin(app.instance, ACCESS_TOKEN_API), data=data,
      # Pixelfed requires this
      headers={'Content-Type': 'application/x-www-form-urlencoded'})
    resp.raise_for_status()
    resp_json = resp.json()
    logger.debug(f'Access token response: {util.redact(resp_json)}')
    if resp_json.get('error'):
      flask_util.error(resp_json)

    access_token = resp_json['access_token']
    user = self.AUTH_CLASS(app=app.key, access_token_str=access_token).get(VERIFY_API).json()
    logger.debug(f'User: {user}')

    if (uri := user.get('uri')) and urlparse(uri).netloc != host:
      flask_util.error(f"{uri} isn't on {host}")

    address = f"@{user['username']}@{host}"
    app_key = app.key
    # servers may omit scope if it's the same as what we requested
    # https://datatracker.ietf.org/doc/html/rfc6749#section-5.1
    scope = resp_json.get('scope', login.scope)

    # don't let a login with narrower scopes, eg just read:accounts, clobber an
    # existing token with broader scopes
    existing = self.AUTH_CLASS.get_by_id(address)
    if (existing and existing.scope
        and set(existing.scope.split()) > set((scope or '').split())):
      logger.info(f'Keeping existing token with broader scope {existing.scope} , not {scope}')
      access_token = existing.access_token_str
      app_key = existing.app
      scope = existing.scope

    auth = self.AUTH_CLASS(id=address, app=app_key, access_token_str=access_token,
                           user_json=json_dumps(user), scope=scope)
    auth.put()

    return self.finish(auth, state=login.state)
