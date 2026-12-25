.DEFAULT_GOAL := help

VERSION       = $(shell cat VERSION)
PACKAGE_NAME  = sse-starlette

app_root := $(if $(PROJ_DIR),$(PROJ_DIR),$(CURDIR))
pkg_src =  $(app_root)/sse_starlette
tests_src = $(app_root)/tests

.PHONY: all
all: clean build  ## Build (publishing is automated via tag push, see `release`)
	@echo "--------------------------------------------------------------------------------"
	@echo "-M- built; push a tag (make release) to publish via GitHub Actions"
	@echo "--------------------------------------------------------------------------------"

################################################################################
# Development \
DEVELOP: ## ############################################################

build-docker: ## build docker image
	@echo "building docker image"
	docker build --platform linux/amd64 --progress=plain -t sse_starlette .

################################################################################
# Building, Deploying \
BUILDING:  ## ############################################################
.PHONY: build
build: clean format  ## format and build
	@echo "building"
	uv build

.PHONY: publish
publish:  ## (fallback) manual PyPI upload via twine; prefer `make release` (OIDC via GH Actions)
	@echo "WARNING: prefer `make release` — it tags & pushes, GH Actions publishes via PyPI Trusted Publishing."
	@echo "upload to Pypi"
	uv run twine upload --verbose dist/*

.PHONY: bump-major
bump-major:  check-github-token  ## bump-major, tag and push
	bump-my-version bump --commit --tag major
	git push
	git push --tags
	@$(MAKE) create-release

.PHONY: bump-minor
bump-minor:  check-github-token  ## bump-minor, tag and push
	bump-my-version bump --commit --tag minor
	git push
	git push --tags
	@$(MAKE) create-release

.PHONY: bump-patch
bump-patch:  check-github-token  ## bump-patch, tag and push
	bump-my-version bump --commit --tag patch
	git push
	git push --tags
	@$(MAKE) create-release

.PHONY: create-release
create-release: check-github-token  ## create a release on GitHub via the gh cli
	@if ! command -v gh &>/dev/null; then \
		echo "You do not have the GitHub CLI (gh) installed. Please create the release manually."; \
		exit 1; \
	else \
		echo "Creating GitHub release for v$(VERSION)"; \
		gh release create "v$(VERSION)" --generate-notes; \
	fi

.PHONY: check-github-token
check-github-token:  ## Check if GITHUB_TOKEN is set
	@if [ -z "$$GITHUB_TOKEN" ]; then \
		echo "GITHUB_TOKEN is not set. Please export your GitHub token before running this command."; \
		exit 1; \
	fi
	@echo "GITHUB_TOKEN is set"

.PHONY: pypi-version
pypi-version:  ## show the latest release on PyPI next to the local version
	@json="$$(curl -fsS --max-time 15 https://pypi.org/pypi/$(PACKAGE_NAME)/json)" && \
	printf '%s' "$$json" | jq -r '"PyPI:  \(.info.version)  (uploaded \(.urls[0].upload_time_iso_8601))"' && \
	echo "local: $(VERSION)"

################################################################################
# Testing \
TESTING:  ## ############################################################
.PHONY: test
test: test-unit test-docker  ## run tests

.PHONY: test-unit
test-unit:  ## run all tests except "integration" marked
	RUN_ENV=local uv run python -m pytest --ignore=tests/experimentation -m "not (integration or experimentation)" --cov-config=pyproject.toml --cov-report=html --cov-report=term --cov=$(pkg_src) tests

.PHONY: test-experimentation
test-experimentation:  ## run experimentation tests (requires --group experimentation)
	RUN_ENV=local uv run --group experimentation python -m pytest -m "experimentation" tests/experimentation

.PHONY: test-docker
test-docker:  ## test-docker (docker desktop: advanced settings)
	@if [ -S /var/run/docker.sock ]; then \
		echo "Running docker tests because /var/run/docker.sock exists..."; \
		$(MAKE) build-docker && \
		RUN_ENV=local uv run python -m pytest --ignore=tests/experimentation -m "integration" tests; \
	else \
		echo "Skipping tests: /var/run/docker.sock does not exist."; \
	fi

.PHONY: perf-compare
perf-compare:  ## timings of HEAD against BASE (default: main); measures commits, not the working tree
	uv run --script benchmarks/report.py compare $(or $(BASE),main) HEAD

.PHONY: perf-noise
perf-noise:  ## timings of HEAD against a copy of itself: the noise of this machine
	uv run --script benchmarks/report.py noise

.PHONY: perf-log-fetch
perf-log-fetch:  ## replace benchmarks/releases.md by the log of the newest perf-log run on main
	@# Into a scratch directory first: gh does not replace a file that exists.
	@run="$$(gh run list --workflow perf-log.yml --branch main --event workflow_dispatch \
		--status success --limit 1 --json databaseId --jq '.[].databaseId')"; \
	test -n "$$run" || { echo "no successful perf-log run on main, start the workflow first"; exit 1; }; \
	scratch="$$(mktemp -d)"; \
	gh run download "$$run" --name release-log --dir "$$scratch" && \
	mv "$$scratch/releases.md" benchmarks/releases.md && \
	echo "benchmarks/releases.md is the log of run $$run: check it with git diff, then commit it"


################################################################################
# Code Quality \
QUALITY:  ## ############################################################

.PHONY: format
format:  ## perform ruff formatting
	uv run ruff format $(pkg_src) $(tests_src)

.PHONY: style
style: format  ## perform code style format

.PHONY: lint
lint:  ## check style with ruff
	uv run ruff check --fix $(pkg_src) $(tests_src)

.PHONY: ty
ty:  ## check type hint annotations
	uv run ty check $(pkg_src)

.PHONY: pre-commit-install
pre-commit-install:  ## install pre-commit hooks
	uv run pre-commit install

################################################################################
# Clean \
CLEAN:  ## ############################################################
.PHONY: clean
clean: clean-build clean-pyc  ## remove all build, test, coverage and Python artifacts

.PHONY: clean-build
clean-build: ## remove build artifacts
	rm -fr build/
	rm -fr dist/
	rm -fr .eggs/
	find . \( -path ./env -o -path ./venv -o -path ./.env -o -path ./.venv \) -prune -o -name '*.egg-info' -exec rm -fr {} +
	find . \( -path ./env -o -path ./venv -o -path ./.env -o -path ./.venv \) -prune -o -name '*.egg' -exec rm -f {} +

.PHONY: clean-pyc
clean-pyc: ## remove Python file artifacts
	find . -name '*.pyc' -exec rm -f {} +
	find . -name '*.pyo' -exec rm -f {} +
	find . -name '*~' -exec rm -f {} +
	find . -name '__pycache__' -exec rm -fr {} +


################################################################################
# Misc \
MISC:  ## ############################################################
define PRINT_HELP_PYSCRIPT
import re, sys

for line in sys.stdin:
	match = re.match(r'^([a-zA-Z0-9_-]+):.*?## (.*)$$', line)
	if match:
		target, help = match.groups()
		print("\033[36m%-20s\033[0m %s" % (target, help))
endef
export PRINT_HELP_PYSCRIPT

.PHONY: help
help:
	@uv run python -c "$$PRINT_HELP_PYSCRIPT" < $(MAKEFILE_LIST)
