PYTHON ?= python3

.PHONY: build build-check validate validate-strict check-urls info

build:
	$(PYTHON) scripts/repo.py build

build-check:
	$(PYTHON) scripts/repo.py build --check

validate: build
	$(PYTHON) scripts/repo.py validate

validate-strict: build
	$(PYTHON) scripts/repo.py validate --require-urls

check-urls:
	$(PYTHON) scripts/repo.py check-urls

info:
	$(PYTHON) scripts/repo.py info
