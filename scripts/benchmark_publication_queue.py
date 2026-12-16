#!/usr/bin/env python3
"""Compare complete direct/queued publication using isolated, hidden test records.

Run on pcnode2 with the installed worker Python and its pinned PYTHONPATH. The
source must be below the explicitly owned benchmark directory. Negative media
IDs leave catalogue sequences untouched; original library records are unchanged.
The actual production Nomad publisher drains the SSD case. Ready means the
server has validated the HDD package and atomically published its manifest.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone, timedelta
import hashlib
import json
import os
from pathlib import Path
import secrets
import sqlite3
import threading
import time

from hometv.conversion_jobs import lease_token_hash
from hometv.worker import RemoteConversionWorker
from hometv.worker_protocol import read_volume_identity
from hometv.transcode import HlsManager
import subprocess


def connect():
    conn = sqlite3.connect('/var/lib/home-tv/home-tv.sqlite', timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys=ON')
    return conn


def credential():
    # Use an already scoped application credential, never copy it into a report,
    # command line or persistent benchmark configuration.
    for entry in Path('/proc').glob('[0-9]*'):
        try:
            raw = (entry/'cmdline').read_bytes()
            if b'hometv.worker' not in raw:
                continue
            env = dict(item.split(b'=',1) for item in (entry/'environ').read_bytes().split(b'\0') if b'=' in item)
            if env.get(b'HOME_TV_WORKER_ID') in (b'pcnode2', b'pcnode2-cpu'):
                return Path(os.fsdecode(env[b'HOME_TV_WORKER_TOKEN_FILE'])).read_text().strip()
        except (OSError, KeyError):
            pass
    raise RuntimeError('No readable, scoped pcnode2 worker credential')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode', choices=['direct','ssd'], required=True)
    parser.add_argument('--run', type=int, required=True)
    parser.add_argument('--source-name', default='source.mp4')
    parser.add_argument('--encoder', choices=['cpu','nvenc'], default='nvenc')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--source-sha256')
    args = parser.parse_args()
    root = Path('/mnt/home-tv-bulk1/home-tv/transcodes/.storage-queue-benchmark-20261115')
    assert '/' not in args.source_name and (root/'BENCHMARK_OWNER.json').is_file()
    source = root/args.source_name
    canonical = '/transcodes/'+root.name+'/'+args.source_name
    media_id = -900100000-args.run
    worker_id = 'storage-benchmark'
    ssd = Path('/mnt/home-tv-bulk1/home-tv-publication-ssd')
    hdd = root.parent
    args.output.mkdir(parents=True,exist_ok=True)
    result_path = args.output/f'{args.run:02d}-{args.mode}.json'
    assert not result_path.exists()
    if args.encoder=='nvenc':
        with connect() as conn:
            assert conn.execute("SELECT 1 FROM conversion_worker_drains WHERE worker_id='pcnode2'").fetchone(), 'Reserve T1000 only after normal jobs drain'
            assert not conn.execute("SELECT 1 FROM playback_conversion_jobs WHERE status='running' AND worker_id='pcnode2'").fetchone(), 'Existing T1000 conversions must finish first'
    client = RemoteConversionWorker(server_url='https://hometv.home', token=credential(), worker_id=worker_id,
        mappings=[('/transcodes', hdd)], publish_root=hdd,
        scratch_root=args.output/'scratch', staging_root=ssd,
        video_encoder=args.encoder, hardware_decode='auto' if args.encoder=='nvenc' else 'cpu',
        ffmpeg_threads=4, nvenc_preset='p4', nvenc_cq=20,
        ca_file=Path('/home/pchrusciel/.config/home-tv/home-ca.crt'))
    client.preflight()
    staging_id = secrets.token_hex(20)
    lease = secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc).isoformat()
    started_wall = time.time()
    start = time.monotonic()
    report = {'run':args.run,'mode':args.mode,'media_id':media_id,'source':canonical,
        'source_bytes':source.stat().st_size,'source_sha256':args.source_sha256 or hashlib.sha256(source.read_bytes()).hexdigest(),
        'started_at':now,'encoder':client.video_encoder,'hardware_decode':client.hardware_decode,'threads':4,
        'ffmpeg_version':client.ffmpeg_version,
        'scratch':'local SSD','staging_id':staging_id}
    # Hashing is source verification, outside conversion timing.
    started_wall = time.time()
    start = time.monotonic()
    with connect() as conn:
        original = dict(conn.execute('SELECT * FROM media WHERE id=5827').fetchone())
        original.update(id=media_id,path=canonical,title='Temporary storage benchmark',sort_title='temporary storage benchmark',
            duplicate_of_id=5827,source='storage-benchmark',hls_status='pending',hls_version=None,
            hls_error=None,art_path=None,processing_plan=None,added_at=now,updated_at=now,last_seen_at=now)
        conn.execute('INSERT INTO media ('+','.join(original)+') VALUES ('+','.join('?' for _ in original)+')',list(original.values()))
        conn.execute('''INSERT INTO playback_conversion_jobs
            (media_id,status,priority,source,worker_kind,worker_id,lease_token_hash,lease_expires_at,
            staging_id,attempts,created_at,updated_at,started_at) VALUES (?,'running',999,'storage-benchmark','remote',?,?,?,?,1,?,?,?)''',
            (media_id,worker_id,lease_token_hash(lease),(datetime.now(timezone.utc)+timedelta(hours=2)).isoformat(),staging_id,now,now,now))
        if args.mode=='ssd':
            conn.execute('INSERT INTO publication_reservations VALUES (?,?,?)',(media_id,staging_id,64*1024**3))
    probe = json.loads(original['media_probe']) if args.encoder=='nvenc' and args.source_name.startswith('source') else None
    job = {'media_id':media_id,'source_path':canonical,'title':'Storage benchmark',
        'source_identity':{'size':source.stat().st_size,'mtime_ns':source.stat().st_mtime_ns},
        'lease_token':lease,'staging_id':staging_id,'heartbeat_seconds':5,'subtitle_sources':[],
        'publication_mode':args.mode,'probe':probe,'hls':{'generate_art':True,'x264_preset':'veryfast','x264_crf':20}}
    upload = client._upload
    request = client.request
    stop = threading.Event()
    gpu_samples=[]
    commands=[]
    original_ffmpeg=HlsManager._run_ffmpeg
    def timed_ffmpeg(manager,mid,command,log_path,**kwargs):
        began=time.monotonic()
        try:
            return original_ffmpeg(manager,mid,command,log_path,**kwargs)
        finally:
            commands.append({'command':command,'seconds':time.monotonic()-began,'stage':log_path.stem})
    HlsManager._run_ffmpeg=timed_ffmpeg

    def timed_upload(package, stage, **kwargs):
        report['conversion_seconds'] = time.monotonic()-start
        report['output_bytes'] = sum(p.stat().st_size for p in package.rglob('*') if p.is_file())
        report['output_files'] = sum(p.is_file() for p in package.rglob('*'))
        playlist = (package/'video/source/index.m3u8').read_text()
        lengths = [float(line.split(':',1)[1].rstrip(',')) for line in playlist.splitlines() if line.startswith('#EXTINF:')]
        report['video_duration_seconds'] = sum(lengths)
        report['video_segments'] = len(lengths)
        report['maximum_segment_seconds'] = max(lengths)
        report['video_action'] = json.loads((package/'plan.json').read_text())['hls']['video']['action']
        began = time.monotonic()
        result = upload(package,stage,**kwargs)
        report['upload_seconds'] = time.monotonic()-began
        return result

    def timed_request(method, path, **kwargs):
        began = time.monotonic()
        result = request(method,path,**kwargs)
        if path.endswith('/stage') or path.endswith('/complete'):
            report['handoff_or_publish_api_seconds'] = time.monotonic()-began
        return result

    def progress():
        last_report=0
        while not stop.wait(5):
            if args.encoder=='nvenc':
                row={'at':time.time(),'other_nvenc':[]}
                for entry in Path('/proc').glob('[0-9]*'):
                    try:
                        cmd=(entry/'cmdline').read_bytes()
                        if b'h264_nvenc' in cmd and (entry/'comm').read_text().strip()=='ffmpeg':
                            ppid=int((entry/'stat').read_text().split(') ',1)[1].split()[1])
                            if ppid!=os.getpid():row['other_nvenc'].append(int(entry.name))
                    except OSError:pass
                gpu=subprocess.run(['nvidia-smi','--query-gpu=utilization.encoder,utilization.decoder,clocks.current.graphics,temperature.gpu','--format=csv,noheader,nounits'],capture_output=True,text=True)
                row['gpu']=gpu.stdout.strip();gpu_samples.append(row)
            if time.monotonic()-last_report<30:continue
            last_report=time.monotonic()
            with connect() as conn:
                row = conn.execute('SELECT status,progress FROM playback_conversion_jobs WHERE media_id=?',(media_id,)).fetchone()
                print(json.dumps({'event':'progress','run':args.run,'elapsed':time.monotonic()-start,'job':dict(row) if row else None}),flush=True)

    client._upload=timed_upload
    client.request=timed_request
    monitor=threading.Thread(target=progress,daemon=True);monitor.start()
    try:
        client.process(job)
        report['encoder_slot_released_seconds']=time.monotonic()-start
        while time.monotonic()-start<14400:
            with connect() as conn:
                row = dict(conn.execute('SELECT status,completed_at,error FROM playback_conversion_jobs WHERE media_id=?',(media_id,)).fetchone())
                receipt=conn.execute('SELECT state,queued_at,started_at,completed_at,copy_seconds,publish_seconds,error FROM publication_queue WHERE media_id=?',(media_id,)).fetchone()
            if row['status']=='ready' and (args.mode=='direct' or (receipt and receipt['state']=='ready')):
                break
            if row['status']=='error':
                raise RuntimeError(row['error'])
            time.sleep(1)
        else:
            raise TimeoutError('HDD publication did not finish')
        report['full_conversion_seconds']=datetime.fromisoformat(row['completed_at']).timestamp()-started_wall
        report['through_cleanup_seconds']=time.monotonic()-start
        report['publication_receipt']=dict(receipt) if receipt else None
        report['status']='ready'
        report['commands']=commands
        report['gpu_samples']=gpu_samples
        report['competing_nvenc_samples']=sum(bool(r['other_nvenc']) for r in gpu_samples)
        report['version']=json.loads((hdd/str(media_id)/'current.json').read_text())['version']
        assert (hdd/str(media_id)/report['version']/'master.m3u8').is_file()
        assert abs(report['video_duration_seconds']-(4631.722667 if args.encoder=='nvenc' else 6))<2
        assert report['maximum_segment_seconds']<=(4.2 if args.encoder=='nvenc' else 6.2)
        if args.encoder=='nvenc':
            assert report['video_action']=='transcode'
            assert any('h264_nvenc' in c['command'] for c in commands)
        print(json.dumps({'event':'completed',**report}),flush=True)
    except BaseException as exc:
        report.update(status='failed',error=str(exc),elapsed_seconds=time.monotonic()-start)
        raise
    finally:
        stop.set();monitor.join(timeout=5);client.close()
        result_path.write_text(json.dumps(report,indent=2)+'\n')


if __name__=='__main__':
    main()
