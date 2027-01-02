"""Unit test utilities."""
import requests
from webutil import testutil
from webutil.appengine_config import ndb_client


class TestCase(testutil.TestCase):
  """Base test case. Resets the datastore emulator and opens an ndb context."""
  def setUp(self):
    super().setUp()

    requests.post(f'http://{ndb_client.host}/reset').raise_for_status()

    self.enterContext(ndb_client.context())
