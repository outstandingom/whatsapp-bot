"""
Meta Instagram Business API (with Instagram Login) Service Module.
Handles OAuth code-to-token exchange, user profile lookup, Direct Message delivery,
and public/private Comment replies via graph.instagram.com.
"""

import logging
import os
import re
from typing import Tuple

import httpx

logger = logging.getLogger("instagram_service")


def get_ig_api_version() -> str:
    """Return configured Instagram Graph API version."""
    return (os.getenv("INSTAGRAM_API_VERSION", "v22.0") or "v22.0").strip()


def parse_instagram_error(res_obj) -> str:
    """Extract a readable Graph API error message + code from an Instagram API response."""
    if not res_obj:
        return "Unknown Instagram API error"
    if isinstance(res_obj, str):
        return res_obj.strip() or "Unknown Instagram API error"
    if isinstance(res_obj, dict):
        err = res_obj.get("error")
        if isinstance(err, dict):
            msg = str(err.get("message") or "").strip()
            code = err.get("code")
            subcode = err.get("error_subcode")
            details = []
            if code is not None:
                details.append(f"#{code}")
            if subcode is not None:
                details.append(f"subcode {subcode}")
            suffix = f" ({', '.join(details)})" if details else ""
            return f"{msg or 'Instagram Graph API error'}{suffix}"
        if isinstance(err, str) and err.strip():
            return err.strip()
        if res_obj.get("error_message"):
            return str(res_obj["error_message"]).strip()
    return str(res_obj)


def _strip_ig_prefix(identifier: str) -> str:
    """Strip leading 'ig:' namespace prefix from an Instagram-scoped ID."""
    raw = str(identifier or "").strip()
    if raw.lower().startswith("ig:"):
        return raw[3:].strip()
    return raw


def _split_instagram_text(text: str, max_len: int = 950) -> list[str]:
    """Split long replies cleanly on newline/space boundaries to respect Instagram's 1000-char DM limit."""
    clean = str(text or "").strip()
    if not clean:
        return []
    if len(clean) <= max_len:
        return [clean]

    chunks = []
    remaining = clean
    while remaining:
        if len(remaining) <= max_len:
            chunks.append(remaining)
            break
        slice_part = remaining[:max_len]
        split_at = slice_part.rfind("\n")
        if split_at < max_len // 3:
            split_at = slice_part.rfind(" ")
        if split_at < max_len // 3:
            split_at = max_len
        chunk = remaining[:split_at].strip()
        if chunk:
            chunks.append(chunk)
        remaining = remaining[split_at:].strip()
    return chunks


def exchange_instagram_oauth_code(
    code: str,
    redirect_uri: str,
    app_id: str,
    app_secret: str,
) -> Tuple[bool, dict]:
    """
    Exchange an Instagram Login authorization code for a short-lived token, upgrade it to
    a 60-day long-lived token, and fetch the connected business account profile.
    """
    clean_code = str(code or "").strip()
    if clean_code.endswith("#_"):
        clean_code = clean_code[:-2].strip()

    clean_redirect = str(redirect_uri or "").strip()
    clean_app_id = str(app_id or "").strip()
    clean_secret = str(app_secret or "").strip()

    if not clean_code:
        return False, {"error": "Missing authorization code from Instagram callback."}
    if not clean_app_id or not clean_secret:
        return False, {"error": "Instagram App ID and App Secret must be configured in Settings before OAuth exchange."}
    if not clean_redirect:
        return False, {"error": "Missing redirect_uri for Instagram OAuth token exchange."}

    ver = get_ig_api_version()
    form_data = {
        "client_id": clean_app_id,
        "client_secret": clean_secret,
        "grant_type": "authorization_code",
        "redirect_uri": clean_redirect,
        "code": clean_code,
    }

    short_token = ""
    user_id = ""
    last_err = ""

    try:
        with httpx.Client(timeout=15.0) as client:
            for token_url in (
                "https://api.instagram.com/oauth/access_token",
                "https://graph.instagram.com/oauth/access_token",
            ):
                res = client.post(token_url, data=form_data)
                if res.status_code == 200:
                    payload = res.json()
                    if isinstance(payload.get("data"), list) and payload["data"]:
                        entry = payload["data"][0] or {}
                    else:
                        entry = payload
                    short_token = str(entry.get("access_token") or "").strip()
                    user_id = str(entry.get("user_id") or "").strip()
                    if short_token:
                        break
                last_err = parse_instagram_error(res.json() if "application/json" in res.headers.get("content-type", "") else res.text)

            if not short_token:
                return False, {"error": last_err or "Failed to exchange Instagram authorization code for access token."}

            # Step 2: Upgrade to 60-day long-lived token
            final_token = short_token
            expires_in = 3600
            ll_res = client.get(
                "https://graph.instagram.com/access_token",
                params={
                    "grant_type": "ig_exchange_token",
                    "client_secret": clean_secret,
                    "access_token": short_token,
                },
            )
            if ll_res.status_code == 200:
                ll_data = ll_res.json()
                if ll_data.get("access_token"):
                    final_token = str(ll_data["access_token"]).strip()
                    expires_in = int(ll_data.get("expires_in") or 5184000)

            # Step 3: Fetch connected Instagram account identity
            me = {}
            me_res = client.get(
                f"https://graph.instagram.com/{ver}/me",
                params={
                    "fields": "user_id,username,name,account_type",
                    "access_token": final_token,
                },
            )
            if me_res.status_code == 200:
                me = me_res.json() or {}

            resolved_id = str(me.get("user_id") or me.get("id") or user_id or "").strip()
            return True, {
                "access_token": final_token,
                "ig_account_id": resolved_id,
                "username": str(me.get("username") or "").strip(),
                "name": str(me.get("name") or "").strip(),
                "account_type": str(me.get("account_type") or "").strip(),
                "expires_in": expires_in,
            }
    except Exception as e:
        logger.error(f"[Instagram OAuth] Exception exchanging code: {e}")
        return False, {"error": str(e)}


def fetch_instagram_user_profile(igsid: str, access_token: str) -> dict:
    """Best-effort lookup of an Instagram sender's name/username by IGSID."""
    clean_id = _strip_ig_prefix(igsid)
    token = str(access_token or "").strip()
    if not clean_id or not token:
        return {}
    clean_id = re.sub(r"[^a-zA-Z0-9._-]", "", clean_id)
    if not clean_id:
        return {}

    ver = get_ig_api_version()
    try:
        with httpx.Client(timeout=5.0) as client:
            res = client.get(
                f"https://graph.instagram.com/{ver}/{clean_id}",
                headers={"Authorization": f"Bearer {token}"},
                params={"fields": "name,username"},
            )
            if res.status_code == 200:
                data = res.json()
                return data if isinstance(data, dict) else {}
    except Exception as e:
        logger.debug(f"[Instagram Profile] Lookup skipped for {clean_id}: {e}")
    return {}


def send_instagram_dm(
    recipient_igsid: str,
    text: str,
    access_token: str,
    ig_account_id: str = "me",
) -> Tuple[bool, dict]:
    """Send a Direct Message to an Instagram IGSID via graph.instagram.com, chunked under 1000 chars."""
    token = str(access_token or "").strip()
    clean_igsid = _strip_ig_prefix(recipient_igsid)
    if not token:
        return False, {"error": "Instagram Access Token is not configured in Settings."}
    if not clean_igsid:
        return False, {"error": "Instagram recipient IGSID is missing."}

    chunks = _split_instagram_text(text, max_len=950)
    if not chunks:
        return False, {"error": "Cannot send empty Instagram DM."}

    ver = get_ig_api_version()
    account_seg = str(ig_account_id or "me").strip() or "me"
    url = f"https://graph.instagram.com/{ver}/{account_seg}/messages"
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }

    last_json = {}
    try:
        with httpx.Client(timeout=15.0) as client:
            for chunk in chunks:
                payload = {
                    "recipient": {"id": clean_igsid},
                    "message": {"text": chunk},
                }
                res = client.post(url, headers=headers, json=payload)
                try:
                    data = res.json()
                except Exception:
                    data = {"raw": res.text}
                if not (200 <= res.status_code < 300):
                    err_msg = parse_instagram_error(data)
                    logger.error(f"[Instagram DM] Send failed ({res.status_code}): {err_msg}")
                    return False, {"error": err_msg, "response": data}
                last_json = data if isinstance(data, dict) else {"result": data}
        return True, last_json
    except Exception as e:
        logger.error(f"[Instagram DM] Request error: {e}")
        return False, {"error": str(e)}


def reply_to_instagram_comment(
    comment_id: str,
    text: str,
    access_token: str,
    private_dm: bool = False,
    ig_account_id: str = "me",
) -> Tuple[bool, dict]:
    """Reply publicly to an Instagram comment or send a private DM tied to that comment_id."""
    token = str(access_token or "").strip()
    clean_cid = str(comment_id or "").strip()
    clean_text = str(text or "").strip()
    if not token:
        return False, {"error": "Instagram Access Token is not configured in Settings."}
    if not clean_cid or not clean_text:
        return False, {"error": "Comment ID and reply text are required."}

    ver = get_ig_api_version()
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }

    if private_dm:
        account_seg = str(ig_account_id or "me").strip() or "me"
        url = f"https://graph.instagram.com/{ver}/{account_seg}/messages"
        payload = {
            "recipient": {"comment_id": clean_cid},
            "message": {"text": clean_text[:950]},
        }
    else:
        url = f"https://graph.instagram.com/{ver}/{clean_cid}/replies"
        payload = {"message": clean_text[:2000]}

    try:
        with httpx.Client(timeout=15.0) as client:
            res = client.post(url, headers=headers, json=payload)
            try:
                data = res.json()
            except Exception:
                data = {"raw": res.text}
            if not (200 <= res.status_code < 300):
                err_msg = parse_instagram_error(data)
                logger.error(f"[Instagram Comment] Reply failed ({res.status_code}): {err_msg}")
                return False, {"error": err_msg, "response": data}
            return True, data if isinstance(data, dict) else {"result": data}
    except Exception as e:
        logger.error(f"[Instagram Comment] Request error: {e}")
        return False, {"error": str(e)}
