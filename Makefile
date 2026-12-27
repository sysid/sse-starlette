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

.PHONY: bump-major
bump-major:  ## open a release PR for the next major version
	@$(MAKE) release-pr PART=major

.PHONY: bump-minor
bump-minor:  ## open a release PR for the next minor version
	@$(MAKE) release-pr PART=minor

.PHONY: bump-patch
bump-patch:  ## open a release PR for the next patch version
	@$(MAKE) release-pr PART=patch

.PHONY: release-pr
# The PR description is the release notes GitHub would generate now, to show what is about to ship.
# --fill alone leaves it empty, because the bump commit has no body.
release-pr:
	@test -n "$(PART)" || { echo "use make bump-major, bump-minor or bump-patch"; exit 1; }
	@git diff --quiet HEAD || { echo "commit or stash your changes first"; exit 1; }
	git switch main && git pull --ff-only
	git switch -c "release/v$$(bump-my-version show --increment $(PART) new_version)"
	bump-my-version bump --commit --no-tag $(PART)
	git push -u origin HEAD
	notes="$$(gh api "repos/{owner}/{repo}/releases/generate-notes" \
		-f tag_name="v$$(cat VERSION)" -f target_commitish=main --jq .body)" && \
	gh pr create --base main --fill --body "$$notes"

.PHONY: release
# Tag the merge commit of the release PR, not HEAD: another PR may have been merged after the
# bump, and its changes belong in the next release.
# Tag only after a green build: the tag publishes, release.yml runs no tests, and PyPI does not
# accept the same file twice.
release:  ## after the merge: tag the release PR's merge commit, GH Actions publishes
	git switch main && git pull --ff-only
	@v="v$$(cat VERSION)"; \
	sha="$$(gh pr view "release/$$v" --json mergeCommit --jq '.mergeCommit.oid // empty')"; \
	test -n "$$sha" || { echo "release/$$v is not merged"; exit 1; }; \
	conclusion="$$(gh run list --workflow build.yml --commit "$$sha" --event push --limit 1 \
		--json conclusion --jq '.[].conclusion')"; \
	test "$$conclusion" = success || { \
		echo "build on $$sha is not green: $${conclusion:-pending}"; exit 1; }; \
	gh release create "$$v" --target "$$sha" --generate-notes

# Disabled: a manual upload skips the green build check in `make release`. Kept as a fallback in
# case Trusted Publishing is not available.
# .PHONY: publish
# publish:  ## (fallback) manual PyPI upload via twine
# 	@echo "upload to Pypi"
# 	uv run twine upload --verbose dist/*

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
