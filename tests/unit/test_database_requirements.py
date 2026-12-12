import os
from unittest.mock import patch

import pytest
from django.test import SimpleTestCase

from tests.helpers import require_database


@patch("tests.helpers.database_unavailable", return_value="postgres is unreachable")
class TestDatabaseRequirements(SimpleTestCase):
    def test_unavailable_database_fails_collection_in_ci(self, probe):
        with patch.dict(os.environ, {"CI": "true"}):
            with pytest.raises(pytest.fail.Exception, match="postgres is unreachable"):
                require_database("postgres")
        probe.assert_called_once_with("postgres")

    def test_unavailable_database_skips_collection_locally(self, probe):
        with patch.dict(os.environ, {"CI": "false"}):
            with pytest.raises(pytest.skip.Exception, match="postgres is unreachable"):
                require_database("postgres")
        probe.assert_called_once_with("postgres")
