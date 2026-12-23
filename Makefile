PYTHON ?= python3
RUFF ?= ruff

.PHONY: check test lint
check: test lint

test:
	$(PYTHON) -m unittest discover -s tests -v

lint:
	$(RUFF) check .
