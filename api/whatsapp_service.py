"""
Meta WhatsApp Cloud API Service module.
Handles outbound messaging, media upload/download, and Cloud API communication.
"""

import os
import re
import json
import logging
import mimetypes
import httpx

logger = logging.getLogger("whatsapp_service")

# Static directory for uploaded and received photos/documents
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UPLOAD_DIR = os.path.join(BASE_DIR, "uploads")
os.makedirs(UPLOAD_DIR, exist_ok=True)


def get_env_var(key: str, default: str = "") -> str:
    """Retrieve stripped environment variable or fallback default."""
    return os.getenv(key, default).strip()


def get_meta_api_version() -> str:
    """Return configured Meta Graph API version (defaults to v23.0 for typing_indicator support)."""
    return get_env_var("WHATSAPP_API_VERSION", "v23.0") or "v23.0"


def send_meta_typing_indicator(message_id: str, phone_id: str = None, token: str = None) -> tuple[bool, str]:
    """
    Mark an incoming WhatsApp message as read and trigger the native WhatsApp 'typing...' bubble.
    Falls back to a plain read receipt if the API version/endpoint rejects typing_indicator.
    """
    token = (token or get_env_var("WHATSAPP_TOKEN")).strip()
    phone_id = (phone_id or get_env_var("WHATSAPP_PHONE_NUMBER_ID")).strip()
    msg_id = (message_id or "").strip()

    if not token or not phone_id or not msg_id:
        return False, "Missing WhatsApp token, phone_id, or incoming message_id."

    api_ver = get_meta_api_version()
    url = f"https://graph.facebook.com/{api_ver}/{phone_id}/messages"
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    payload = {
        "messaging_product": "whatsapp",
        "status": "read",
        "message_id": msg_id,
        "typing_indicator": {"type": "text"},
    }

    try:
        with httpx.Client(timeout=5.0) as client:
            res = client.post(url, headers=headers, json=payload)
            if res.status_code == 200:
                return True, res.text
            logger.warning(f"[Meta Typing Indicator] Status {res.status_code}: {res.text}. Trying plain read receipt...")
            fallback_payload = {
                "messaging_product": "whatsapp",
                "status": "read",
                "message_id": msg_id,
            }
            fb = client.post(url, headers=headers, json=fallback_payload)
            return fb.status_code == 200, fb.text
    except Exception as e:
        logger.warning(f"[Meta Typing Indicator] Error: {e}")
        return False, str(e)


def send_meta_whatsapp_message(recipient_number: str, message_text: str, phone_id: str = None, token: str = None):
    """
    Send text message to user via Meta WhatsApp Cloud API.
    Returns (success: bool, response_or_error: str).
    """
    token = (token or get_env_var("WHATSAPP_TOKEN")).strip()
    phone_id = (phone_id or get_env_var("WHATSAPP_PHONE_NUMBER_ID")).strip()

    if not token or not phone_id:
        return False, "Meta WhatsApp Token or Phone Number ID is not configured."

    url = f"https://graph.facebook.com/{get_meta_api_version()}/{phone_id}/messages"
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json"
    }
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": recipient_number,
        "type": "text",
        "text": {"preview_url": False, "body": message_text}
    }

    try:
        with httpx.Client(timeout=10.0) as client:
            res = client.post(url, headers=headers, json=payload)
            return res.status_code == 200, res.text
    except Exception as e:
        logger.error(f"[Meta Send Message] Error sending to {recipient_number}: {e}")
        return False, str(e)


def parse_meta_error(res_text: str) -> str:
    """Extract a readable one-line error description from Meta Graph API JSON responses."""
    raw = str(res_text or "").strip()
    if not raw:
        return "Unknown Meta API error"
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict) and "error" in parsed:
            err = parsed["error"]
            if isinstance(err, dict):
                user_title = str(err.get("error_user_title") or "").strip()
                user_msg = str(err.get("error_user_msg") or "").strip()
                msg = str(err.get("message") or "").strip()
                code = err.get("code")
                parts = []
                if user_title:
                    parts.append(user_title)
                if user_msg and user_msg != msg:
                    parts.append(user_msg)
                if msg:
                    parts.append(msg)
                out = " — ".join(parts) if parts else raw
                if code is not None:
                    out = f"{out} (#{code})"
                return out
            return str(err)
    except Exception:
        pass
    return raw[:300]


def inspect_meta_token_and_waba(token: str = None, candidate_id: str = "", phone_id: str = "") -> dict:
    """
    Inspect a Meta token + candidate ID to resolve a real WABA ID (even if user pasted a Meta
    Business Portfolio ID) and return actionable permission diagnostics on #100 errors.
    """
    tok = (token or get_env_var("WHATSAPP_TOKEN")).strip()
    cand = str(candidate_id or "").strip()
    pid = str(phone_id or "").strip()
    if not tok:
        return {
            "resolved_waba_id": "",
            "has_management_scope": False,
            "authorized_waba_ids": [],
            "note": "",
            "hint": "Connect your Meta WhatsApp Access Token in Settings first.",
        }

    api_ver = get_meta_api_version()
    headers = {"Authorization": f"Bearer {tok}"}

    resolved_waba_id = ""
    note = ""
    has_mgmt = False
    debug_ok = False
    mgmt_targets: list[str] = []
    msg_targets: list[str] = []

    try:
        with httpx.Client(timeout=8.0) as client:
            # A. If candidate_id looks like a Meta Business Portfolio ID, resolve owned/client WABAs
            if cand and cand != pid:
                for edge in ("owned_whatsapp_business_accounts", "client_whatsapp_business_accounts"):
                    if resolved_waba_id:
                        break
                    try:
                        edge_url = f"https://graph.facebook.com/{api_ver}/{cand}/{edge}"
                        r_edge = client.get(edge_url, headers=headers, params={"fields": "id,name"})
                        if r_edge.status_code == 200:
                            wabas = r_edge.json().get("data", []) or []
                            for w in wabas:
                                wid = str((w or {}).get("id") or "").strip()
                                if wid and wid != pid:
                                    resolved_waba_id = wid
                                    note = f"Auto-resolved WABA ID {wid} from Business ID {cand}"
                                    break
                    except Exception as e:
                        logger.debug(f"[WABA Inspect] {edge} fallback: {e}")

            # B. Inspect debug_token scopes & granular_scopes
            try:
                dbg_url = f"https://graph.facebook.com/{api_ver}/debug_token"
                res = client.get(dbg_url, headers=headers, params={"input_token": tok, "access_token": tok})
                if res.status_code == 200:
                    debug_ok = True
                    ddata = res.json().get("data", {}) or {}
                    scopes = [str(s) for s in (ddata.get("scopes") or [])]
                    gscopes = ddata.get("granular_scopes") or []
                    if "whatsapp_business_management" in scopes:
                        has_mgmt = True
                    for sc in gscopes:
                        if not isinstance(sc, dict):
                            continue
                        sname = str(sc.get("scope") or "")
                        tids = [str(x).strip() for x in (sc.get("target_ids") or []) if str(x).strip() and str(x).strip() != pid]
                        if sname == "whatsapp_business_management":
                            has_mgmt = True
                            for tid_val in tids:
                                if tid_val not in mgmt_targets:
                                    mgmt_targets.append(tid_val)
                        elif sname == "whatsapp_business_messaging":
                            for tid_val in tids:
                                if tid_val not in msg_targets:
                                    msg_targets.append(tid_val)
                    if not resolved_waba_id:
                        if mgmt_targets:
                            resolved_waba_id = mgmt_targets[0]
                        elif msg_targets:
                            resolved_waba_id = msg_targets[0]
            except Exception as e:
                logger.debug(f"[WABA Inspect] debug_token fallback: {e}")

            # C. Fallback via me/businesses
            if not resolved_waba_id:
                try:
                    biz_url = f"https://graph.facebook.com/{api_ver}/me/businesses"
                    res2 = client.get(
                        biz_url,
                        headers=headers,
                        params={"fields": "id,name,owned_whatsapp_business_accounts{id,name}"},
                    )
                    if res2.status_code == 200:
                        businesses = res2.json().get("data", []) or []
                        for b in businesses:
                            wabas = ((b or {}).get("owned_whatsapp_business_accounts") or {}).get("data", []) or []
                            for w in wabas:
                                wid = str((w or {}).get("id") or "").strip()
                                if wid and wid != pid:
                                    resolved_waba_id = wid
                                    break
                            if resolved_waba_id:
                                break
                except Exception as e:
                    logger.debug(f"[WABA Inspect] me/businesses fallback: {e}")
    except Exception as e:
        logger.warning(f"[WABA Inspect] Unexpected error: {e}")

    if cand and pid and cand == pid:
        hint = (
            "You entered your Phone Number ID in the WABA ID field. Use your WhatsApp Business Account ID "
            "(WABA ID) from Meta Developers → WhatsApp → API Setup instead."
        )
    elif debug_ok and not has_mgmt:
        hint = (
            "Your Meta Access Token is missing the 'whatsapp_business_management' permission. In Meta Business "
            "Settings → Users → System Users → Generate New Token, enable BOTH 'whatsapp_business_messaging' "
            "and 'whatsapp_business_management', and assign your WhatsApp Account asset with Full Control."
        )
    elif mgmt_targets and cand and cand not in mgmt_targets:
        hint = (
            f"ID '{cand}' is not an authorized WABA for this token (likely a Meta Business Portfolio ID or wrong account). "
            f"Authorized WABA ID(s): {', '.join(mgmt_targets)}."
        )
    else:
        hint = (
            "Verify that this ID is your WhatsApp Business Account ID (WABA ID from Meta Developers → WhatsApp → "
            "API Setup — NOT your Business Portfolio ID or Phone Number ID) and that your System User has "
            "'whatsapp_business_management' permission on this WhatsApp Account."
        )

    return {
        "resolved_waba_id": resolved_waba_id,
        "has_management_scope": has_mgmt,
        "authorized_waba_ids": mgmt_targets or msg_targets,
        "note": note,
        "hint": hint,
    }


def discover_meta_waba_id(token: str = None, phone_id: str = None, candidate_id: str = "") -> str:
    """Auto-discover the WhatsApp Business Account (WABA) ID from a Meta System User / Cloud token."""
    diag = inspect_meta_token_and_waba(token=token, candidate_id=candidate_id, phone_id=phone_id or "")
    return str(diag.get("resolved_waba_id") or "")


def sanitize_meta_template_name(raw_name: str) -> str:
    """Convert any human title into a valid lowercase alphanumeric+underscore Meta template name."""
    cleaned = re.sub(r"[^a-z0-9_]+", "_", str(raw_name or "").strip().lower())
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    if not cleaned or cleaned[0].isdigit():
        cleaned = f"tpl_{cleaned}" if cleaned else "tpl_message"
    return cleaned[:60].strip("_") or "tpl_message"


def prepare_meta_template_body(body_text: str) -> tuple[str, list[str]]:
    """
    Convert {{name}} / {{business}} / {{1}} placeholders into sequential Meta {{1}}, {{2}} placeholders
    and generate non-empty sample example values required by Meta Graph API.
    """
    raw = str(body_text or "").strip()
    if "{{" not in raw:
        return raw, []

    sample_map = {
        "name": "Rahul",
        "customer_name": "Rahul",
        "user_name": "Rahul",
        "business": "Apex Enterprises",
        "business_name": "Apex Enterprises",
        "company": "Apex Enterprises",
        "company_name": "Apex Enterprises",
        "area": "Indore",
        "city": "Indore",
        "locality": "Indore",
        "location": "Indore",
        "category": "Retail",
        "business_category": "Retail",
        "industry": "Retail",
        "phone": "919876543210",
        "service": "WhatsApp Automation",
        "date_time": "Tomorrow at 2 PM",
        "datetime": "Tomorrow at 2 PM",
        "date": "Tomorrow",
    }

    pattern = re.compile(r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}")
    tokens = pattern.findall(raw)
    if not tokens:
        return raw, []

    all_numeric = all(t.isdigit() for t in tokens)
    if all_numeric:
        nums = sorted({int(t) for t in tokens if int(t) > 0})
        if not nums:
            return raw, []
        # Ensure sequential 1..N mapping so Meta never rejects gaps
        remap = {str(n): str(i + 1) for i, n in enumerate(nums)}
        formatted = pattern.sub(lambda m: "{{" + remap.get(m.group(1), m.group(1)) + "}}", raw)
        examples = [f"Sample Value {i + 1}" for i in range(len(nums))]
        return formatted, examples

    assigned: dict[str, int] = {}
    ordered_keys: list[str] = []

    def _replace(match):
        tok = match.group(1).strip().lower()
        if tok not in assigned:
            assigned[tok] = len(ordered_keys) + 1
            ordered_keys.append(tok)
        return f"{{{{{assigned[tok]}}}}}"

    formatted = pattern.sub(_replace, raw)
    examples = [sample_map.get(k, f"Sample Value {idx + 1}") for idx, k in enumerate(ordered_keys)]
    return formatted, examples


def fetch_meta_templates(waba_id: str, token: str = None, limit: int = 100) -> tuple[bool, list | str]:
    """Fetch official WhatsApp templates from Meta Graph API for a WABA."""
    tok = (token or get_env_var("WHATSAPP_TOKEN")).strip()
    wid = str(waba_id or "").strip()
    if not tok or not wid:
        return False, "Missing Meta WhatsApp Token or WABA ID."

    url = f"https://graph.facebook.com/{get_meta_api_version()}/{wid}/message_templates"
    headers = {"Authorization": f"Bearer {tok}"}
    params = {
        "fields": "id,name,status,category,language,components,rejected_reason",
        "limit": max(1, min(int(limit or 100), 250)),
    }

    try:
        with httpx.Client(timeout=15.0) as client:
            res = client.get(url, headers=headers, params=params)
            if res.status_code != 200:
                return False, parse_meta_error(res.text)

            raw_list = res.json().get("data", []) or []
            normalized = []
            for tpl in raw_list:
                comps = tpl.get("components") or []
                body_text = ""
                header_text = ""
                footer_text = ""
                for c in comps:
                    ctype = str(c.get("type") or "").upper()
                    if ctype == "BODY":
                        body_text = str(c.get("text") or "")
                    elif ctype == "HEADER" and str(c.get("format") or "TEXT").upper() == "TEXT":
                        header_text = str(c.get("text") or "")
                    elif ctype == "FOOTER":
                        footer_text = str(c.get("text") or "")

                var_matches = re.findall(r"\{\{\s*(\d+)\s*\}\}", body_text)
                var_count = max((int(v) for v in var_matches), default=0)
                normalized.append({
                    "id": str(tpl.get("id") or ""),
                    "name": str(tpl.get("name") or ""),
                    "status": str(tpl.get("status") or "PENDING").upper(),
                    "category": str(tpl.get("category") or "UTILITY").upper(),
                    "language": str(tpl.get("language") or "en_US"),
                    "rejected_reason": str(tpl.get("rejected_reason") or ""),
                    "body_text": body_text,
                    "header_text": header_text,
                    "footer_text": footer_text,
                    "variable_count": var_count,
                    "components": comps,
                })
            return True, normalized
    except Exception as e:
        logger.error(f"[Meta Fetch Templates] Error: {e}")
        return False, str(e)


def create_meta_template(
    waba_id: str,
    token: str,
    name: str,
    category: str,
    language: str,
    body_text: str,
    header_text: str = "",
    footer_text: str = "",
) -> tuple[bool, dict | str]:
    """Create and submit a WhatsApp message template to Meta Graph API for approval."""
    tok = (token or get_env_var("WHATSAPP_TOKEN")).strip()
    wid = str(waba_id or "").strip()
    if not tok or not wid:
        return False, "Missing Meta WhatsApp Token or WABA ID."

    meta_name = sanitize_meta_template_name(name)
    cat = (category or "UTILITY").strip().upper()
    if cat not in {"MARKETING", "UTILITY", "AUTHENTICATION"}:
        cat = "UTILITY"
    lang = (language or "en_US").strip() or "en_US"

    formatted_body, examples = prepare_meta_template_body(body_text)
    if not formatted_body:
        return False, "Template body text cannot be empty."

    components = []
    if str(header_text or "").strip():
        components.append({
            "type": "HEADER",
            "format": "TEXT",
            "text": str(header_text).strip()[:60],
        })

    body_comp: dict = {"type": "BODY", "text": formatted_body}
    if examples:
        body_comp["example"] = {"body_text": [examples]}
    components.append(body_comp)

    if str(footer_text or "").strip():
        components.append({
            "type": "FOOTER",
            "text": str(footer_text).strip()[:60],
        })

    url = f"https://graph.facebook.com/{get_meta_api_version()}/{wid}/message_templates"
    headers = {
        "Authorization": f"Bearer {tok}",
        "Content-Type": "application/json",
    }
    payload = {
        "name": meta_name,
        "language": lang,
        "category": cat,
        "components": components,
    }

    try:
        with httpx.Client(timeout=20.0) as client:
            res = client.post(url, headers=headers, json=payload)
            if res.status_code in (200, 201):
                data = res.json() if res.content else {}
                return True, {
                    **data,
                    "name": meta_name,
                    "category": cat,
                    "language": lang,
                    "status": str(data.get("status") or "PENDING").upper(),
                    "body_text": formatted_body,
                }
            return False, parse_meta_error(res.text)
    except Exception as e:
        logger.error(f"[Meta Create Template] Error: {e}")
        return False, str(e)


def delete_meta_template(waba_id: str, token: str, template_name: str) -> tuple[bool, dict | str]:
    """Delete an official template from a Meta WhatsApp Business Account by name."""
    tok = (token or get_env_var("WHATSAPP_TOKEN")).strip()
    wid = str(waba_id or "").strip()
    tname = str(template_name or "").strip()
    if not tok or not wid or not tname:
        return False, "Missing Meta WhatsApp Token, WABA ID, or template name."

    url = f"https://graph.facebook.com/{get_meta_api_version()}/{wid}/message_templates"
    headers = {"Authorization": f"Bearer {tok}"}

    try:
        with httpx.Client(timeout=15.0) as client:
            res = client.delete(url, headers=headers, params={"name": tname})
            if res.status_code == 200:
                return True, res.json() if res.content else {"success": True}
            return False, parse_meta_error(res.text)
    except Exception as e:
        logger.error(f"[Meta Delete Template] Error: {e}")
        return False, str(e)


def send_meta_whatsapp_template(
    recipient_number: str,
    template_name: str,
    language_code: str = "en_US",
    body_params: list = None,
    phone_id: str = None,
    token: str = None,
) -> tuple[bool, str]:
    """Send an approved official Meta WhatsApp template message (works outside the 24h customer window)."""
    tok = (token or get_env_var("WHATSAPP_TOKEN")).strip()
    pid = (phone_id or get_env_var("WHATSAPP_PHONE_NUMBER_ID")).strip()
    tname = str(template_name or "").strip()

    if not tok or not pid:
        return False, "Meta WhatsApp Token or Phone Number ID is not configured."
    if not tname:
        return False, "Meta template name is required."

    template_obj: dict = {
        "name": tname,
        "language": {"code": (language_code or "en_US").strip() or "en_US"},
    }

    if body_params and isinstance(body_params, list):
        clean_params = []
        for p in body_params:
            # Meta Cloud API rejects newlines, tabs, or >3 consecutive spaces in template parameters
            val = re.sub(r"\s+", " ", str(p if p is not None else "")).strip()
            clean_params.append({"type": "text", "text": val or "Customer"})
        if clean_params:
            template_obj["components"] = [{"type": "body", "parameters": clean_params}]

    url = f"https://graph.facebook.com/{get_meta_api_version()}/{pid}/messages"
    headers = {
        "Authorization": f"Bearer {tok}",
        "Content-Type": "application/json",
    }
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": recipient_number,
        "type": "template",
        "template": template_obj,
    }

    try:
        with httpx.Client(timeout=15.0) as client:
            res = client.post(url, headers=headers, json=payload)
            return res.status_code == 200, res.text
    except Exception as e:
        logger.error(f"[Meta Send Template] Error sending to {recipient_number}: {e}")
        return False, str(e)


def upload_meta_media(file_bytes: bytes, filename: str, mime_type: str = "application/octet-stream", phone_id: str = None, token: str = None) -> str:
    """
    Uploads photo or document binary to Meta WhatsApp Media API and returns media_id.
    """
    token = (token or get_env_var("WHATSAPP_TOKEN")).strip()
    phone_id = (phone_id or get_env_var("WHATSAPP_PHONE_NUMBER_ID")).strip()
    if not token or not phone_id:
        return None

    url = f"https://graph.facebook.com/{get_meta_api_version()}/{phone_id}/media"
    headers = {"Authorization": f"Bearer {token}"}
    files = {
        "file": (filename, file_bytes, mime_type),
    }
    data = {"messaging_product": "whatsapp"}

    try:
        with httpx.Client(timeout=30.0) as client:
            res = client.post(url, headers=headers, files=files, data=data)
            if res.status_code == 200:
                return res.json().get("id")
            logger.error(f"[Meta Media Upload] Failed {res.status_code}: {res.text}")
            return None
    except Exception as e:
        logger.error(f"[Meta Media Upload] Exception: {e}")
        return None


def send_meta_whatsapp_media(recipient_number: str, media_type: str, media_id: str = None, media_link: str = None, caption: str = "", filename: str = "", phone_id: str = None, token: str = None):
    """
    Send photo, document, or video to user via Meta WhatsApp Cloud API.
    Returns (success: bool, response_or_error: str).
    """
    token = (token or get_env_var("WHATSAPP_TOKEN")).strip()
    phone_id = (phone_id or get_env_var("WHATSAPP_PHONE_NUMBER_ID")).strip()
    if not token or not phone_id:
        return False, "Meta WhatsApp Token or Phone Number ID is not configured."

    url = f"https://graph.facebook.com/{get_meta_api_version()}/{phone_id}/messages"
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json"
    }

    media_payload = {}
    if media_id:
        media_payload["id"] = media_id
    elif media_link:
        media_payload["link"] = media_link

    if caption and media_type in ("image", "document", "video"):
        media_payload["caption"] = caption
    if media_type == "document" and filename:
        media_payload["filename"] = filename

    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": recipient_number,
        "type": media_type,
        media_type: media_payload
    }

    try:
        with httpx.Client(timeout=20.0) as client:
            res = client.post(url, headers=headers, json=payload)
            return res.status_code == 200, res.text
    except Exception as e:
        logger.error(f"[Meta Send Media] Error sending to {recipient_number}: {e}")
        return False, str(e)


_MIME_EXT_MAP = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "video/mp4": ".mp4",
    "video/3gpp": ".3gp",
    "video/quicktime": ".mov",
    "application/pdf": ".pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/msword": ".doc",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/vnd.ms-excel": ".xls",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
    "text/csv": ".csv",
    "text/plain": ".txt",
    "text/markdown": ".md",
    "application/json": ".json",
    "application/zip": ".zip",
    "audio/ogg": ".ogg",
    "audio/opus": ".ogg",
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/mp4": ".m4a",
    "audio/m4a": ".m4a",
    "audio/aac": ".m4a",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/webm": ".webm",
}

_EXT_MIME_FALLBACK = {
    ".pdf": "application/pdf",
    ".doc": "application/msword",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xls": "application/vnd.ms-excel",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".csv": "text/csv",
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".json": "application/json",
    ".zip": "application/zip",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".mp4": "video/mp4",
    ".ogg": "audio/ogg",
    ".mp3": "audio/mpeg",
}


def download_meta_media(media_id: str, default_ext: str = ".bin", token: str = None, orig_filename: str = "") -> tuple:
    """
    Downloads incoming media from Meta WhatsApp Cloud API and saves locally to /uploads.
    Returns (url, filename, mime_type).
    """
    token = (token or get_env_var("WHATSAPP_TOKEN")).strip()
    if not token or not media_id:
        return None, None, None

    try:
        meta_url = f"https://graph.facebook.com/{get_meta_api_version()}/{media_id}"
        headers = {"Authorization": f"Bearer {token}"}
        with httpx.Client(timeout=20.0) as client:
            res1 = client.get(meta_url, headers=headers)
            if res1.status_code != 200:
                logger.error(f"[Meta Media Download] Metadata failed for {media_id}: {res1.text}")
                return None, None, None

            data = res1.json()
            download_url = data.get("url")
            mime_type = str(data.get("mime_type") or "application/octet-stream")
            mime_base = mime_type.split(";")[0].strip().lower()

            res2 = client.get(download_url, headers={"Authorization": f"Bearer {token}", "User-Agent": "WhatsAppBot/1.0"})
            if res2.status_code == 200:
                ext = _MIME_EXT_MAP.get(mime_base)
                if not ext and orig_filename:
                    orig_ext = os.path.splitext(str(orig_filename).strip())[1].lower()
                    if re.match(r"^\.[a-z0-9]{1,8}$", orig_ext):
                        ext = orig_ext
                if not ext:
                    guessed = mimetypes.guess_extension(mime_base) or ""
                    ext = guessed if re.match(r"^\.[a-z0-9]{1,8}$", guessed) else default_ext

                # Upgrade generic application/octet-stream using resolved extension so inline preview works
                if mime_base in ("", "application/octet-stream", "binary/octet-stream") and ext:
                    mime_type = _EXT_MIME_FALLBACK.get(ext.lower()) or mimetypes.guess_type(f"file{ext}")[0] or mime_type

                fname = f"wa_{media_id}{ext}"
                local_path = os.path.join(UPLOAD_DIR, fname)
                os.makedirs(UPLOAD_DIR, exist_ok=True)
                with open(local_path, "wb") as f:
                    f.write(res2.content)
                return f"/uploads/{fname}", fname, mime_type
    except Exception as e:
        logger.error(f"[Meta Media Download] Error: {e}")

    return None, None, None
