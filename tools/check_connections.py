"""Check the configured publishing services without uploading or publishing anything."""

import base64
import json
import os
import re
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlencode, urlsplit
from urllib.request import Request, urlopen

BUFFER = "https://api.buffer.com"
GRAPH = "https://graph.facebook.com/v27.0"


def request_json(url, *, token=None, data=None, form=None, authorization=None, headers=None, method=None):
    headers = {"Accept": "application/json", **(headers or {})}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    elif authorization:
        headers["Authorization"] = authorization
    if data is not None:
        data = json.dumps(data).encode("utf-8")
        headers["Content-Type"] = "application/json"
    elif form is not None:
        data = urlencode(form).encode("utf-8")
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    try:
        with urlopen(Request(url, headers=headers, data=data, method=method), timeout=45) as response:
            return json.load(response)
    except HTTPError as error:
        raise RuntimeError(f"HTTP {error.code}") from None
    except (URLError, TimeoutError, ValueError):
        raise RuntimeError("Connection or response error") from None


def graphql(query, token, variables=None):
    payload = {"query": query}
    if variables is not None:
        payload["variables"] = variables
    result = request_json(BUFFER, token=token, data=payload)
    if result.get("errors") or not isinstance(result.get("data"), dict):
        raise RuntimeError("Buffer rejected the GraphQL query or its scope")
    return result["data"]


def cloudinary_credentials():
    entry = os.environ.get("CLOUDINARY_URL", "").strip()
    if not entry:
        raise KeyError("CLOUDINARY_URL")
    entry = re.sub(r"^(?:export\s+)?CLOUDINARY_URL\s*=\s*", "", entry).strip()
    entry = entry.strip("\"`'").strip()
    try:
        value = urlsplit(entry)
    except ValueError:
        raise RuntimeError("CLOUDINARY_URL has an invalid Cloudinary credential structure") from None
    if (value.scheme != "cloudinary" or not value.username or not value.password
            or not re.fullmatch(r"[a-zA-Z0-9_-]+", value.hostname or "")):
        raise RuntimeError("CLOUDINARY_URL has an invalid Cloudinary credential structure")
    key, secret = unquote(value.username), unquote(value.password)
    if any(re.search(r"[<>*]|your[_ -]?api|placeholder", field, re.I) for field in (key, secret)):
        raise RuntimeError("CLOUDINARY_URL contains a placeholder or masked value from the Cloudinary panel")
    if not re.fullmatch(r"\d{8,30}", key):
        raise RuntimeError("CLOUDINARY_URL does not contain the numeric API Key before the colon")
    return value.hostname, key, secret


def check_cloudinary():
    cloud, key, secret = cloudinary_credentials()
    encoded = base64.b64encode(f"{key}:{secret}".encode()).decode()
    result = request_json(f"https://api.cloudinary.com/v1_1/{cloud}/ping",
                          authorization=f"Basic {encoded}")
    if result.get("status") != "ok":
        raise RuntimeError("Cloudinary ping did not confirm access")
    return {"authenticated": True}


def check_buffer():
    token = os.environ["BUFFER_API_KEY"].strip()
    account = graphql("{ account { email organizations { id } } }", token).get("account")
    if not account:
        raise RuntimeError("Buffer did not return the authenticated account")
    expected = os.environ.get("CHESS_ACCOUNT_EMAIL", "").strip().casefold()
    email_matches = account.get("email", "").strip().casefold() == expected if expected else None
    if email_matches is False:
        raise RuntimeError("Buffer account does not match the configured email")
    channels = []
    for organization in account["organizations"]:
        if not re.fullmatch(r"[a-fA-F0-9]{24}", organization["id"]):
            raise RuntimeError("Buffer returned an unexpected organization identifier")
        query = "{ channels(input: { organizationId: " + json.dumps(organization["id"]) + " }) { id service isQueuePaused } }"
        channels.extend(graphql(query, token).get("channels") or [])
    counts = {
        service: {
            "channel_count": sum(str(row["service"]).lower() == service for row in channels),
            "active_queue_count": sum(str(row["service"]).lower() == service and not row["isQueuePaused"]
                                      for row in channels),
        }
        for service in ("tiktok", "youtube", "pinterest")
    }
    pinterest = [row for row in channels if str(row["service"]).lower() == "pinterest"]
    if len(pinterest) == 1:
        query = ("{ channel(input:{id:" + json.dumps(pinterest[0]["id"]) + "}) "
                 "{ metadata { ... on PinterestMetadata { boards { serviceId name } } } } }")
        try:
            boards = graphql(query, token)["channel"]["metadata"]["boards"] or []
            counts["pinterest"]["board_count"] = len(boards)
            counts["pinterest"]["chess_board_count"] = sum(
                "chess" in row["name"].casefold() or "satranç" in row["name"].casefold()
                for row in boards
            )
        except (RuntimeError, TypeError, KeyError):
            counts["pinterest"]["board_status"] = "unverified"
    return {"authenticated": True, "account_matches": email_matches, "channels": counts}


def check_meta():
    token = os.environ.get("META_PAGE_ACCESS_TOKEN", "").strip()
    if not token:
        return {"status": "missing", "secret": "META_PAGE_ACCESS_TOKEN"}
    page = request_json(f"{GRAPH}/me?{urlencode({'fields': 'id,instagram_business_account{id}'})}",
                        token=token)
    instagram_id = (page.get("instagram_business_account") or {}).get("id")
    report = {"page_authenticated": bool(page.get("id")),
              "professional_instagram_linked": bool(instagram_id)}
    if instagram_id and re.fullmatch(r"\d+", str(instagram_id)):
        try:
            quota = request_json(f"{GRAPH}/{instagram_id}/content_publishing_limit", token=token)
            report["instagram_publishing_limit_readable"] = isinstance(quota.get("data"), list)
        except RuntimeError as error:
            report["instagram_publishing_limit_readable"] = False
            report["instagram_publishing_limit_status"] = str(error)
    return report


def main():
    checks = {"buffer": check_buffer, "cloudinary": check_cloudinary, "meta": check_meta}
    meta_only = os.environ.get("CHESS_CHECK_PROVIDER") == "meta"
    if meta_only:
        checks = {"meta": check_meta}
    report = {}
    for name, check in checks.items():
        try:
            report[name] = check()
        except KeyError as error:
            report[name] = {"status": "missing", "secret": error.args[0]}
        except RuntimeError as error:
            report[name] = {"status": "failed", "reason": str(error)}
    print(json.dumps(report, indent=2), flush=True)
    if "GITHUB_STEP_SUMMARY" in os.environ:
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
            summary.write("## Publishing connection check\n\n" + f"\x60\x60\x60json\n{json.dumps(report, indent=2)}\n\x60\x60\x60\n")
    if meta_only:
        meta = report["meta"]
        if not (meta.get("page_authenticated") and meta.get("professional_instagram_linked")):
            raise SystemExit(1)
    elif any(report[key].get("status") in ("failed", "missing") for key in ("buffer", "cloudinary")):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
