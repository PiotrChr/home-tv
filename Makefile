.PHONY: test playback-e2e run build push render-nomad deploy-nomad remote-build nas-deploy deploy worker-install worker-up worker-down worker-restart worker-status worker-logs worker-doctor worker-uninstall

NAS_SERVER_DIR ?= ../nas-server
NAS_ENV_FILE ?= $(NAS_SERVER_DIR)/.env
ENV_FILE ?= .env
PYTHON ?= $(shell if [ -x .venv/bin/python ]; then echo .venv/bin/python; else echo python3; fi)
PYTHON_BASE_IMAGE ?= python:3.12-slim
IMAGE_REPOSITORY ?= home-tv
IMAGE_TAG ?= local
IMAGE ?= $(IMAGE_REPOSITORY):$(IMAGE_TAG)
PLATFORM ?= linux/amd64
REMOTE_DIR ?= /tmp/home-tv-build
NOMAD_RENDER_OUT ?= .render/home-tv.nomad.hcl
PLAYBACK_E2E_BROWSER ?= chrome
PLAYBACK_E2E_SOURCE ?=

test:
	@$(PYTHON) -m pytest -q

playback-e2e:
	@HOME_TV_PLAYBACK_E2E=1 HOME_TV_PLAYBACK_E2E_BROWSER="$(PLAYBACK_E2E_BROWSER)" HOME_TV_PLAYBACK_E2E_SOURCE="$(PLAYBACK_E2E_SOURCE)" $(PYTHON) -m pytest -q tests/test_playback_browser_e2e.py

run:
	@bash -lc 'set -euo pipefail; \
		if [[ -f "$(ENV_FILE)" ]]; then set -a; source "$(ENV_FILE)"; set +a; fi; \
		$(PYTHON) -m uvicorn hometv.app:app --host "$${HOME_TV_HOST:-0.0.0.0}" --port "$${HOME_TV_PORT:-8099}"'

build:
	@docker buildx build --platform "$(PLATFORM)" --build-arg "PYTHON_BASE_IMAGE=$(PYTHON_BASE_IMAGE)" -t "$(IMAGE)" --load .

push:
	@docker buildx build --platform "$(PLATFORM)" --build-arg "PYTHON_BASE_IMAGE=$(PYTHON_BASE_IMAGE)" -t "$(IMAGE)" --push .

render-nomad:
	@bash -lc 'set -euo pipefail; \
		if [[ -f "$(ENV_FILE)" ]]; then set -a; source "$(ENV_FILE)"; set +a; fi; \
		mkdir -p "$$(dirname "$(NOMAD_RENDER_OUT)")"; \
		scripts/render_nomad.sh > "$(NOMAD_RENDER_OUT)"; \
		echo "Rendered $(NOMAD_RENDER_OUT)"'

deploy-nomad: render-nomad
	@bash -lc 'set -euo pipefail; \
		if [[ -f "$(ENV_FILE)" ]]; then set -a; source "$(ENV_FILE)"; set +a; fi; \
		nomad job run "$(NOMAD_RENDER_OUT)"'

remote-build:
	@bash -lc 'set -euo pipefail; \
		set -a; source "$(NAS_ENV_FILE)"; set +a; \
		image="$${HOME_TV_IMAGE:-$(IMAGE)}"; \
		ssh_key_arg=""; \
		if [[ -n "$${KEY:-}" && -f "$$KEY" ]]; then ssh_key_arg="-i $$KEY"; fi; \
		rsync -az --delete \
			--exclude .git --exclude .venv --exclude .pytest_cache \
			--exclude __pycache__ --exclude data --exclude sample \
			-e "ssh $$ssh_key_arg" ./ "$$USER@$$HOST:$(REMOTE_DIR)/"; \
		python_base_image="$${PYTHON_BASE_IMAGE:-$(PYTHON_BASE_IMAGE)}"; \
		ssh $$ssh_key_arg "$$USER@$$HOST" "cd $(REMOTE_DIR) && sudo docker build --build-arg PYTHON_BASE_IMAGE=$$python_base_image -t $$image . && case $$image in *:*/?*) sudo docker push $$image ;; esac"'

nas-deploy:
	@$(MAKE) remote-build
	@$(MAKE) -C "$(NAS_SERVER_DIR)" run-home-tv

deploy: nas-deploy

worker-install:
	@scripts/install_worker_macos.sh

worker-up worker-down worker-restart worker-status worker-logs worker-doctor:
	@scripts/worker_ctl_macos.sh "$(patsubst worker-%,%,$@)"

worker-uninstall:
	@scripts/uninstall_worker_macos.sh

# On-demand native worker scheduled on this MacBook by the home Nomad cluster.
NAS_SERVER_DIR ?= ../nas-server
.PHONY: worker-nomad-up worker-nomad-down worker-nomad-status worker-nomad-logs
worker-nomad-up:
	@$(MAKE) -C "$(NAS_SERVER_DIR)" run-home-tv-worker-macbook
worker-nomad-down:
	@$(MAKE) -C "$(NAS_SERVER_DIR)" stop-home-tv-worker-macbook
worker-nomad-status:
	@$(MAKE) -C "$(NAS_SERVER_DIR)" status-home-tv-worker-macbook
worker-nomad-logs:
	@$(MAKE) -C "$(NAS_SERVER_DIR)" logs-home-tv-worker-macbook
