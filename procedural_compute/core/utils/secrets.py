import json
import os

from procedural_compute.core.utils.compute.auth import USER, User, login_user

import logging
logger = logging.getLogger(__name__)


def get_creds_from_environ():
    return [os.environ.get(i) for i in ['PROCEDURAL_USER', 'PROCEDURAL_PASS']]


def has_creds_in_environ():
    return all(get_creds_from_environ())


def _token_expired(token):
    probe = User("", "")
    probe._access_token = token
    remaining = probe.token_exp_time
    return remaining is not None and remaining <= 0


def _needs_login(user):
    if not user.token:
        return True
    return _token_expired(user.token) and not user._refresh_token


def _scene_auth(settings=None):
    if settings is not None:
        return settings
    import bpy
    scene = getattr(bpy.context, "scene", None)
    compute = getattr(scene, "Compute", None) if scene is not None else None
    return getattr(compute, "auth", None)


def _stored_records():
    """Project and task data saved with the scene, newest task first."""
    import bpy
    scene = getattr(bpy.context, "scene", None)
    compute = getattr(scene, "Compute", None) if scene is not None else None
    if compute is None:
        return []
    tasks = [
        getattr(getattr(compute, "CFD", None), "task", None),
        getattr(compute, "task", None),
    ]
    records = []
    for task in tasks:
        if task is None:
            continue
        records.append(getattr(task, "project_data", ""))
        records.append(getattr(task, "task_data", ""))
    return records


def company_id_from_json(*payloads):
    """Return the company id stored in a project or task record."""
    for payload in payloads:
        if not payload:
            continue
        try:
            data = json.loads(payload) if isinstance(payload, str) else payload
        except (TypeError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        company = data.get("company_id") or data.get("company")
        if isinstance(company, dict):
            company = company.get("id") or company.get("company_id") or company.get("slug")
        if company:
            return str(company)
    return ""


def _store_session(auth_settings, user):
    if auth_settings is None:
        return
    auth_settings.access_token = user.token
    exp_time = user.token_exp_time
    auth_settings.expire_time = "" if exp_time is None else "%.02f" % exp_time
    if user.company_id:
        auth_settings.company_id = user.company_id
    auth_settings.companies = ", ".join(
        "%s %s" % (item.get("company_id"), item.get("company_name") or item.get("company_slug") or "")
        for item in user.memberships
    )


def _identity(user):
    return (user.username, user.accounts_url, user.host_url)


def merge_session(clone, target=None):
    """Copy a finished job's refreshed tokens back into the live session.

    Called on the main thread by the job's completion step. When the signed-in
    account changed while the job ran, the clone's tokens are dropped rather
    than overwriting the new session.
    """
    target = USER[0] if target is None else target
    if clone is None or clone is target:
        return False
    if _identity(clone) != _identity(target):
        logger.info("Dropping the job's tokens: the signed-in account changed")
        return False
    if clone._access_token:
        target._access_token = clone._access_token
    if clone._refresh_token:
        target._refresh_token = clone._refresh_token
    if clone.memberships:
        target.memberships = list(clone.memberships)
    if clone.company_id:
        target.company_id = clone.company_id
    _store_session(_scene_auth(), target)
    return True


def sync_user(login=False, settings=None, user=None, records=None):
    """Copy the Authentication panel into the module user before a request.

    Main thread only. Jobs receive a clone of this user instead (see
    ``compute/context.py``); a worker must never call this.
    """
    auth_settings = _scene_auth(settings)
    user = USER[0] if user is None else user

    if auth_settings is not None:
        accounts_host = getattr(auth_settings, "accounts_host", "")
        host = getattr(auth_settings, "host", "")
        company_id = getattr(auth_settings, "company_id", "")
        username = getattr(auth_settings, "username", "")
        password = getattr(auth_settings, "password", "")
        if accounts_host:
            user.accounts_url = accounts_host.rstrip("/")
        if host:
            user.host_url = host.rstrip("/")
        if company_id:
            user.company_id = str(company_id)
        if username:
            user.username = username
        if password:
            user.password = password
        if not user.token:
            access_token = getattr(auth_settings, "access_token", "")
            refresh_token = getattr(auth_settings, "refresh_token", "")
            if access_token and (refresh_token or not _token_expired(access_token)):
                user._access_token = access_token
                user._refresh_token = refresh_token or ""

    if login and _needs_login(user):
        username, password = user.username, user.password
        if not all((username, password)):
            username, password = get_creds_from_environ()
        if all((username, password)):
            user = login_user(
                username,
                password,
                user.host_url,
                user.accounts_url,
                company_id=user.company_id,
            )
            _store_session(auth_settings, user)

    if not user.company_id:
        payloads = records if records is not None else _stored_records()
        user.company_id = company_id_from_json(*payloads)
        if auth_settings is not None and user.company_id:
            auth_settings.company_id = user.company_id

    return user


def secure_login(host=None):
    auth_settings = _scene_auth()
    if auth_settings is None:
        raise Exception("Open a scene before logging in")

    # Get the username and password firstly from the blender settings
    (uname, pw) = (auth_settings.username, auth_settings.password)
    if not all((uname, pw)):
        # If username or password are not found then try to get from environment varliables
        (uname, pw) = get_creds_from_environ()
        logger.info(f"Trying to get username/password from Environment Variables")
    else:
        logger.warn(f"Got login credentials from Blender Panels this is not secure")

    if not all((uname, pw)):
        raise Exception("No credentials in Blender panel or system environment variables: PROCEDURAL_USER, PROCEDURAL_PASS")

    user = login_user(
        uname,
        pw,
        host or auth_settings.host,
        auth_settings.accounts_host,
        company_id=auth_settings.company_id,
    )
    _store_session(auth_settings, user)

    logger.info(f"Succesfully got token for user {uname}")

    return user