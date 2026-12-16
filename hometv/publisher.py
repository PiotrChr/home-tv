"""Single HDD publisher for completed SSD packages, supervised by Nomad."""
from __future__ import annotations

import argparse
import fcntl
import json
import os
from pathlib import Path
import signal
import subprocess
import shutil
import threading
import time

from .worker import RemoteConversionWorker, read_worker_token
from .worker_protocol import read_volume_identity


def nas_operation(client, staging_id: str, operation: str) -> dict:
    process = subprocess.run(['ssh','-F','/dev/null','-T','-o','BatchMode=yes',
        '-o','StrictHostKeyChecking=yes','-o','IdentitiesOnly=yes',
        '-o','UserKnownHostsFile='+os.environ['HOME_TV_PUBLISHER_KNOWN_HOSTS'],
        '-i',os.environ['HOME_TV_PUBLISHER_SSH_KEY'],'pchrusciel@192.168.1.221',
        '/usr/bin/python3 /home/pchrusciel/.local/share/home-tv-publisher/publication_copy.py'],
        input=json.dumps({'operation':operation,'staging_id':staging_id,
            'ssd_volume_id':client.expected_staging_volume_id,'hdd_volume_id':client.expected_volume_id}),
        capture_output=True,text=True,timeout=7200)
    if process.returncode:
        raise RuntimeError('NAS '+operation+' failed: '+process.stderr[-1000:])
    return json.loads(process.stdout)


def publish_one(client, job: dict, ssd_root: Path, *, native_nas: bool = False) -> dict:
    payload = job["payload"]
    media_id = job["media_id"]
    copied = published = 0.0
    if not job["already_ready"]:
        began = time.monotonic()
        if native_nas:
            nas_operation(client,payload['staging_id'],'copy')
        else:
            client._upload(ssd_root / ".remote-processing" / payload["staging_id"], payload["staging_id"])
        copied = time.monotonic() - began
        began = time.monotonic()
        client.request("POST", f"/api/workers/conversions/{media_id}/complete", json=payload)
        published = time.monotonic() - began
    if native_nas:
        nas_operation(client,payload['staging_id'],'cleanup')
    else:
        root=ssd_root/'.remote-processing'/payload['staging_id']
        if root.is_symlink():
            raise RuntimeError('SSD cleanup root is a link')
        if root.exists():
            shutil.rmtree(root)
    result = client.request("POST", f"/api/workers/publications/{media_id}/ack", json={
        "staging_id": payload["staging_id"], "copy_seconds": copied, "publish_seconds": published,
        "ssd_cleaned": True})
    return {**result, "media_id": media_id, "copy_seconds": copied, "publish_seconds": published}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", default=os.getenv("HOME_TV_WORKER_SERVER", "https://hometv.home"))
    parser.add_argument("--ssd-root", type=Path, default=Path(os.getenv("HOME_TV_PUBLICATION_STAGING_ROOT", "/publication-ssd")))
    parser.add_argument("--hdd-root", type=Path, default=Path(os.getenv("HOME_TV_WORKER_PUBLISH_ROOT", "/transcodes")))
    parser.add_argument("--lock-file", type=Path, default=Path("/publisher-state/publisher.lock"))
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--native-nas", action="store_true", help="Copy and clean locally on the NAS using its forced SSH helper")
    args = parser.parse_args(argv)
    args.lock_file.parent.mkdir(parents=True, exist_ok=True)
    # The fixed-node Nomad job shares this host-local lock across allocations.
    # Rolling deployment or accidental duplicate allocations cannot overlap HDD copies.
    with args.lock_file.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        token = read_worker_token("", Path(os.environ["HOME_TV_WORKER_TOKEN_FILE"]))
        if not token:
            raise RuntimeError("Publisher credential is unavailable")
        client = RemoteConversionWorker(server_url=args.server, token=token, worker_id="ssd-publisher",
            mappings=[], publish_root=args.hdd_root, scratch_root=Path("/tmp"),
            ca_file=Path(os.environ["HOME_TV_WORKER_CA_FILE"]) if os.getenv("HOME_TV_WORKER_CA_FILE") else None)
        stop = threading.Event()
        signal.signal(signal.SIGTERM, lambda *_: stop.set())
        signal.signal(signal.SIGINT, lambda *_: stop.set())
        try:
            info = client.request("GET", "/api/workers/info")
            client.expected_volume_id = info["volume_id"]
            client.expected_staging_volume_id = info.get("publication_volume_id")
            client._validate_publication_volume()
            if read_volume_identity(args.ssd_root) != info.get("publication_volume_id"):
                raise RuntimeError("SSD volume identity differs from server")
            print(json.dumps({"event": "publisher_ready", "single_writer": True}), flush=True)
            while not stop.is_set():
                job = None
                try:
                    job = client.request("POST", "/api/workers/publications/next").get("job")
                    if job:
                        print(json.dumps({"event": "published", **publish_one(client, job, args.ssd_root,native_nas=args.native_nas)}), flush=True)
                except Exception as exc:
                    # Never discard SSD packages on a copy, validation or API failure.
                    print(json.dumps({"event": "publication_retry", "error": str(exc)[:500]}), flush=True)
                    if job:
                        client.request("POST", f"/api/workers/publications/{job['media_id']}/retry", json={
                            "staging_id": job["payload"]["staging_id"], "error": str(exc)[:2000]})
                    if args.once:
                        raise
                    stop.wait(5)
                if args.once:
                    break
                if not job:
                    stop.wait(2)
        finally:
            client.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
