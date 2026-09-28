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
    assert 'nomad job run -json "$job_file"' in workflow
    assert '${NOMAD_ADDR:=http://192.168.1.119:4646}' in workflow
    assert "authoritative Nomad job lacks the bulk transcode contract" in workflow
    assert "scripts/render_nomad.sh > /tmp/home-tv.nomad.hcl" not in workflow


def test_ci_syncs_non_empty_gitea_secrets_into_the_nomad_task() -> None:
    workflow = (ROOT / ".gitea/workflows/deploy.yml").read_text()

    for name in (
        "HOME_TV_SECRET_KEY",
        "OPENSUBTITLES_API_KEY",
        "OPENSUBTITLES_USERNAME",
        "OPENSUBTITLES_PASSWORD",
        "SUBDL_API_KEY",
        "OMDB_API_KEY",
        "TMDB_API_KEY",
        "TMDB_READ_ACCESS_TOKEN",
        "AI_API_KEY",
        "RESEND_API_KEY",
        "HOME_TV_SMTP_USERNAME",
        "HOME_TV_SMTP_PASSWORD",
    ):
        assert f"{name}: ${{{{ secrets.{name} }}}}" in workflow
        assert f'"{name}",' in workflow
    assert "task.Env ??= {};" in workflow
    assert "if (value) {" in workflow
    assert "task.Env[name] = value;" in workflow


def test_ci_restores_provider_and_worker_variables_into_the_nomad_task() -> None:
    workflow = (ROOT / ".gitea/workflows/deploy.yml").read_text()

    for name in (
        "AI_API_URL", "AI_API_MODEL", "HOME_TV_WORKER_PRIORITY_ORDER",
        "HOME_TV_WORKER_SPEED_WEIGHTS", "HOME_TV_WORKER_THROUGHPUT_LIMITS",
    ):
        assert f"{name}: ${{{{ vars.{name} }}}}" in workflow
        assert f'"{name}",' in workflow
    assert "const managedVariables = [" in workflow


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
