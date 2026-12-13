"""Create a narrowly scoped Cloudinary upload ticket for the workstation."""

import base64
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import time

from check_connections import cloudinary_credentials

EPISODE_ID = r"\d{4}-\d{2}-\d{2}-[a-z0-9][a-z0-9-]{0,53}"


def main():
    episode = os.environ["CHESS_EPISODE"]
    if not re.fullmatch(EPISODE_ID, episode):
        raise SystemExit("Use a dated lowercase episode slug.")
    try:
        public_pem = base64.b64decode(os.environ["CHESS_UPLOAD_PUBLIC_KEY"], validate=True)
        if not public_pem.startswith(b"-----BEGIN PUBLIC KEY-----\n") or len(public_pem) > 1100:
            raise ValueError
        cloud_name, api_key, secret = cloudinary_credentials()
    except ValueError:
        raise SystemExit("Invalid upload encryption public key.") from None
    except RuntimeError as error:
        raise SystemExit(str(error)) from None

    timestamp = str(int(time.time()))
    encrypted = {}
    with TemporaryDirectory(prefix="chess-upload-") as directory:
        key = Path(directory) / "public.pem"
        key.write_bytes(public_pem)
        for name, resource in (("reel", "video"), ("cover", "image")):
            fields = {
                "overwrite": "false",
                "public_id": f"chess-daily/{episode}/{name}",
                "timestamp": timestamp,
            }
            payload = "&".join(f"{k}={fields[k]}" for k in sorted(fields))
            signature = hashlib.sha256((payload + secret).encode("utf-8")).hexdigest()
            ticket = json.dumps({"cloud": cloud_name, "resource": resource, "api_key": api_key,
                                 "signature": signature, **fields}, separators=(",", ":")).encode()
            process = subprocess.run([
                "openssl", "pkeyutl", "-encrypt", "-pubin", "-inkey", str(key),
                "-pkeyopt", "rsa_padding_mode:oaep", "-pkeyopt", "rsa_oaep_md:sha256",
                "-pkeyopt", "rsa_mgf1_md:sha256",
            ], input=ticket, capture_output=True, timeout=15)
            if process.returncode != 0:
                raise SystemExit("Upload ticket could not be encrypted.")
            encrypted[name] = base64.b64encode(process.stdout).decode("ascii")
    Path("upload-ticket.json").write_text(json.dumps(encrypted) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
