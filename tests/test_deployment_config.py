import copy
import json
import os
import shutil

import pytest
import plistlib
import subprocess
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]


def test_standalone_nomad_template_keeps_transcodes_on_dedicated_volume() -> None:
    template = (ROOT / "deploy/nomad/home-tv.nomad.hcl.tpl").read_text()
    renderer = (ROOT / "scripts/render_nomad.sh").read_text()

    assert 'volume "transcodes"' in template
    assert 'source    = "${HOME_TV_VOLUME_TRANSCODES}"' in template
    assert 'volume      = "transcodes"' in template
    assert 'destination = "/transcodes"' in template
    assert 'HOME_TV_TRANSCODE_DIR           = "/transcodes"' in template
    assert '${HOME_TV_VOLUME_TRANSCODES:=home_tv_transcodes}' in renderer
    assert 'export HOME_TV_VOLUME_TRANSCODES' in renderer
    assert 'volume "plex_config"' not in template
    assert 'destination = "/plex-config"' not in template
    assert "HOME_TV_VOLUME_PLEX_CONFIG" not in renderer


def test_email_configuration_is_wired_into_deployment_templates() -> None:
    template = (ROOT / "deploy/nomad/home-tv.nomad.hcl.tpl").read_text()
    renderer = (ROOT / "scripts/render_nomad.sh").read_text()
    compose = (ROOT / "docker-compose.yml").read_text()

    for name in (
        "HOME_TV_PUBLIC_URL",
        "HOME_TV_MAIL_PROVIDER",
        "HOME_TV_MAIL_FROM",
        "RESEND_API_KEY",
        "HOME_TV_SMTP_USERNAME",
        "HOME_TV_SMTP_PASSWORD",
    ):
        assert name in template
        assert f"export {name}" in renderer
        assert name in compose


def test_macos_worker_distribution_has_valid_lifecycle_assets() -> None:
    plist_path = ROOT / "deploy/worker/macos/com.hometv.conversion-worker.plist.tpl"
    plist = plistlib.loads(plist_path.read_bytes())
    makefile = (ROOT / "Makefile").read_text()

    assert plist["Label"] == "com.hometv.conversion-worker"
    assert plist["RunAtLoad"] is True
    assert plist["KeepAlive"] is True
    assert plist["ExitTimeOut"] >= 300
    for target in ("worker-install", "worker-up", "worker-down", "worker-restart", "worker-doctor"):
        assert target in makefile
    for path in (
        ROOT / "scripts/home-tv-worker-run",
        ROOT / "scripts/install_worker_macos.sh",
        ROOT / "scripts/worker_ctl_macos.sh",
        ROOT / "scripts/uninstall_worker_macos.sh",
        ROOT / "deploy/worker/worker.env.example",
        ROOT / ".env.example",
    ):
        subprocess.run(["bash", "-n", str(path)], check=True)


def test_ci_deploys_main_only_and_preserves_infrastructure_job() -> None:
    workflow = (ROOT / ".gitea/workflows/deploy.yml").read_text()

    assert isinstance(yaml.safe_load(workflow), dict)
    push_branches = workflow.split("workflow_dispatch:", 1)[0]
    assert "      - main\n" in push_branches
    assert "      - staging\n" not in push_branches
    assert 'nomad job inspect -json "$HOME_TV_NOMAD_JOB_NAME"' in workflow
    assert 'nomad job run -check-index "$job_modify_index" -json "$job_file"' in workflow
    assert '${NOMAD_ADDR:=http://192.168.1.119:4646}' in workflow
    assert "scripts/update_nomad_image.cjs" in workflow
    assert "scripts/render_nomad.sh > /tmp/home-tv.nomad.hcl" not in workflow


def test_ci_deploy_environment_contains_only_nomad_credential() -> None:
    workflow = (ROOT / ".gitea/workflows/deploy.yml").read_text()
    deploy = yaml.safe_load(workflow)["jobs"]["build-and-deploy"]["steps"][-1]
    assert deploy["env"] == {"NOMAD_TOKEN": "${{ secrets.NOMAD_TOKEN }}"}
    assert "[skip ci]" in workflow


@pytest.mark.parametrize("case", ["legacy", "ssd", "role", "template", "environment", "storage", "ssd_storage", "ssd_limits"])
def test_ci_changes_only_image_and_rejects_unsafe_jobs(tmp_path, case) -> None:
    paths = ["config/data/home-tv/prod/server"] + [
        "secret/data/home-tv/prod/" + name
        for name in ("session", "opensubtitles", "subdl", "omdb", "tmdb", "ai", "mail")
    ]
    task = {
        "Name": "home-tv", "Vault": {"Role": "home-tv-prod", "Env": False, "DisableFile": True},
        "Env": {"HOME_TV_TRANSCODE_DIR": "/transcodes"},
        "Config": {"image": "old", "force_pull": False, "network_mode": "host"},
        "Templates": [{"Envvars": True, "EmbeddedTmpl": "\n".join('{{ with secret "' + p + '" }}' for p in paths)}],
        "VolumeMounts": [{"Volume": "transcodes", "Destination": "/transcodes"}],
        "Resources": {"CPU": 1500, "MemoryMB": 4096},
    }
    group = {"Name": "home-tv", "Tasks": [task], "Volumes": {"transcodes": {"Source": "home_tv_transcodes"}}}
    document = {"Job": {"JobModifyIndex": 123, "TaskGroups": [group]}}
    if case == "role": task["Vault"]["Role"] = "other"
    if case == "template": task["Templates"] = []
    if case == "environment": task["Env"]["HOME_TV_SECRET_KEY"] = "legacy-value"
    if case == "storage": group["Volumes"] = {}
    if case in {"ssd", "ssd_storage", "ssd_limits"}:
        task["Env"]["HOME_TV_PUBLICATION_STAGING_ROOT"] = "/publication-ssd"
        task["Config"]["volumes"] = ["/mnt/home-tv-bulk1/home-tv-publication-ssd:/publication-ssd"]
    if case == "ssd_storage": task["Config"]["volumes"] = []
    if case == "ssd_limits": task["Env"]["HOME_TV_PUBLICATION_MAX_GB"] = "500"
    original = copy.deepcopy(document)
    job_file = tmp_path / "job.json"
    job_file.write_text(json.dumps(document))
    result = subprocess.run(
        [shutil.which("node") or str(Path.home() / ".local/bin/node"), str(ROOT / "scripts/update_nomad_image.cjs")],
        env=dict(os.environ, JOB_FILE=str(job_file), HOME_TV_IMAGE="registry/home-tv:next"),
        capture_output=True, text=True,
    )
    if case not in {"legacy", "ssd"}:
        assert result.returncode != 0
        assert json.loads(job_file.read_text()) == original
    else:
        assert result.returncode == 0, result.stderr
        assert result.stdout == "123"
        expected = original["Job"]["TaskGroups"][0]["Tasks"][0]["Config"]
        expected.update(image="registry/home-tv:next", force_pull=True)
        assert json.loads(job_file.read_text()) == original


def test_ci_publishes_a_recoverable_registry_image_before_deploying() -> None:
    workflow = (ROOT / ".gitea/workflows/deploy.yml").read_text()

    assert "REGISTRY: 192.168.1.119:5000" in workflow
    assert 'image_name="${IMAGE_NAME:-home-tv}"' in workflow
    assert 'docker push "$registry_image"' in workflow
    assert 'docker pull "$registry_image"' in workflow
    assert 'HOME_TV_FORCE_PULL=true' in workflow
    assert 'expected_image="${REGISTRY}/${IMAGE_NAME}:${GITHUB_SHA}"' in workflow
    assert 'deployment_version="$(printf' in workflow
    assert 'if [ "$deployment_version" != "$target_job_version" ]' in workflow
    assert 'LatestDeployment.Status // "pending"' in workflow
    assert 'if [ "$running_image" != "$HOME_TV_IMAGE" ]' in workflow
    assert "using local Docker image for Nomad" not in workflow
    assert 'HOME_TV_FORCE_PULL="$(cat .home-tv-force-pull)"' not in workflow


def test_download_permission_recovery_is_opt_in_and_deployable() -> None:
    template = (ROOT / "deploy/nomad/home-tv.nomad.hcl.tpl").read_text()
    renderer = (ROOT / "scripts/render_nomad.sh").read_text()
    compose = (ROOT / "docker-compose.yml").read_text()
    assert 'HOME_TV_REPAIR_DOWNLOAD_PERMISSIONS' in template
    assert '${HOME_TV_REPAIR_DOWNLOAD_PERMISSIONS:=false}' in renderer
    assert 'export HOME_TV_REPAIR_DOWNLOAD_PERMISSIONS' in renderer
    assert '${HOME_TV_REPAIR_DOWNLOAD_PERMISSIONS:-false}' in compose
