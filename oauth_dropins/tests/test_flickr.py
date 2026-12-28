"""Unit tests for flickr.py."""
from unittest.mock import patch

from flask import Flask
from google.api_core.exceptions import InvalidArgument

from .. import models
from ..flickr import Callback, Start
from . import testutil

app = Flask(__name__)
app.secret_key = 'sooper seekret'
app.add_url_rule('/callback', view_func=Callback.as_view('callback', '/done'))


class FlickrTest(testutil.TestCase):

  def setUp(self):
    super().setUp()
    self.client = app.test_client()

  def test_button_html_str_form_extra(self):
    with self.assertRaises(AssertionError):
      Start.button_html('/start', form_extra='<b>')

  def test_callback_unknown_oauth_token(self):
    resp = self.client.get('/callback?oauth_token=nope&oauth_verifier=ver')
    self.assertEqual(400, resp.status_code)

  # the datastore emulator allows incomplete keys in lookups, prod doesn't
  @patch.object(models.OAuthRequestToken, 'get_by_id',
                side_effect=InvalidArgument('Key path element must not be incomplete'))
  def test_callback_missing_oauth_token(self, _):
    resp = self.client.get('/callback')
    self.assertEqual(400, resp.status_code)

  @patch.object(models.OAuthRequestToken, 'get_by_id',
                side_effect=InvalidArgument('Key path element must not be incomplete'))
  def test_callback_empty_oauth_token(self, _):
    resp = self.client.get('/callback?oauth_token=&oauth_verifier=ver')
    self.assertEqual(400, resp.status_code)
