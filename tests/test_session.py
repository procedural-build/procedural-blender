"""The scene Authentication panel is copied into the request user."""

from __future__ import annotations

import base64
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from procedural_compute.core.utils import secrets
from procedural_compute.core.utils.compute.auth import User


class _Auth:
    accounts_host = "http://accounts/"
    host = "http://gateway/"
    company_id = ""
    username = ""
    password = ""
    access_token = ""
    refresh_token = ""
    expire_time = ""
    companies = ""


def _jwt(exp: int) -> str:
    def part(value: dict) -> str:
        raw = json.dumps(value).encode("utf8")
        return base64.urlsafe_b64encode(raw).decode("utf8").rstrip("=")

    return "%s.%s.signature" % (part({"alg": "none"}), part({"exp": exp}))


class SessionSyncTests(unittest.TestCase):
    def test_company_id_from_a_project_record(self) -> None:
        record = json.dumps({"company": {"id": 12, "slug": "demo"}})
        self.assertEqual(secrets.company_id_from_json("", record), "12")

    def test_company_id_from_a_task_record(self) -> None:
        record = json.dumps({"company_id": "company-1"})
        self.assertEqual(secrets.company_id_from_json(record), "company-1")

    def test_sync_uses_the_panel_company(self) -> None:
        auth = _Auth()
        auth.company_id = "panel-company"
        user = User("", "")
        secrets.sync_user(settings=auth, user=user, records=[json.dumps({"company": "other"})])
        self.assertEqual(user.company_id, "panel-company")

    def test_sync_falls_back_to_the_saved_project(self) -> None:
        auth = _Auth()
        user = User("", "")
        secrets.sync_user(
            settings=auth,
            user=user,
            records=[json.dumps({"company": {"id": 12}})],
        )
        self.assertEqual(user.company_id, "12")
        self.assertEqual(auth.company_id, "12")

    def test_an_expired_saved_token_is_not_reused(self) -> None:
        auth = _Auth()
        auth.access_token = _jwt(1)
        user = User("", "")
        secrets.sync_user(settings=auth, user=user, records=[])
        self.assertEqual(user.token, "")

    def test_a_valid_saved_token_is_reused(self) -> None:
        auth = _Auth()
        auth.access_token = _jwt(4102444800)
        user = User("", "")
        secrets.sync_user(settings=auth, user=user, records=[])
        self.assertEqual(user.token, auth.access_token)

    def test_the_panel_credentials_sign_in_on_demand(self) -> None:
        auth = _Auth()
        auth.username = "user"
        auth.password = "secret"
        auth.host = "http://gateway"
        auth.accounts_host = "http://accounts"
        signed_in = User("user", "secret", host="http://gateway", accounts_host="http://accounts")
        signed_in._access_token = "access-token"
        signed_in.company_id = "company-1"
        signed_in.memberships = [{"company_id": "company-1", "company_name": "One"}]

        user = User("", "")
        with patch.object(secrets, "login_user", return_value=signed_in) as login:
            result = secrets.sync_user(login=True, settings=auth, user=user, records=[])

        login.assert_called_once_with("user", "secret", "http://gateway", "http://accounts", company_id="")
        self.assertIs(result, signed_in)
        self.assertEqual(auth.access_token, "access-token")
        self.assertEqual(auth.company_id, "company-1")
        self.assertEqual(auth.companies, "company-1 One")


if __name__ == "__main__":
    unittest.main(argv=["test_session"])
