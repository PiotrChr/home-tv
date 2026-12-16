"""Dependency-free NAS-local copy helper. No caller-supplied filesystem paths."""
from __future__ import annotations

import fcntl
import ctypes
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import uuid

SSD = Path('/volume1/bulk/home-tv-publication-ssd')
HDD = Path('/volume3/home-tv-media/transcodes')


def sync_volume(root: Path) -> None:
    """One filesystem flush per package, before the SSD copy may be removed."""
    fd=os.open(root,os.O_RDONLY|os.O_DIRECTORY)
    try:
        libc=ctypes.CDLL(None,use_errno=True)
        if hasattr(libc,'syncfs'):
            if libc.syncfs(fd)!=0:
                raise OSError(ctypes.get_errno(),'HDD package flush failed')
        else:
            os.fsync(fd)
    finally:
        os.close(fd)


def copy_directory(fd: int, destination: Path) -> None:
    for name in sorted(os.listdir(fd)):
        child = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        try:
            mode = os.fstat(child).st_mode
            target = destination/name
            if stat.S_ISDIR(mode):
                target.mkdir(mode=0o2770)
                copy_directory(child, target)
            elif stat.S_ISREG(mode):
                with os.fdopen(os.dup(child), 'rb') as source, target.open('xb') as output:
                    shutil.copyfileobj(source, output, 1024*1024)
                target.chmod(0o660)
            else:
                raise ValueError('Only real directories and regular files are accepted')
        finally:
            os.close(child)


def operate(request: dict, ssd: Path = SSD, hdd: Path = HDD) -> dict:
    staging_id = request.get('staging_id','')
    if not re.fullmatch('[0-9a-f]{40}', staging_id):
        raise ValueError('Invalid staging identifier')
    if request.get('operation') not in ('copy','cleanup'):
        raise ValueError('Invalid operation')
    for root, key in [(ssd,'ssd_volume_id'),(hdd,'hdd_volume_id')]:
        if root.is_symlink() or (root/'.home-tv-volume').read_text().strip() != request.get(key):
            raise ValueError('Publication volume identity changed')
    source = ssd/'.remote-processing'/staging_id
    if source.is_symlink() or source.parent.is_symlink():
        raise ValueError('Staging root is a link')
    if request['operation']=='cleanup':
        # Completion moved the package and published current.json after the
        # copy flush. Persist those final metadata changes before removing SSD.
        sync_volume(hdd)
        if source.exists():
            if source.stat().st_uid != os.getuid():
                raise ValueError('Unexpected staging owner')
            shutil.rmtree(source)
        return {'cleaned':True}
    source_fd = os.open(source,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:
        parent = hdd/'.remote-processing'
        if not parent.is_dir() or parent.is_symlink():
            raise ValueError('HDD staging parent is unavailable')
        target = parent/staging_id
        # The NAS lock fences even disconnected SSH children, so these exact
        # per-lease partial directories cannot belong to a live copy.
        for stale in parent.glob('.copying-'+staging_id+'-*'):
            if stale.is_symlink() or stale.stat().st_uid!=os.getuid():
                raise ValueError('Unexpected partial-copy owner or link')
            shutil.rmtree(stale)
        if target.is_symlink():
            raise ValueError('HDD destination is a link')
        if target.exists():
            # Only a complete, atomically renamed directory can have this name.
            if json.loads((target/'package.json').read_text())['version'] != json.loads((source/'package.json').read_text())['version']:
                raise ValueError('Existing HDD staging version differs')
            sync_volume(hdd)
            return {'copied':True,'reused':True}
        temporary = parent/('.copying-'+staging_id+'-'+uuid.uuid4().hex)
        temporary.mkdir(mode=0o2770)
        try:
            # Scope UGREEN's ACL normalization to this brand-new owned directory.
            if shutil.which('ugacltool'):
                subprocess.run(['ugacltool','del_archive',str(temporary),'is_support_ACL'],check=True,capture_output=True)
                temporary.chmod(0o2770)
                subprocess.run(['setfacl','-m','d:u::rwx,d:g::rwx,d:o::---',str(temporary)],check=True,capture_output=True)
            copy_directory(source_fd,temporary)
            os.replace(temporary,target)
            sync_volume(hdd)
        except BaseException:
            shutil.rmtree(temporary,ignore_errors=True)
            raise
        return {'copied':True,'reused':False}
    finally:
        os.close(source_fd)


def main():
    # Fences writers on the NAS even if an SSH connection or Nomad allocation dies.
    lock_path = Path.home()/'.local/share/home-tv-publisher/copy.lock'
    lock_path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    with lock_path.open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        request=json.loads(sys.stdin.buffer.read(4096))
        print(json.dumps(operate(request)),flush=True)


if __name__=='__main__':
    main()
