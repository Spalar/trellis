# Trellis Core - Makefile
.PHONY: install dev trellis-dev-vscode mcp-config run run-http run-api run-ui engine-release linux-release test lint format clean check

PYTHON ?= python
VENV := .venv
ifeq ($(OS),Windows_NT)
	# Same shell whether make starts from PowerShell, cmd or Git Bash (which
	# would otherwise pick sh and eat the backslashes in the paths below).
	SHELL := cmd.exe
	BIN := $(VENV)\Scripts
	PYTHON_VENV := $(BIN)\python.exe
	NULL_DEVICE := nul
else
	BIN := $(VENV)/bin
	PYTHON_VENV := $(BIN)/python
	NULL_DEVICE := /dev/null
endif

$(PYTHON_VENV):
	$(PYTHON) -m venv $(VENV)

install: $(PYTHON_VENV)
	$(PYTHON_VENV) -m pip --version || $(PYTHON_VENV) -m ensurepip
	$(PYTHON_VENV) -m pip install --upgrade pip
	$(PYTHON_VENV) -m pip install -e .[dev]
	@echo "Trellis installed. Run 'make dev' for stdio or 'make run-http' for HTTP."

# Environment for the run targets: exported by make itself, so the values reach
# Python exactly as written (cmd.exe's `set VAR=x && ...` keeps the space).
dev run-http run-api: export TRELLIS_ALLOW_NO_AUTH := true
dev: export FASTMCP_SHOW_SERVER_BANNER := false
dev: export FASTMCP_LOG_LEVEL := ERROR
run-http: export TRELLIS_TRANSPORT := http
run-http run-api run-ui: export TRELLIS_HOST := 127.0.0.1
run-http run-api run-ui: export TRELLIS_PORT := 17317

dev:
	@echo "Copilot MCP stdio config:"
	@echo "  name: trellis-core"
	@echo "  type: stdio"
	@echo "  command: $(abspath $(PYTHON_VENV))"
	@echo "  args: [\"$(abspath server.py)\"]"
	@echo "  cwd: $(abspath .)"
	@echo "  env: { \"TRELLIS_ALLOW_NO_AUTH\": \"true\", \"FASTMCP_SHOW_SERVER_BANNER\": \"false\", \"FASTMCP_LOG_LEVEL\": \"ERROR\" }"
	$(PYTHON_VENV) -m server

mcp-config:
	$(PYTHON_VENV) scripts/mcp_setup.py

trellis-dev-vscode:
	$(PYTHON_VENV) -c "import json, os; cfg={'servers': {'trellis-core': {'type': 'stdio', 'command': os.path.abspath(r'$(PYTHON_VENV)'), 'args': [os.path.abspath('server.py')], 'cwd': os.path.abspath('.'), 'env': {'TRELLIS_ALLOW_NO_AUTH': 'true', 'FASTMCP_SHOW_SERVER_BANNER': 'false', 'FASTMCP_LOG_LEVEL': 'ERROR'}}}, 'inputs': []}; print(json.dumps(cfg, indent=2))"

run: dev

run-http:
	@echo "Starting Trellis in HTTP mode on port 17317 (no-auth local dev)..."
	$(PYTHON_VENV) server.py

run-api:
	@echo "Starting Trellis API on port 17317 (no-auth local dev, /docs at /docs)..."
	$(PYTHON_VENV) server.py api

run-ui:
	@echo "Starting Trellis UI + API on port 17317..."
	$(PYTHON_VENV) server.py ui

engine-release:
	@echo "Building + publishing linux engine assets for the current version tag..."
	$(PYTHON_VENV) scripts/build_engine_assets.py --publish

# Linux amd64 + arm64 bundles (.tar.gz) and .deb packages into out/linux/,
# install-tested on Debian 12 and Ubuntu 22.04/24.04. Needs Docker (Rancher
# Desktop: set DOCKER_CONTEXT=default if the CLI points at another context).
linux-release:
	$(PYTHON_VENV) scripts/build_linux_release.py

check:
	curl -sSf http://localhost:17317/health -o $(NULL_DEVICE) 2>&1 || echo Health check failed

test:
	$(PYTHON_VENV) -m pytest -v

lint:
	$(PYTHON_VENV) -m ruff check .
	$(PYTHON_VENV) -m ruff format --check .

format:
	$(PYTHON_VENV) -m ruff format .

clean:
ifeq ($(OS),Windows_NT)
	$(PYTHON) -c "import glob, os, shutil; paths = ['$(VENV)', '.pytest_cache', '.ruff_cache', 'dist', 'build', *glob.glob('*.egg-info'), *glob.glob('**/__pycache__', recursive=True)]; [shutil.rmtree(p, ignore_errors=True) for p in paths]; [print('[WARN] still in use, not removed:', p) for p in paths if os.path.exists(p)]"
else
	rm -rf $(VENV) .pytest_cache .ruff_cache *.egg-info dist build
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
endif
