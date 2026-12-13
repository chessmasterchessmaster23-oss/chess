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


def request_json(url, *, token=None, data=None, authorization=None):
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    elif authorization:
        headers["Authorization"] = authorization
    if data is not None:
        data = json.dumps(data).encode("utf-8")
        headers["Content-Type"] = "application/json"
    try:
        with urlopen(Request(url, headers=headers, data=data), timeout=35) as response:
            return json.load(response)
    except HTTPError as error:
        raise RuntimeError(f"HTTP {error.code}") from None
    except (URLError, TimeoutError, ValueError):
        raise RuntimeError("Connection or response error") from None


def graphql(query, token):
    result = request_json(BUFFER, token=token, data={"query": query})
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
    return value.hostname, unquote(value.username), unquote(value.password)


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
        query = "{ channels(input: { organizationId: " + json.dumps(organization["id"]) + " }) { service isQueuePaused } }"
        channels.extend(graphql(query, token).get("channels") or [])
    counts = {
        service: {
            "channel_count": sum(str(row["service"]).lower() == service for row in channels),
            "active_queue_count": sum(str(row["service"]).lower() == service and not row["isQueuePaused"]
                                      for row in channels),
        }
        for service in ("tiktok", "youtube", "pinterest")
    }
    return {"authenticated": True, "account_matches": email_matches, "channels": counts}


def check_meta():
    token = os.environ.get("META_PAGE_ACCESS_TOKEN", "").strip()
    if not token:
        return {"status": "missing", "secret": "META_PAGE_ACCESS_TOKEN"}
    page = request_json(f"{GRAPH}/me?{urlencode({'fields': 'id,instagram_business_account{id}'})}",
                        token=token)
    return {"page_authenticated": bool(page.get("id")),
            "professional_instagram_linked": bool((page.get("instagram_business_account") or {}).get("id"))}


def main():
    checks = {"buffer": check_buffer, "cloudinary": check_cloudinary, "meta": check_meta}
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
    if any(report[key].get("status") in ("failed", "missing") for key in ("buffer", "cloudinary")):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
