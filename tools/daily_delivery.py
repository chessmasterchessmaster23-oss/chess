"""Verify a local chess episode, stage it in Cloudinary, and dispatch publishing."""

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import time
from uuid import uuid4

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from PIL import Image
import requests

from authorize_upload import EPISODE_ID

REPO = "chessmasterchessmaster23-oss/chess"
WORKFLOW = "chess-publishing.yml"
CHANNELS = ("tiktok", "youtube", "pinterest", "facebook", "instagram")
NON_REPEAT = {"uncertain", "submitted", "sent", "published"}


def gh(*arguments, payload=None, timeout=90):
    return subprocess.run(["gh", *arguments], input=payload, text=True, capture_output=True, timeout=timeout)


def atomic_json(path, data):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    temporary.replace(path)


def dispatch(operation, episode, run_key, **fields):
    payload = json.dumps({"operation": operation, "episode": episode, "run_key": run_key, **fields})
    result = gh("workflow", "run", WORKFLOW, "--repo", REPO, "--ref", "main", "--json", payload=payload)
    match = re.search(r"/actions/runs/(\d+)", result.stdout)
    if match:
        return int(match[1])
    return find_run(operation, run_key)


def find_run(operation, run_key):
    title = f"Chess {operation} {run_key}"
    for seconds in (0, 4, 8, 12):
        if seconds:
            time.sleep(seconds)
        result = gh("run", "list", "--repo", REPO, "--workflow", WORKFLOW,
                    "--limit", "30", "--json", "databaseId,displayTitle")
        if result.returncode == 0:
            match = next((item for item in json.loads(result.stdout) if item["displayTitle"] == title), None)
            if match:
                return int(match["databaseId"])
    raise RuntimeError("GitHub did not return a run ID. Review Actions before retrying.")


def wait_artifact(run_id, artifact, filename):
    gh("run", "watch", str(run_id), "--repo", REPO, "--interval", "5", "--exit-status", timeout=720)
    with TemporaryDirectory(prefix="chess-artifact-") as folder:
        found = gh("run", "download", str(run_id), "--repo", REPO, "--name", artifact, "--dir", folder)
        result = Path(folder) / filename
        if found.returncode or not result.is_file():
            raise RuntimeError(f"GitHub run {run_id} did not return {artifact}.")
        return json.loads(result.read_text(encoding="utf-8"))


def issue_upload(episode):
    key = rsa.generate_private_key(public_exponent=65537, key_size=4096)
    public = key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    run_id = dispatch("authorize", episode, uuid4().hex, upload_public_key=base64.b64encode(public).decode())
    print(f"Cloudinary authorization run {run_id}.", flush=True)
    issued = wait_artifact(run_id, "upload-ticket", "upload-ticket.json")
    cipher = padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None)
    return {name: json.loads(key.decrypt(base64.b64decode(issued[name], validate=True), cipher))
            for name in ("reel", "cover")}


def upload(file, ticket):
    cloud, resource = ticket["cloud"], ticket["resource"]
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", cloud) or resource not in ("video", "image"):
        raise ValueError("Invalid Cloudinary upload ticket.")
    fields = {k: ticket[k] for k in ("api_key", "overwrite", "public_id", "timestamp", "signature")}
    if time.time() - int(fields["timestamp"]) > 3300:
        raise RuntimeError("Cloudinary upload ticket expired.")
    mime = "video/mp4" if resource == "video" else "image/jpeg"
    try:
        with file.open("rb") as stream:
            response = requests.post(f"https://api.cloudinary.com/v1_1/{cloud}/{resource}/upload",
                                     data=fields, files={"file": (file.name, stream, mime)},
                                     timeout=(20, 150), allow_redirects=False)
    except requests.RequestException:
        raise RuntimeError("Cloudinary upload connection failed.") from None
    if response.status_code != 200:
        raise RuntimeError(f"Cloudinary rejected the {resource} upload with HTTP {response.status_code}.")
    data = response.json()
    if data.get("public_id") != fields["public_id"] or not data.get("secure_url"):
        raise RuntimeError("Cloudinary returned an unexpected asset.")
    return data["secure_url"]


def verified_assets(record, manifest):
    if record.get("qc_passed") is not True:
        raise ValueError("Complete episode quality control before publishing.")
    paths = [manifest.parent.joinpath(record[k]).resolve() for k in ("video", "cover")]
    if not all(p.is_relative_to(manifest.parent) and p.is_file() for p in paths):
        raise ValueError("The MP4 and cover must be in the episode folder.")
    video, cover = paths
    if video.suffix.lower() != ".mp4" or cover.suffix.lower() not in (".jpg", ".jpeg"):
        raise ValueError("Use an MP4 reel and a JPG cover.")
    probe = json.loads(subprocess.check_output(["ffprobe", "-v", "error", "-show_streams",
                                               "-show_format", "-of", "json", str(video)]))
    v = next(s for s in probe["streams"] if s["codec_type"] == "video")
    a = next(s for s in probe["streams"] if s["codec_type"] == "audio")
    if (v["width"], v["height"], v["avg_frame_rate"], v["codec_name"], a["codec_name"], a["channels"]) \
            != (1080, 1920, "30/1", "h264", "aac", 2):
        raise ValueError("Use 1080 × 1920, H.264 at 30 fps and stereo AAC.")
    if not 4 <= float(probe["format"]["duration"]) < 90 or video.stat().st_size > 95 * 1024 * 1024:
        raise ValueError("The reel's duration or size is outside the shared publication format.")
    with Image.open(cover) as image:
        if image.size != (1080, 1920) or image.format != "JPEG":
            raise ValueError("Use the 1080 × 1920 JPEG first frame.")
    title, caption = record["title"].strip(), record["caption"].strip()
    if not 1 <= len(title) <= 100 or not 1 <= len(caption) <= 460:
        raise ValueError("Title and caption exceed the shared format.")
    return video, cover


def file_hash(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def finish_dispatch(state, state_file):
    running = state["dispatch"]
    run_id = running.get("id") or find_run("publish", running["key"])
    running["id"] = run_id
    atomic_json(state_file, state)
    results = wait_artifact(run_id, "publish-result", "publish-result.json")
    if results["episode"] != state["episode"]:
        raise RuntimeError("The publishing result belongs to a different episode.")
    for channel in running["targets"]:
        outcome = results["channels"].get(channel, {"status": "uncertain", "reason": "No result reported"})
        state["channels"][channel] = {"run": run_id, **outcome}
    del state["dispatch"]
    atomic_json(state_file, state)
    return state["channels"]


def publish(manifest, targets):
    manifest = manifest.resolve()
    record = json.loads(manifest.read_text(encoding="utf-8"))
    episode = record["episode"]
    if not re.fullmatch(EPISODE_ID, episode):
        raise ValueError("Use a dated lowercase episode slug.")
    video, cover = verified_assets(record, manifest)
    working = manifest.parent
    state_file, lock = working / "delivery.json", working / ".delivery.lock"
    fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    os.close(fd)
    try:
        hashes_by_file = {name: file_hash(path) for name, path in (("reel", video), ("cover", cover))}
        state = (json.loads(state_file.read_text(encoding="utf-8")) if state_file.exists()
                 else {"episode": episode, "hashes": hashes_by_file, "urls": {}, "channels": {}})
        if state["episode"] != episode or state["hashes"] != hashes_by_file:
            raise RuntimeError("Delivery already started for a different version of this episode.")
        if not state_file.exists():
            atomic_json(state_file, state)
        if "dispatch" in state:
            return finish_dispatch(state, state_file)
        wanted = [service for service in targets if state["channels"].get(service, {}).get("status") not in NON_REPEAT]
        if not wanted:
            return state["channels"]
        if len(state["urls"]) < 2:
            tickets = issue_upload(episode)
            for name, file in (("reel", video), ("cover", cover)):
                if name not in state["urls"]:
                    expected = f"chess-daily/{episode}/{name}"
                    if tickets[name].get("public_id") != expected:
                        raise RuntimeError("The upload ticket belongs to a different episode.")
                    state["urls"][name] = upload(file, tickets[name])
                    atomic_json(state_file, state)
        media = {"video": state["urls"]["reel"], "cover": state["urls"]["cover"],
                 "title": record["title"], "caption": record["caption"], "targets": wanted}
        run_key = uuid4().hex
        state["dispatch"] = {"key": run_key, "targets": wanted}
        atomic_json(state_file, state)
        state["dispatch"]["id"] = dispatch("publish", episode, run_key, media=json.dumps(media, ensure_ascii=False))
        return finish_dispatch(state, state_file)
    finally:
        lock.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser()
    command = parser.add_subparsers(dest="action", required=True)
    post = command.add_parser("publish")
    post.add_argument("manifest", type=Path)
    post.add_argument("--targets", nargs="+", choices=CHANNELS, default=list(CHANNELS))
    check = command.add_parser("check-upload")
    check.add_argument("episode")
    args = parser.parse_args()
    try:
        if args.action == "check-upload":
            tickets = issue_upload(args.episode)
            if {ticket["resource"] for ticket in tickets.values()} != {"image", "video"}:
                raise RuntimeError("The upload tickets contain unexpected resource types.")
            print("The workstation decrypted both scoped upload tickets.")
        else:
            results = publish(args.manifest, tuple(dict.fromkeys(args.targets)))
            print(json.dumps(results, indent=2), flush=True)
    except (OSError, RuntimeError, ValueError, KeyError, subprocess.TimeoutExpired) as error:
        raise SystemExit(str(error)) from None


if __name__ == "__main__":
    main()
