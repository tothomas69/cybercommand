# Registry host and namespace for images, e.g. make push REGISTRY=registry.example.com/cybernet
REGISTRY ?=
VERSION  ?= $(shell grep -m1 '^version' pyproject.toml | cut -d'"' -f2)
IMAGE    := $(REGISTRY)/cybernet-command
# Most servers are amd64. Set PLATFORM=linux/arm64 for ARM hosts.
PLATFORM ?= linux/amd64

.PHONY: dev demo test lint image push voice-image release require-registry

dev:            ## run locally against your own services (configure in /config)
	uv run cybernet

demo:           ## run locally with synthetic data
	CYBERNET_DEMO=true uv run cybernet

test:
	uv run pytest -q
	cd voice && uv run pytest -q

lint:
	uv run ruff check src tests
	uv run ruff format --check src tests

require-registry:
	@test -n "$(REGISTRY)" || { echo "set REGISTRY, e.g. make $(MAKECMDGOALS) REGISTRY=registry.example.com/cybernet"; exit 1; }

image: require-registry
	docker build --platform $(PLATFORM) -t $(IMAGE):$(VERSION) .

push: image
	docker push $(IMAGE):$(VERSION)

voice-image: require-registry
	docker build --platform $(PLATFORM) -t $(REGISTRY)/cybernet-voice:$(VERSION) voice

# Releases only ever come from main: CI builds whatever commit the tag points at, so a
# tag on a feature branch would ship code main lacks.
release:        ## tag v$(VERSION) on main and push it; CI builds and pushes the images
	@test "$$(git rev-parse --abbrev-ref HEAD)" = main || { echo "release from main only (on $$(git rev-parse --abbrev-ref HEAD)): merge your branch first"; exit 1; }
	@git diff --quiet && git diff --cached --quiet || { echo "commit your changes first"; exit 1; }
	@git fetch -q origin main --tags
	@git merge-base --is-ancestor origin/main HEAD || { echo "main is behind origin/main: git pull --ff-only first"; exit 1; }
	@git rev-parse -q --verify "refs/tags/v$(VERSION)" >/dev/null && { echo "v$(VERSION) already tagged: bump version in pyproject.toml"; exit 1; } || true
	git push origin main
	git tag -a "v$(VERSION)" -m "Release $(VERSION)"
	git push origin "v$(VERSION)"
