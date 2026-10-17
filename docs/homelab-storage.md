# Homelab storage and mount contract

The server runs on pcnode2. The `nas-server` repository owns NFS, Samba,
pcnode2 CIFS mounts, Nomad host volumes, and boot ordering. Home TV uses stable
container paths, so changing a physical storage pool does not require changing
application code, catalog paths, worker maps, or the live job's private settings.

## Volume 3 migration

Cutover completed on 17 October 2026. The server and all three workers serve
the following layout, persisted in `nas-server/ansible/host_vars/pcnode1.yml`:

| Data | Storage target | pcnode1 path | pcnode2 path | Server path |
| --- | --- | --- | --- | --- |
| Dedicated Movies | NAS Volume 3 `/volume3/home-tv-media/Movies` | `/fast/Movies` | `/mnt/home-tv-fast/Movies` | `/data/movies` |
| Published transcodes | NAS Volume 3 `/volume3/home-tv-media/transcodes` | `/bulk/home-tv/transcodes` | `/mnt/home-tv-bulk1/home-tv/transcodes` | `/transcodes` |
| Downloads | NAS Volume 1, 4 TB NVMe `/volume1/bulk/downloads` | `/bulk/downloads` | `/mnt/home-tv-bulk1/downloads` | `/downloads` |
| SQLite and application state | pcnode2 local disk | — | `/var/lib/home-tv` | `/data` |

pcnode1 exports the existing dedicated `home-tv-fast` and `home-tv-bulk1` SMB
shares. pcnode2 keeps the same share names, credentials and filename mapping.
Nomad on pcnode1 must require `/fast/Movies` and `/bulk/home-tv` before startup;
pcnode2 must require both CIFS mounts. A mount cutover requires draining all
three workers and briefly stopping the server so containers and CIFS clients
reopen the new mounts. Restarting the Nomad agents is unnecessary.

Keep SQLite local, including its WAL and locking files. A backup of a live
database must use the SQLite backup API. Never overwrite pcnode2 state with
the old `/fast/home-tv` snapshot on pcnode1.

The Movies copy passed full SHA-256 verification. The initial transcode copy
passed a complete inventory/metadata comparison and SHA-256 checks covering
53.51% of files and 52.56% of bytes, following the approved approximate 50%
sampling policy. Any new verification error expands checksums to 100%.
Final sync transferred zero regular files. The redundant bulk checksum repeat
was stopped; no additional bulk verification is running. Post-cutover reads
covered all 4,830 ready catalog packages' sources and current/package/master
controls, deeper playlist/edge reads for 20 distributed packages, and successful
three-second audio/video decodes for Movies and Downloads. Seven destination
permission denials were fixed individually with an audit, matching content
hashes and preserved modification times; all seven targeted retries passed.
Catalog counts and all 4,832 ready conversion jobs were retained. HTTP health
was unavailable for 87.38 seconds, and both Nomad agents kept running.

Neither a healthy HTTP endpoint nor a successful file listing alone proves
media is readable. For future changes, use a dry-run delta first and copy only
changed media: this NAS can change file ctime during a full-tree rsync even
when no media bytes are transferred. Do not repeat bulk checksums solely for
that known metadata-only operation.

Original Movies on pcnode1 NVMe and original transcodes on NAS Volume 2 remain
rollback copies. Do not remove them as part of the mount cutover, trigger a
blanket rescan, or change catalog paths to reflect physical pool names.
