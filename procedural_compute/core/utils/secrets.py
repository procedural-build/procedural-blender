import bpy
import os
from procedural_compute.core.utils.compute.auth import login_user

import logging
logger = logging.getLogger(__name__)


def get_creds_from_environ():
    return [os.environ.get(i) for i in ['PROCEDURAL_USER', 'PROCEDURAL_PASS']]


def has_creds_in_environ():
    return all(get_creds_from_environ())


def secure_login(host=None):
    auth_settings = bpy.context.scene.Compute.auth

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

    auth_settings.access_token = user.token
    exp_time = user.token_exp_time
    auth_settings.expire_time = "" if exp_time is None else "%.02f" % exp_time
    if user.company_id:
        auth_settings.company_id = user.company_id
    auth_settings.companies = ", ".join(
        "%s %s" % (item.get("company_id"), item.get("company_name") or item.get("company_slug") or "")
        for item in user.memberships
    )

    logger.info(f"Succesfully got token for user {uname}")

    return user