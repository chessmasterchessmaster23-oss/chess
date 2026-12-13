"""Publish one verified chess episode via Buffer and Meta Graph."""

import json
import os
from pathlib import Path
import re
import time
from urllib.parse import urlencode, urlsplit

from authorize_upload import EPISODE_ID
from check_connections import GRAPH, cloudinary_credentials, graphql, request_json

BUFFER_PLATFORMS = {"tiktok", "youtube", "pinterest"}
PLATFORMS = ("tiktok", "youtube", "pinterest", "facebook", "instagram")
REPORT = Path("publish-result.json")
DISCLOSURE = "AI-generated fantasy chess scene."


def check_media(episode, media):
    if not re.fullmatch(EPISODE_ID, episode):
        raise ValueError("Invalid dated episode slug")
    targets = media["targets"]
    if not targets or len(set(targets)) != len(targets) or not set(targets) <= set(PLATFORMS):
        raise ValueError("Invalid channel selection")
    cloud, _, _ = cloudinary_credentials()
    for key, kind, basename in (("video", "video", "reel.mp4"), ("cover", "image", "cover.jpg")):
        url = urlsplit(media[key])
        path = rf"/{re.escape(cloud)}/{kind}/upload/v\d+/chess-daily/{re.escape(episode)}/{re.escape(basename)}"
        if (url.scheme != "https" or url.netloc != "res.cloudinary.com" or url.query
                or url.fragment or not re.fullmatch(path, url.path)):
            raise ValueError(f"Unexpected Cloudinary {key} URL")
    title = media["title"].strip()
    caption = media["caption"].strip()
    if not title or len(title) > 100 or not caption or len(caption) > 460:
        raise ValueError("Provide a title under 101 characters and a caption under 461 characters")
    media["title"], media["caption"] = title, caption + "\n\n" + DISCLOSURE


def buffer_destinations(token):
    account = graphql("{ account { email organizations { id } } }", token)["account"]
    expected = os.environ.get("CHESS_ACCOUNT_EMAIL", "").strip().casefold()
    if not expected or (account.get("email") or "").strip().casefold() != expected:
        raise RuntimeError("The Buffer account did not match the chess account")
    results = {service: [] for service in BUFFER_PLATFORMS}
    for organization in account["organizations"]:
        org = organization["id"]
        query = "{ channels(input:{organizationId:" + json.dumps(org) + "}){ id service isQueuePaused } }"
        for channel in graphql(query, token)["channels"]:
            service = channel["service"].lower()
            if service in results and not channel["isQueuePaused"]:
                results[service].append((org, channel["id"]))
    return results


def buffer_asset(token, org, media):
    video = request_json("https://uploads.buffer.com/uploads/url", token=token,
                         headers={"Prefer": "wait=30"},
                         data={"url": media["video"],
                               "metadata": {"name": "reel.mp4", "organizationId": org}})
    asset_id = video.get("id")
    if not re.fullmatch(r"[0-9a-f]{24}", asset_id or "", re.I):
        raise RuntimeError("Buffer did not return a valid uploaded asset")
    query = ("{ assets(input:{organizationId:" + json.dumps(org) + ",ids:[" + json.dumps(asset_id)
             + "]}){ edges { node { id status type } } } }")
    for seconds in (5, 10, 20, 40):
        if video.get("status") == "ready":
            return asset_id
        if video.get("status") == "failed":
            raise RuntimeError("Buffer could not process the reel")
        time.sleep(seconds)
        assets = graphql(query, token)["assets"]["edges"]
        video = assets[0]["node"] if assets else {}
    if video.get("status") != "ready":
        raise RuntimeError("Buffer has not finished processing the reel")
    return asset_id


def pinterest_board(token, channel):
    query = ("{ channel(input:{id:" + json.dumps(channel) + "})"
             "{ metadata { ... on PinterestMetadata { boards { serviceId name } } } } }")
    boards = graphql(query, token)["channel"]["metadata"]["boards"] or []
    configured = os.environ.get("PINTEREST_BOARD_ID", "").strip()
    if configured:
        choices = [row for row in boards if row["serviceId"] == configured]
    elif len(boards) == 1:
        choices = boards
    else:
        choices = [row for row in boards if "chess" in row["name"].casefold()
                   or "satranç" in row["name"].casefold()]
    if len(choices) != 1:
        raise RuntimeError("Pinterest needs one chess board or a PINTEREST_BOARD_ID setting")
    return choices[0]["serviceId"]


def send_buffer(platform, media, token, channel, asset, pending):
    video = {"id": asset}
    if platform in ("tiktok", "pinterest"):
        video["metadata"] = {"thumbnailOffset": 50}
    if platform == "youtube":
        details = {"title": media["title"], "categoryId": "24", "type": "short",
                   "madeForKids": False, "isAiGenerated": True}
    elif platform == "pinterest":
        details = {"title": media["title"], "boardServiceId": pinterest_board(token, channel)}
    else:
        details = {"isAiGenerated": True}
    fields = {
        "channelId": channel, "text": media["caption"], "mode": "shareNow",
        "schedulingType": "automatic", "needsApproval": False, "aiAssisted": True,
        "assets": [{"video": video}], "metadata": {platform: details},
    }
    query = ("mutation Post($post: CreatePostInput!) { createPost(input:$post) { "
             "... on PostActionSuccess { post { id status } } ... on MutationError { message } } }")
    pending()
    result = graphql(query, token, {"post": fields})["createPost"]
    if not result.get("post"):
        return {"status": "rejected", "reason": "Buffer did not accept this post"}
    post = result["post"]
    state = str(post["status"]).lower()
    return {"status": "sent" if state == "sent" else "submitted",
            "provider_status": state, "id": post["id"]}


def meta_request(token, path, *, query=None, form=None):
    url = f"{GRAPH}/{path}"
    if query:
        url += "?" + urlencode(query)
    return request_json(url, token=token, form=form)


def instagram_reel(token, ig_id, media, pending):
    if not ig_id:
        raise RuntimeError("The Facebook Page has no connected professional Instagram account")
    result = meta_request(token, f"{ig_id}/media",
                          form={"media_type": "REELS", "share_to_feed": "true",
                                "video_url": media["video"], "cover_url": media["cover"],
                                "caption": media["caption"]})
    container = result["id"]
    for _ in range(25):
        status = meta_request(token, container, query={"fields": "status_code"}).get("status_code")
        if status == "FINISHED":
            pending()
            published = meta_request(token, f"{ig_id}/media_publish",
                                     form={"creation_id": container})
            return {"status": "published", "id": published["id"]}
        if status in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Instagram container processing ended with {status}")
        time.sleep(5)
    raise RuntimeError("Instagram did not finish processing the reel")


def facebook_reel(token, page_id, media, pending):
    edge = f"{page_id}/video_reels"
    initial = meta_request(token, edge, form={"upload_phase": "start"})
    video_id = initial["video_id"]
    upload = urlsplit(initial["upload_url"])
    if upload.scheme != "https" or upload.netloc != "rupload.facebook.com":
        raise RuntimeError("Meta returned an unexpected video upload endpoint")
    sent = request_json(upload.geturl(), authorization=f"OAuth {token}", method="POST",
                        headers={"file_url": media["video"]})
    if not sent.get("success"):
        raise RuntimeError("Facebook did not accept the video file")
    pending()
    result = meta_request(token, edge, form={"upload_phase": "finish", "video_id": video_id,
                                          "video_state": "PUBLISHED", "title": media["title"],
                                          "description": media["caption"]})
    return {"status": "submitted" if result.get("success") else "rejected", "id": video_id}


def main():
    episode = os.environ["CHESS_EPISODE"]
    media = json.loads(os.environ["CHESS_MEDIA"])
    results = {}

    def write_report():
        temporary = REPORT.with_suffix(".tmp")
        temporary.write_text(json.dumps({"episode": episode, "channels": results}, indent=2) + "\n",
                             encoding="utf-8")
        temporary.replace(REPORT)

    try:
        check_media(episode, media)
    except (RuntimeError, ValueError, KeyError) as error:
        for platform in media.get("targets", []):
            if platform in PLATFORMS:
                results[platform] = {"status": "blocked", "reason": str(error)}
        write_report()
        return

    buffer_token = os.environ.get("BUFFER_API_KEY", "").strip()
    meta_token = os.environ.get("META_PAGE_ACCESS_TOKEN", "").strip()
    selected = set(media["targets"])
    destinations, page, buffer_error, meta_error = {}, {}, "", ""
    assets = {}
    if selected & BUFFER_PLATFORMS:
        try:
            destinations = buffer_destinations(buffer_token)
        except (RuntimeError, TypeError, KeyError) as error:
            buffer_error = str(error)
    if selected - BUFFER_PLATFORMS and meta_token:
        try:
            page = meta_request(meta_token, "me", query={"fields": "id,instagram_business_account{id}"})
        except RuntimeError as error:
            meta_error = str(error)

    for platform in PLATFORMS:
        if platform not in selected:
            continue

        def pending():
            results[platform] = {"status": "uncertain", "reason": "Publication submitted; provider result pending"}
            write_report()

        try:
            if platform in BUFFER_PLATFORMS:
                if buffer_error:
                    raise RuntimeError(buffer_error)
                choices = destinations.get(platform) or []
                if len(choices) != 1:
                    raise RuntimeError(f"Expected exactly one active Buffer {platform} channel")
                org, channel = choices[0]
                if org not in assets:
                    assets[org] = buffer_asset(buffer_token, org, media)
                result = send_buffer(platform, media, buffer_token, channel, assets[org], pending)
            else:
                if not page.get("id"):
                    raise RuntimeError(meta_error or "META_PAGE_ACCESS_TOKEN is missing or unusable")
                if platform == "facebook":
                    result = facebook_reel(meta_token, page["id"], media, pending)
                else:
                    ig_id = (page.get("instagram_business_account") or {}).get("id")
                    result = instagram_reel(meta_token, ig_id, media, pending)
            results[platform] = result
        except (RuntimeError, KeyError, TypeError) as error:
            status = "uncertain" if results.get(platform, {}).get("status") == "uncertain" else "blocked"
            results[platform] = {"status": status, "reason": str(error)}
        print(f"{platform}: {results[platform]['status']}", flush=True)
        write_report()


if __name__ == "__main__":
    if os.environ.get("GITHUB_RUN_ATTEMPT", "1") != "1":
        raise SystemExit("Review delivery results before dispatching a channel retry.")
    main()
