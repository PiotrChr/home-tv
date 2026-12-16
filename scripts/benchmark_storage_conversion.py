#!/usr/bin/env python3
"""Time a complete movie through the installed worker and isolated server publication.

Run with the worker's installed Python, not a development checkout. The JSON config
names an existing server container and a unique directory below /transcodes. No
catalogue/database rows, leases, or production current.json files are changed.
"""
from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import os
from pathlib import Path
import platform
import secrets
import subprocess
import threading
import time

import hometv.transcode as transcode_module
from hometv.config import Settings
from hometv.transcode import HlsManager
from hometv.worker import RemoteConversionWorker, canonicalize_plan, canonicalize_probe, media_tool_version


PUBLISH = r'''
import json,sys,time
from pathlib import Path
from hometv.config import Settings
from hometv.transcode import HlsManager
p=json.load(sys.stdin)
root=Path(p['root'])
assert root.parent==Path('/transcodes') and root.name.startswith('.storage-benchmark-')
manager=HlsManager(Settings(data_dir=Path('/tmp/home-tv-storage-benchmark'),transcode_root=root))
start=time.perf_counter()
validation=manager.publish_staged_package(p['media_id'],p['version'],root/'.remote-processing'/p['staging_id'])
assert manager.package_ready(p['media_id'],p['version'])
seconds=time.perf_counter()-start
published=manager.published_root(p['media_id'])
assert published and (published/'master.m3u8').is_file()
print(json.dumps({'server_publish_seconds':seconds,'ready':True,'validation':validation,'published':str(published)}))
'''


def save(path, value):
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value, indent=2) + '\n')
    os.replace(temporary, path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--label', required=True)
    parser.add_argument('--run', type=int, required=True)
    args = parser.parse_args()
    config = json.loads(args.config.read_text())
    root = Path(config['work_root'])
    publish_root = Path(config['publish_root'])
    assert root.name.startswith('storage-benchmark-')
    assert publish_root.name.startswith('.storage-benchmark-')
    assert publish_root.parent.name == 'transcodes'
    source = args.source.resolve()
    run_id = f'{args.run:02d}-{args.label}'
    result_path = root / (run_id + '.json')
    scratch = root / 'scratch' / run_id
    scratch.mkdir(parents=True, exist_ok=False)
    assert source.stat().st_size == config['source_bytes']
    # Fresh scratch/run-specific media IDs prevent a cached conversion result.
    media_id = 900000000 + args.run
    manager = HlsManager(Settings(data_dir=scratch, transcode_root=None,
        generate_art=True, playback_ffmpeg_threads=4,
        hls_video_encoder='h264_nvenc', hls_hardware_decode='auto',
        hls_nvenc_preset='p4', hls_nvenc_cq=20, hls_nvenc_gpu=0,
        hls_x264_preset='veryfast', hls_x264_crf=20))
    worker = RemoteConversionWorker.__new__(RemoteConversionWorker)
    worker.publish_root = publish_root
    worker.expected_volume_id = config['volume_id']
    worker._validate_publication_volume()
    samples = []
    stop = threading.Event()
    transfer = {}

    def io_counts():
        return {k: int(v) for k, v in (line.split(':', 1) for line in Path('/proc/self/io').read_text().splitlines())}

    def sample():
        while not stop.is_set():
            row = {'at': time.time(), 'ffmpeg': []}
            gpu = subprocess.run(['nvidia-smi', '--query-gpu=utilization.encoder,utilization.decoder,clocks.current.graphics,temperature.gpu',
                '--format=csv,noheader,nounits'], text=True, capture_output=True)
            row['gpu'] = gpu.stdout.strip()
            row['process_io'] = io_counts()
            for entry in Path('/proc').glob('[0-9]*'):
                try:
                    if (entry/'comm').read_text().strip() == 'ffmpeg':
                        stat = (entry/'stat').read_text().split(') ', 1)[1].split()
                        command = (entry/'cmdline').read_bytes()
                        row['ffmpeg'].append({'pid': int(entry.name), 'ppid': int(stat[1]),
                            'benchmark_child': int(stat[1]) == os.getpid(),
                            'nvenc': b'h264_nvenc' in command})
                except (OSError, ValueError):
                    pass
            samples.append(row)
            current_transfer = transfer.copy()
            if current_transfer.get('bytes') and time.monotonic()-current_transfer.get('last_report', 0)>30:
                copied = row['process_io']['wchar']-current_transfer['wchar_at_start']
                print(json.dumps({'event': 'upload_progress', 'run': run_id,
                    'bytes_written': copied, 'output_bytes': current_transfer['bytes'],
                    'percent': min(100, copied/max(1,current_transfer['bytes'])*100),
                    'upload_elapsed': time.perf_counter()-current_transfer['started']}), flush=True)
                if transfer.get('bytes'): transfer['last_report'] = time.monotonic()
            stop.wait(5)

    monitor = threading.Thread(target=sample, daemon=True)
    monitor.start()
    last_progress = [0.0]

    def progress(stage, current, total, seconds=None, duration=None):
        if time.monotonic() - last_progress[0] > 30:
            print(json.dumps({'event': 'progress', 'run': run_id, 'stage': stage,
                'current': current, 'total': total, 'media_seconds': seconds,
                'expected_seconds': duration, 'elapsed': time.perf_counter()-start}), flush=True)
            last_progress[0] = time.monotonic()

    stages = {}
    commands = []
    original_run = manager._run_ffmpeg

    def timed_run(media_id, command, log_path, **kwargs):
        began = time.perf_counter()
        try:
            return original_run(media_id, command, log_path, **kwargs)
        finally:
            stages[log_path.stem] = time.perf_counter()-began
            commands.append(command)

    manager._run_ffmpeg = timed_run
    start = time.perf_counter()
    report = {'run': args.run, 'label': args.label, 'source': str(source),
        'host': platform.node(), 'started_at': time.time(),
        'worker_module_sha256': hashlib.sha256(Path(inspect.getfile(HlsManager)).read_bytes()).hexdigest(),
        'worker_module': inspect.getfile(HlsManager), 'ffmpeg': media_tool_version('ffmpeg'),
        'source_sha256': config.get('source_sha256'),
        'settings': {'encoder': 'h264_nvenc', 'hardware_decode': 'auto', 'threads': 4,
            'nvenc_preset': 'p4', 'nvenc_cq': 20, 'generate_art': True},
        'cached_probe_from_catalogue': bool(config.get('probe'))}
    try:
        plan_start = time.perf_counter()
        probe = config.get('probe') or manager.probe_source(source)
        plan = manager.build_plan(source, probe, subtitle_sources=config.get('subtitle_sources', []))
        report['plan_seconds'] = time.perf_counter()-plan_start
        assert plan['hls']['video']['action'] == 'transcode', 'Source must exercise actual video encoding'
        canonical_plan = canonicalize_plan(plan, server_source=config['canonical_source'], sidecar_paths={})
        canonical_probe = canonicalize_probe(probe, config['canonical_source'])
        context = {'source_path': config['canonical_source'],
            'source_identity': config['source_identity'], 'sidecar_identity': [], 'plan': canonical_plan}
        package_start = time.perf_counter()
        result = manager.package(media_id, source, probe=probe, plan=plan,
            subtitle_sources=config.get('subtitle_sources', []), progress=progress, version_context=context)
        report['package_seconds'] = time.perf_counter()-package_start
        assert result['mode'] != 'cached'
        package_root = manager.version_dir(media_id, result['version'])
        # Collect output statistics outside the timed conversion/upload/publication work.
        local_ready = time.perf_counter()
        staging_id = secrets.token_hex(20)
        print(json.dumps({'event': 'uploading', 'run': run_id,
            'elapsed': local_ready-start}), flush=True)
        output_bytes = sum(p.stat().st_size for p in package_root.rglob('*') if p.is_file())
        transfer.update(bytes=output_bytes, wchar_at_start=io_counts()['wchar'], started=time.perf_counter())
        upload_start = time.perf_counter()
        worker._upload(package_root, staging_id)
        report['upload_seconds'] = time.perf_counter()-upload_start
        transfer.clear()
        publish_start = time.perf_counter()
        process = subprocess.run(['sudo', '-n', 'docker', 'exec', '--user', '1000:1000', '-i',
            config['server_container'], 'python', '-c', PUBLISH],
            input=json.dumps({'root': config['server_publish_root'], 'media_id': media_id,
                'version': result['version'], 'staging_id': staging_id}),
            capture_output=True, text=True)
        if process.returncode:
            (root/(run_id+'.publish-error.txt')).write_text(process.stderr)
            raise RuntimeError('Isolated server publisher failed; see the benchmark error file')
        report.update(json.loads(process.stdout))
        report['publish_roundtrip_seconds'] = time.perf_counter()-publish_start
        report['total_seconds'] = time.perf_counter()-start
        report['ffmpeg_stages_seconds'] = stages
        report['version'] = result['version']
        report['media_id'] = media_id
        report['duration_seconds'] = plan['source']['duration_seconds']
        report['source_video'] = plan['hls']['video']
        report['audio_tracks'] = len(plan['hls'].get('audio', []))
        report['subtitle_tracks'] = len(plan['hls'].get('subtitles', []))
        report['plan'] = canonical_plan
        report['probe'] = canonical_probe
        report['commands'] = commands
        report['output_bytes'] = sum(p.stat().st_size for p in package_root.rglob('*') if p.is_file())
        report['output_files'] = sum(p.is_file() for p in package_root.rglob('*'))
        playlist = (package_root/'video/source/index.m3u8').read_text()
        lengths = [float(line.split(':',1)[1].rstrip(',')) for line in playlist.splitlines() if line.startswith('#EXTINF:')]
        report['video_segments'] = len(lengths)
        report['video_duration_seconds'] = sum(lengths)
        assert abs(sum(lengths)-float(report['duration_seconds'])) < 2, 'Incomplete movie output'
        assert max(lengths) <= 4.2, 'Invalid HLS segment boundaries'
        report['status'] = 'ready'
        save(result_path, report)
        print(json.dumps({'event': 'complete', **{k: report[k] for k in
            ['run','label','total_seconds','package_seconds','upload_seconds','server_publish_seconds','output_bytes','status']}}), flush=True)
    except BaseException as exc:
        report.update(status='failed', error=str(exc), elapsed_seconds=time.perf_counter()-start,
            ffmpeg_stages_seconds=stages)
        save(result_path, report)
        raise
    finally:
        stop.set()
        monitor.join(timeout=10)
        save(root/(run_id+'.samples.json'), samples)


if __name__ == '__main__':
    main()
