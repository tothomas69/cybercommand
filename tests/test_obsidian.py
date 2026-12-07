import pytest

from cybernet.config import RuntimeConfig
from cybernet.integrations.obsidian import GitError, Vault, safe_filename

from .conftest import set_cfg


def test_vault_defaults_are_not_guesses():
	cfg = RuntimeConfig().obsidian
	assert cfg.repo_url == "" and cfg.git_username == ""


async def test_clone_without_repo_url_says_what_is_missing(app):
	with pytest.raises(GitError, match="Vault repo URL is not set"):
		await Vault(app).ensure()


def test_safe_filename():
	assert safe_filename('a/b: "c"?') == "a b c"
	assert safe_filename("   ") == "note"


def test_same_repo_ignores_credentials_case_and_suffix():
	from cybernet.integrations.obsidian import same_repo

	assert same_repo(
		"https://user:tok@Gitea.example.com/homelab/obsidian.git",
		"https://gitea.example.com/homelab/obsidian/",
	)
	assert not same_repo(
		"https://gitea.example.com/homelab/obsidian.git",
		"http://10.0.0.252:3000/homelab/vault.git",
	)


async def _clone_from(app, tmp_path):
	import subprocess

	src = tmp_path / "src.git"
	subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(src)], check=True)
	work = tmp_path / "work"
	subprocess.run(["git", "clone", "-q", str(src), str(work)], check=True)
	(work / "a.md").write_text("hi")
	for cmd in (
		["add", "."],
		["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x"],
		["push", "-q", "origin", "HEAD:main"],
	):
		subprocess.run(["git", *cmd], cwd=work, check=True)
	subprocess.run(
		["git", "clone", "-q", str(src), str(app.settings.data_dir / "vault")], check=True
	)
	return src


async def test_existing_clone_from_another_repo_fails_the_test(app, tmp_path):
	await _clone_from(app, tmp_path)
	set_cfg(app, "obsidian", repo_url="http://10.0.0.252:3000/homelab/vault.git")
	with pytest.raises(GitError, match="comes from"):
		await Vault(app).ensure()


async def test_existing_clone_from_the_same_repo_pulls(app, tmp_path):
	src = await _clone_from(app, tmp_path)
	set_cfg(app, "obsidian", repo_url=f"file://{src}")
	await Vault(app).ensure()


async def test_obsidian_test_fails_while_turned_off(app, tmp_path):
	from cybernet.api.routes import run_test

	src = await _clone_from(app, tmp_path)
	set_cfg(app, "obsidian", repo_url=f"file://{src}", enabled=False)

	class S:
		pass

	s = S()
	s.app, s.notes, s.collectors = app, Vault(app), {}
	out = await run_test(s, "obsidian")
	assert not out["ok"] and "turned off" in out["error"]
	set_cfg(app, "obsidian", enabled=True)
	assert (await run_test(s, "obsidian"))["ok"]
