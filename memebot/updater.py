"""Self-update from a public GitHub repository.

Every few minutes the bot reads one small file from the repository (memebot/VERSION). If the number
there is higher than its own, it downloads the code, checks it, swaps it in and restarts itself.

Safety rules (each one is tested):
  * only the `memebot/` folder and `requirements.txt` are ever replaced: never `.env`, `config.yaml`
    or the database, so keys, settings and trade history are untouched;
  * only a HIGHER version is installed, so an old copy can never be put back;
  * the download is checked before anything is replaced: every file must be valid Python and the
    new bot must be able to start with your real settings. If any check fails, nothing changes;
  * the version it replaced is kept next to it as `memebot.previous`;
  * in real-money mode nothing is installed while the bot is running (see Engine.update_cycle).

Set UPDATE_REPO=off in .env to switch updates off, or UPDATE_REPO=owner/name to use another repository.
"""
from __future__ import annotations

import io
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any, Callable

from .config import ROOT

DEFAULT_REPO = "qevybusiness/memebot"
BRANCH = "main"
MAX_DOWNLOAD = 25 * 1024 * 1024
MAX_UNPACKED = 80 * 1024 * 1024
MAX_FILES = 2000
_REPO = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}/[A-Za-z0-9_.-]{1,100}$")
_VERSION = re.compile(r"^\d{1,6}(\.\d{1,6}){0,5}$")

# Run in a separate process from the freshly downloaded copy: can the new bot start with the real settings?
_SMOKE = ("import sys\n"
          "from memebot.config import load\n"
          "from memebot.orchestrator import Engine\n"
          "import memebot.web, memebot.updater\n"
          "cfg, secrets = load(sys.argv[1], sys.argv[2])\n"
          "cfg['database'] = sys.argv[3]\n"
          "Engine(cfg, secrets)\n"
          "print('SMOKE-OK')\n")


class UpdateError(Exception):
    pass


def parse_version(text: Any) -> tuple[int, ...] | None:
    s = str(text or "").strip()
    return tuple(int(p) for p in s.split(".")) if _VERSION.match(s) else None


def current_version(root: Path = ROOT) -> str:
    try:
        return (Path(root) / "memebot" / "VERSION").read_text(encoding="utf-8").strip()
    except OSError:
        return "0"


def _http_get(url: str, limit: int) -> bytes:
    import requests
    with requests.get(url, timeout=30, stream=True, headers={"User-Agent": "memebot-updater"}) as r:
        if r.status_code != 200:
            raise UpdateError(f"HTTP {r.status_code}")
        out = io.BytesIO()
        for chunk in r.iter_content(65536):
            out.write(chunk)
            if out.tell() > limit:
                raise UpdateError("download is too large")
        return out.getvalue()


def _run(cmd: list[str], cwd: str, timeout: int) -> tuple[int, str]:
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    p = subprocess.run(cmd, cwd=cwd, timeout=timeout, capture_output=True, text=True, env=env)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


class Updater:
    def __init__(self, repo: str | None = None, root: Path = ROOT, fetch: Callable[[str, int], bytes] | None = None,
                 run: Callable[[list[str], str, int], tuple[int, str]] | None = None, branch: str = BRANCH):
        self.root = Path(root)
        raw = (os.environ.get("UPDATE_REPO", "") if repo is None else repo).strip() or DEFAULT_REPO
        self.repo = raw if _REPO.match(raw) else ""
        # A developer's copy (it has the tests or a git folder beside it) must never overwrite itself.
        self.dev_copy = (self.root / ".git").exists() or (self.root / "tests").exists()
        self.enabled = bool(self.repo) and not self.dev_copy
        self.off_reason = ("" if self.enabled else "this is a developer copy" if self.dev_copy and self.repo
                           else "switched off in .env" if raw.lower() in ("off", "none", "no", "false") else "UPDATE_REPO is not a valid owner/name")
        self.branch, self._fetch, self._run = branch, fetch or _http_get, run or _run
        self.last_check: float | None = None
        self.last_error = ""
        self.available: str | None = None       # a newer version that has been seen but not installed
        self.failed: str | None = None          # a version that failed its checks: not tried again

    # ------------------------------------------------------------------ looking
    def remote_version(self) -> str:
        url = f"https://raw.githubusercontent.com/{self.repo}/{self.branch}/memebot/VERSION"
        text = self._fetch(url, 200).decode("utf-8", "replace").strip()
        if parse_version(text) is None:
            raise UpdateError("the version file in the repository is not a version number")
        return text

    def newer(self, remote: str) -> bool:
        r, c = parse_version(remote), parse_version(current_version(self.root)) or (0,)
        return r is not None and r > c

    # ------------------------------------------------------------------ fetching + checking
    def stage(self, version: str) -> Path:
        """Download `version`, unpack only what may be replaced, check it. Returns the folder holding
        the checked copy. Raises UpdateError (and leaves nothing behind) if anything is wrong."""
        data = self._fetch(f"https://codeload.github.com/{self.repo}/zip/refs/heads/{self.branch}", MAX_DOWNLOAD)
        staging = Path(tempfile.mkdtemp(prefix=".update-", dir=self.root))
        try:
            self._unpack(data, staging)
            got = current_version(staging)
            if got != version:
                raise UpdateError(f"expected version {version} but the download is {got}")
            self._check(staging)
            return staging
        except UpdateError:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        except Exception as e:
            shutil.rmtree(staging, ignore_errors=True)
            raise UpdateError(f"{type(e).__name__}: {e}"[:300]) from e

    @staticmethod
    def _unpack(data: bytes, staging: Path) -> None:
        try:
            z = zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile:
            raise UpdateError("the download is not a zip file") from None
        infos = z.infolist()
        if len(infos) > MAX_FILES or sum(i.file_size for i in infos) > MAX_UNPACKED:
            raise UpdateError("the download is too large")
        n = 0
        for i in infos:
            parts = i.filename.replace("\\", "/").split("/")
            rel = parts[1:]                                   # GitHub wraps everything in one top folder
            if i.is_dir() or not rel or not rel[-1]:
                continue
            if not (rel[0] == "memebot" and len(rel) > 1) and rel != ["requirements.txt"]:
                continue                                      # anything else in the repository is ignored
            if any(p in ("", ".", "..") or ":" in p for p in rel) or (i.external_attr >> 16) & 0o170000 == 0o120000:
                raise UpdateError("the download contains an unsafe file path")
            dest = staging.joinpath(*rel)
            if staging.resolve() not in dest.resolve().parents:
                raise UpdateError("the download contains an unsafe file path")
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(z.read(i))
            n += 1
        if not (staging / "memebot" / "orchestrator.py").exists() or not (staging / "requirements.txt").exists():
            raise UpdateError("the download does not look like the bot")

    def _check(self, staging: Path) -> None:
        for py in (staging / "memebot").rglob("*.py"):
            try:
                compile(py.read_text(encoding="utf-8"), str(py), "exec")
            except (SyntaxError, ValueError, UnicodeDecodeError) as e:
                raise UpdateError(f"{py.name} is not valid Python: {e}"[:300]) from None
        new_req, old = (staging / "requirements.txt").read_text(encoding="utf-8"), self.root / "requirements.txt"
        if not old.exists() or old.read_text(encoding="utf-8").split() != new_req.split():
            cmd = [sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check", "-U"]
            if (self.root / ".local").is_dir():       # hosting panels (Wispbyte / Pterodactyl) keep packages in ./.local
                cmd += ["--prefix", str(self.root / ".local")]
            code, out = self._run(cmd + ["-r", "requirements.txt"], str(staging), 900)
            if code != 0:
                raise UpdateError("could not install what the new version needs: " + out.strip()[-200:])
        fd, tmp_db = tempfile.mkstemp(prefix="smoke-", suffix=".db", dir=staging)
        os.close(fd)
        code, out = self._run([sys.executable, "-c", _SMOKE, str(self.root / "config.yaml"), str(self.root / ".env"), tmp_db], str(staging), 180)
        for leftover in staging.glob("smoke-*"):
            leftover.unlink(missing_ok=True)
        shutil.rmtree(staging / "models", ignore_errors=True)
        if code != 0 or "SMOKE-OK" not in out:
            raise UpdateError("the new version could not start: " + out.strip()[-200:])

    # ------------------------------------------------------------------ swapping
    def install(self, staging: Path) -> None:
        """Swap the checked copy in. The version being replaced is kept as memebot.previous."""
        live, prev = self.root / "memebot", self.root / "memebot.previous"
        shutil.rmtree(prev, ignore_errors=True)
        try:
            os.replace(live, prev)
        except OSError as e:
            shutil.rmtree(staging, ignore_errors=True)
            raise UpdateError(f"could not move the current version aside: {e}"[:300]) from None
        try:
            os.replace(staging / "memebot", live)
        except OSError as e:
            os.replace(prev, live)                            # put the old one straight back
            shutil.rmtree(staging, ignore_errors=True)
            raise UpdateError(f"could not put the new version in place: {e}"[:300]) from None
        try:
            os.replace(staging / "requirements.txt", self.root / "requirements.txt")
        except OSError:
            pass
        shutil.rmtree(staging, ignore_errors=True)

    @staticmethod
    def restart() -> None:
        """Replace this process with a fresh one running the new code."""
        sys.stdout.flush()
        os.execv(sys.executable, [sys.executable, *sys.argv])
