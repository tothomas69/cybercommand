"""Cybernet Command: homelab orchestrator, HUD and console."""

from importlib.metadata import PackageNotFoundError, version

try:
	# The version from pyproject.toml, as installed (Docker image or `uv sync`).
	__version__ = version("cybernet-command")
except PackageNotFoundError:  # running from a bare source tree
	__version__ = "dev"
