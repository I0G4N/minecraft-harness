PYTHON ?= python3
CONFIG ?= configs/smoke/offline-smoke.yaml
RUNS_DIR ?= runs
DASHBOARD_PORT ?= 8899

.PHONY: setup doctor test test-python test-infra test-node build-guards prepare serve clean

setup:
	./setup.sh

build-guards:
	mkdir -p infra/.cache
	cc -Wall -Wextra -Werror -shared -fPIC -O2 -o infra/.cache/sandbox.so infra/sandbox.c
	cc -Wall -Wextra -Werror -shared -fPIC -O2 -o infra/.cache/prctl_guard.so pi_runtime/prctl_guard.c
	PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src $(PYTHON) -c "from minecraft_harness.pi_security import ensure_prctl_guard_so; print(ensure_prctl_guard_so('pi_runtime/prctl_guard.c'))"

doctor:
	PYTHONPATH=src $(PYTHON) -m minecraft_harness.cli doctor --config $(CONFIG)

test-python:
	TMPDIR=/tmp PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src $(PYTHON) -m unittest discover -s tests -q

test-infra:
	TMPDIR=/tmp PYTHONDONTWRITEBYTECODE=1 $(PYTHON) -m unittest discover -s infra -p 'test_*.py' -q

test-node:
	npm --prefix bot_runtime test

test: test-python test-infra test-node

prepare:
	./run-paper.sh --prepare

serve:
	PYTHONPATH=src $(PYTHON) -m minecraft_harness.cli serve $(RUNS_DIR) --port $(DASHBOARD_PORT)

clean:
	rm -rf runs/* validation/* infra/.cache
