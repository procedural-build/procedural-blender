"""Accounts login and authenticated calls to the compute gateway.

Login is ``POST /api/session/login`` on auth-accounts-service. The access
token is a bearer token. The refresh token comes back as the ``acct_refresh``
cookie and is sent to ``GET /api/session`` with ``X-Auth-Client: 1``.

Gateway calls send ``Authorization: Bearer`` and ``X-Company-Id``.
"""

from urllib import request as Req
from urllib.error import HTTPError
from urllib.parse import quote, unquote, urlencode
import base64
import contextlib
import json
import logging
import threading
from datetime import datetime, timezone

from .exceptions import RequestError

logger = logging.getLogger(__name__)

_ACCOUNTS_PREFIXES = ("/api/session", "/api/me", "/api/companies", "/api/login")

DEFAULT_TIMEOUT = 30       # metadata, polling and deletes
UPLOAD_TIMEOUT = 300       # file PUTs and downloads

_operator_depth = 0
_operator_lock = threading.Lock()


@contextlib.contextmanager
def guard_main_thread_io():
    """Refuse gateway calls from an operator on the main thread.

    The guard is entered for the duration of a button press. Preparing a
    request (reading properties, exporting an STL) is main-thread work;
    sending it is not, so a gateway call made from here is a bug.
    """
    global _operator_depth
    with _operator_lock:
        _operator_depth += 1
    try:
        yield
    finally:
        with _operator_lock:
            _operator_depth -= 1


def _forbidden_on_main_thread():
    return _operator_depth > 0 and threading.current_thread() is threading.main_thread()


def printJSON(pyObj):
    json_str = json.dumps(pyObj, indent=4)
    logger.info(json_str)
    return json_str


def data_to_dict(data):
    try:
        return json.loads(data)
    except Exception:
        pass

    try:
        return data.decode() if type(data) == bytes else data
    except Exception:
        pass

    return data


def _strip_slash(url):
    return url[:-1] if url.endswith("/") else url


def _error_message(raw):
    try:
        body = json.loads(raw)
    except json.JSONDecodeError:
        return raw
    detail = body.get("detail", body) if isinstance(body, dict) else body
    if isinstance(detail, (dict, list)):
        return json.dumps(detail)
    return str(detail)


def _cookie(response, name):
    headers = getattr(response, "headers", None)
    if headers is None:
        return ""
    prefix = name + "="
    for raw in headers.get_all("Set-Cookie") or []:
        part = raw.split(";", 1)[0].strip()
        if part.startswith(prefix):
            value = part[len(prefix):]
            if len(value) >= 2 and value[0] == value[-1] == '"':
                value = value[1:-1]
            return unquote(value)
    return ""


class User():

    def __init__(self, username, password, host="http://localhost:8000",
                 accounts_host="http://localhost:8090", company_id=""):
        self.host_url = _strip_slash(host or "")
        self.accounts_url = _strip_slash(accounts_host or "")
        self.username = username
        self.password = password
        self.company_id = str(company_id or "")
        self.memberships = []
        self._access_token = ""
        self._refresh_token = ""
        self.request_log = []

    @property
    def token(self):
        return self._access_token

    @property
    def jwt_payload(self):
        parts = self._access_token.split(".")
        if len(parts) < 2:
            return None
        payload_bytes = parts[1].encode("utf8")
        missing_padding = len(payload_bytes) % 4
        if missing_padding:
            payload_bytes += b"=" * (4 - missing_padding)
        try:
            return json.loads(base64.b64decode(payload_bytes))
        except Exception:
            return None

    @property
    def token_exp_time(self):
        """Seconds remaining until the access token expires, or None."""
        payload = self.jwt_payload
        if not payload:
            return None
        exp_timestamp = payload.get("exp")
        if not exp_timestamp:
            return None
        expiry = datetime.fromtimestamp(exp_timestamp, tz=timezone.utc)
        return (expiry - datetime.now(timezone.utc)).total_seconds()

    def clear_tokens(self):
        self._access_token = ""
        self._refresh_token = ""

    def clone(self):
        """An independent copy for one job, so token refresh does not race."""
        other = User(
            self.username,
            self.password,
            host=self.host_url,
            accounts_host=self.accounts_url,
            company_id=self.company_id,
        )
        other.memberships = [dict(item) for item in self.memberships]
        other._access_token = self._access_token
        other._refresh_token = self._refresh_token
        return other

    def _is_accounts_path(self, url):
        return url.startswith(_ACCOUNTS_PREFIXES)

    def _full_url(self, url, query_params):
        if url.startswith("http://") or url.startswith("https://"):
            full = url
        elif self._is_accounts_path(url):
            full = self.accounts_url + url
        else:
            full = self.host_url + url
        if query_params:
            full = "%s?%s" % (full, urlencode(query_params))
        return full

    def _headers(self, url, extra_headers, raw, include_auth):
        headers = {"Accept": "application/json"}
        if raw:
            headers["Content-Type"] = "application/octet-stream"
        elif extra_headers is None or "Content-Type" not in extra_headers and "content-type" not in extra_headers:
            headers["Content-Type"] = "application/json"
        if extra_headers:
            headers.update(extra_headers)
        if include_auth and self.token and "Authorization" not in headers:
            headers["Authorization"] = "Bearer %s" % self.token
        gateway = not self._is_accounts_path(url)
        if gateway and include_auth:
            if not self.token:
                raise Exception(
                    "Sign in before calling the compute API. Use Properties > Scene > "
                    "Procedural Compute Scene Settings > Authentication > Login"
                )
            if not self.company_id:
                raise Exception(
                    "Set a company id in the Authentication panel before calling the compute API"
                )
            headers["X-Company-Id"] = self.company_id
        return headers

    def _read_body(self, response):
        content = response.read()
        if not content:
            return None
        try:
            return json.loads(content.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            try:
                response.read_content = content.decode("utf-8")
            except UnicodeDecodeError:
                response.read_content = content
            return response

    def _send(self, method, url, data=None, query_params=None, extra_headers=None, raw=False,
              include_auth=True, timeout=None):
        full_url = self._full_url(url, query_params)
        headers = self._headers(url, extra_headers, raw, include_auth)
        body = data
        if method in ("POST", "PUT", "PATCH") and body is not None and not raw and not isinstance(body, (bytes, bytearray)):
            body = json.dumps(body).encode("utf-8")
        if method == "GET":
            body = None

        _id = len(self.request_log) + 1
        logger.info("Sending Request #%s: [%s] %s" % (_id, method, full_url))
        self.request_log.append({
            "method": method,
            "headers": {key: value for key, value in headers.items() if key.lower() != "authorization"},
            "id": _id,
            "url": full_url,
            "time": datetime.now(timezone.utc).isoformat(),
            "data": data_to_dict(body),
        })

        request = Req.Request(full_url, method=method, data=body, headers=headers)
        timeout = DEFAULT_TIMEOUT if timeout is None else timeout
        try:
            self.last_response = Req.urlopen(request, timeout=timeout)
        except HTTPError as err:
            msg = _error_message(err.read().decode("utf-8", errors="replace"))
            logger.info(msg)
            self.last_response = None
            retry_after = err.headers.get("Retry-After") if err.headers else None
            raise RequestError(msg, err.code, retry_after=retry_after) from err
        return self._read_body(self.last_response)

    def get_token(self):
        self.clear_tokens()
        response = self._send(
            "POST",
            "/api/session/login",
            {"username": self.username, "password": self.password},
            include_auth=False,
        )
        if not isinstance(response, dict):
            raise Exception("Login did not return a JSON session")
        if response.get("challenge"):
            raise Exception(
                "Login needs another step (%s). Finish that on the accounts host, then try again."
                % response.get("challenge")
            )
        access = response.get("access_token")
        if not access:
            raise Exception("Login did not return an access token: %s" % printJSON(response))
        self._access_token = access
        self._refresh_token = _cookie(self.last_response, "acct_refresh")
        self.memberships = list(response.get("company_memberships") or [])
        if not self.company_id and self.memberships:
            self.company_id = str(self.memberships[0].get("company_id") or "")
            if len(self.memberships) > 1:
                logger.info("Several companies are available. Using %s. Change Company in the panel to switch." % self.company_id)
        logger.info("Signed in. Token expires in %s seconds." % self.token_exp_time)
        return self.token

    def refresh_token(self, time_remaining=20):
        if not self._refresh_token:
            return self.token or None
        exp_time = self.token_exp_time
        if exp_time is None or exp_time > time_remaining:
            return self.token
        response = self._send(
            "GET",
            "/api/session",
            extra_headers={
                "X-Auth-Client": "1",
                "Cookie": "acct_refresh=%s" % quote(self._refresh_token, safe=""),
            },
            include_auth=False,
        )
        if not isinstance(response, dict) or not response.get("access_token"):
            raise Exception("Could not refresh the access token")
        self._access_token = response["access_token"]
        refreshed = _cookie(self.last_response, "acct_refresh")
        if refreshed:
            self._refresh_token = refreshed
        self.memberships = list(response.get("company_memberships") or self.memberships)
        logger.info("Refreshed token. Expires in %s seconds." % self.token_exp_time)
        return self.token

    def request(self, method, url, data=None, query_params=None, extra_headers=None, raw=False,
                timeout=None):
        accounts = self._is_accounts_path(url)
        if not accounts and _forbidden_on_main_thread():
            raise RuntimeError(
                "Gateway request [%s] %s was made on Blender's main thread. "
                "Run it in a job (procedural_compute.core.jobs) instead." % (method, url)
            )
        if not accounts:
            self.refresh_token()
        return self._send(
            method,
            url,
            data=data,
            query_params=query_params,
            extra_headers=extra_headers,
            raw=raw,
            include_auth=True,
            timeout=timeout,
        )

    def show_log(self, n=1, ids=None, methods=None):
        methods = set(methods or ["POST", "PUT", "PATCH"])
        ids = set(ids or [])

        def _include(item):
            return (item.get("method") in methods) and (item.get("id") in ids if ids else True)

        rows = [item for item in self.request_log if _include(item)]
        rows = rows[-1 * n:] if len(rows) >= n else rows
        printJSON(rows)
        return rows


USER = [User("", "")]


def get_current_user():
    return USER[0]


def login_user(username, password, host, accounts_host, company_id=""):
    USER[0] = User(
        username,
        password,
        host=host,
        accounts_host=accounts_host,
        company_id=company_id,
    )
    logger.info("Signing in %s at %s" % (username, accounts_host))
    USER[0].get_token()
    return USER[0]
