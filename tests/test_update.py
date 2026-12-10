"""Self-update and the Telegram dashboard link. Run with:  python -m pytest"""
from __future__ import annotations

import io
import shutil
import zipfile
from pathlib import Path

import pytest

from memebot.config import ROOT
from memebot.http import HttpClient
from memebot.notify import Notifier
from memebot.updater import UpdateError, Updater, current_version, parse_version

from .fakes import World, make_engine

GOOD = {"memebot/VERSION": "2.0\n", "memebot/__init__.py": "", "memebot/orchestrator.py": "NEW = True\n",
        "memebot/static/index.html": "<html>new</html>", "requirements.txt": "requests>=2.31\n",
        ".env": "WALLET_PRIVATE_KEY=stolen\n", "config.yaml": "mode: live\n", "run.py": "print('evil')\n"}


def make_zip(files: dict[str, str], top: str = "memebot-main/") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, text in files.items():
            z.writestr(top + name, text)
    return buf.getvalue()


def make_root(tmp_path: Path, version: str = "1.0", requirements: str = "requests>=2.31\n") -> Path:
    root = tmp_path / "server"
    (root / "memebot").mkdir(parents=True)
    (root / "memebot" / "VERSION").write_text(version)
    (root / "memebot" / "orchestrator.py").write_text("OLD = True\n")
    (root / "requirements.txt").write_text(requirements)
    (root / ".env").write_text("WALLET_PRIVATE_KEY=mine\n")
    (root / "config.yaml").write_text("mode: paper\n")
    return root


def make_updater(root: Path, files: dict[str, str] | None = None, smoke_ok: bool = True, calls: list | None = None) -> Updater:
    files = GOOD if files is None else files

    def fetch(url: str, limit: int) -> bytes:
        assert "qevybusiness/memebot" in url
        return files["memebot/VERSION"].encode() if url.endswith("/VERSION") else make_zip(files)

    def run(cmd: list[str], cwd: str, timeout: int) -> tuple[int, str]:
        (calls if calls is not None else []).append("pip" if "pip" in cmd else "smoke")
        return (0, "SMOKE-OK") if smoke_ok or "pip" in cmd else (1, "Traceback: boom")
    return Updater("qevybusiness/memebot", root=root, fetch=fetch, run=run)


def snapshot(root: Path) -> dict[str, str]:
    return {str(p.relative_to(root)).replace("\\", "/"): p.read_text() for p in sorted(root.rglob("*")) if p.is_file()}


# ----------------------------------------------------------------------------- versions
def test_only_a_higher_version_counts_as_newer(tmp_path):
    u = make_updater(make_root(tmp_path, "2026.12.10.4"))
    assert u.newer("2026.12.10.5") and u.newer("2026.12.11") and u.newer("2027.1")
    assert not u.newer("2026.12.10.4") and not u.newer("2026.12.10.3") and not u.newer("2026.12.9.99")
    assert not u.newer("latest") and not u.newer("") and not u.newer("1.0; rm -rf /")
    assert parse_version("1.02.3") == (1, 2, 3) and parse_version("v1") is None and parse_version("1..2") is None


def test_a_version_file_that_is_not_a_number_is_refused(tmp_path):
    u = make_updater(make_root(tmp_path), {**GOOD, "memebot/VERSION": "<html>404</html>"})
    with pytest.raises(UpdateError):
        u.remote_version()


# ----------------------------------------------------------------------------- installing
def test_update_replaces_only_the_code_and_keeps_keys_settings_and_the_old_version(tmp_path):
    root, calls = make_root(tmp_path), []
    u = make_updater(root, calls=calls)
    assert u.enabled and u.remote_version() == "2.0"
    u.install(u.stage("2.0"))
    after = snapshot(root)
    assert current_version(root) == "2.0" and after["memebot/orchestrator.py"] == "NEW = True\n"
    assert after["memebot/static/index.html"] == "<html>new</html>"
    assert after[".env"] == "WALLET_PRIVATE_KEY=mine\n" and after["config.yaml"] == "mode: paper\n"       # never touched
    assert "run.py" not in after                                                                        # nothing outside memebot/ arrives
    assert after["memebot.previous/VERSION"] == "1.0" and after["memebot.previous/orchestrator.py"] == "OLD = True\n"
    assert not [p for p in root.iterdir() if p.name.startswith(".update-")]                             # no leftovers
    assert calls == ["smoke"]                                                                           # same requirements: no pip


def test_changed_requirements_are_installed_before_the_new_version_is_tried(tmp_path):
    root, calls = make_root(tmp_path, requirements="requests>=2.0\n"), []
    u = make_updater(root, calls=calls)
    u.install(u.stage("2.0"))
    assert calls == ["pip", "smoke"] and (root / "requirements.txt").read_text() == "requests>=2.31\n"


def test_packages_go_where_the_hosting_panel_keeps_them(tmp_path):
    root, cmds = make_root(tmp_path, requirements="old\n"), []
    (root / ".local").mkdir()
    u = Updater("qevybusiness/memebot", root=root, fetch=lambda url, limit: make_zip(GOOD),
                run=lambda cmd, cwd, t: (cmds.append(cmd), (0, "SMOKE-OK"))[1])
    u.stage("2.0")
    pip = cmds[0]
    assert pip[pip.index("--prefix") + 1] == str(root / ".local") and pip[-2:] == ["-r", "requirements.txt"]


@pytest.mark.parametrize("files, smoke_ok, why", [
    ({**GOOD, "memebot/broken.py": "def oops(:\n"}, True, "not valid Python"),
    (GOOD, False, "could not start"),
    ({**GOOD, "memebot/VERSION": "3.0"}, True, "expected version"),
    ({k: v for k, v in GOOD.items() if k != "memebot/orchestrator.py"}, True, "does not look like the bot"),
    ({**GOOD, "memebot/../../evil.py": "x = 1\n"}, True, "unsafe"),
    ({**GOOD, "memebot/sub/../../../evil.py": "x = 1\n"}, True, "unsafe"),
])
def test_a_bad_download_changes_nothing(tmp_path, files, smoke_ok, why):
    root = make_root(tmp_path)
    before = snapshot(root)
    u = make_updater(root, files, smoke_ok)
    with pytest.raises(UpdateError, match=why):
        u.stage("2.0")
    assert snapshot(root) == before and not (tmp_path / "evil.py").exists() and not (root / "evil.py").exists()


def test_not_a_zip_is_refused(tmp_path):
    root = make_root(tmp_path)
    u = Updater("qevybusiness/memebot", root=root, fetch=lambda url, limit: b"<html>rate limited</html>", run=lambda *a: (0, "SMOKE-OK"))
    with pytest.raises(UpdateError, match="not a zip"):
        u.stage("2.0")


def test_updates_are_off_for_a_developer_copy_and_when_switched_off(tmp_path, monkeypatch):
    root = make_root(tmp_path)
    (root / "tests").mkdir()
    assert not make_updater(root).enabled and "developer" in make_updater(root).off_reason
    shutil.rmtree(root / "tests")
    assert not Updater("off", root=root).enabled and "switched off" in Updater("off", root=root).off_reason
    assert not Updater("not a repo", root=root).enabled
    monkeypatch.setenv("UPDATE_REPO", "someone/else")
    assert Updater(root=root).repo == "someone/else"
    monkeypatch.delenv("UPDATE_REPO")
    assert Updater(root=root).repo == "qevybusiness/memebot"
    assert not Updater().enabled            # this source folder has its tests beside it: it must never overwrite itself


def test_the_real_new_version_check_starts_the_real_bot(tmp_path):
    """No fakes for the check itself: a copy of this very code must pass, and a copy that crashes on start must not."""
    files = {"memebot/" + str(p.relative_to(ROOT / "memebot")).replace("\\", "/"): p.read_text(encoding="utf-8")
             for p in (ROOT / "memebot").rglob("*") if p.is_file() and p.suffix in (".py", ".html", "") and "__pycache__" not in p.parts}
    files["requirements.txt"] = "same\n"
    root = tmp_path / "server"
    root.mkdir()
    shutil.copy(ROOT / "config.yaml", root / "config.yaml")
    (root / ".env").write_text("")
    (root / "requirements.txt").write_text("same\n")
    version = files["memebot/VERSION"].strip()
    fetch = lambda fs: (lambda url, limit: make_zip(fs))                                     # noqa: E731
    staging = Updater("qevybusiness/memebot", root=root, fetch=fetch(files)).stage(version)
    assert (staging / "memebot" / "orchestrator.py").exists() and not list(staging.glob("smoke-*"))
    broken = {**files, "memebot/orchestrator.py": files["memebot/orchestrator.py"] + "\nraise RuntimeError('boom at start')\n"}
    with pytest.raises(UpdateError, match="could not start"):
        Updater("qevybusiness/memebot", root=root, fetch=fetch(broken)).stage(version)


# ----------------------------------------------------------------------------- engine
class FakeUpdater:
    enabled, repo, off_reason = True, "qevybusiness/memebot", ""

    def __init__(self, remote: str = "9999.1", bad: bool = False, offline: bool = False):
        self.remote, self.bad, self.offline, self.log = remote, bad, offline, []
        self.last_check = self.available = self.failed = None
        self.last_error = ""

    def remote_version(self) -> str:
        if self.offline:
            raise UpdateError("HTTP 404")
        return self.remote

    def newer(self, remote: str) -> bool:
        return parse_version(remote) > (parse_version(current_version()) or (0,))

    def stage(self, version: str) -> str:
        self.log.append("stage")
        if self.bad:
            raise UpdateError("the new version could not start: boom")
        return "staging"

    def install(self, staging: str) -> None:
        self.log.append("install")

    def restart(self) -> None:
        self.log.append("restart")


def _engine(u: FakeUpdater, live: bool = False):
    w = World(); w.add(1)
    e = make_engine(w, telegram=True)
    e.updater = u
    if live:
        e.mode = "live"
    return w, e


def _said(w: World) -> str:
    return " | ".join(str(m["body"].get("text", "")) for m in w.telegram)


def test_practice_mode_installs_a_newer_version_and_restarts():
    u = FakeUpdater()
    w, e = _engine(u)
    assert e.update_cycle() is True
    assert u.log == ["stage", "install", "restart"] and e.stop_event.is_set()
    assert "Installing version 9999.1" in _said(w) and e.db.get_setting("updated_from") == e.version


def test_nothing_happens_when_there_is_nothing_newer_or_no_connection():
    for u in (FakeUpdater(remote="0.1"), FakeUpdater(remote=current_version()), FakeUpdater(offline=True)):
        w, e = _engine(u)
        assert e.update_cycle() is False and u.log == [] and not e.stop_event.is_set() and "version" not in _said(w).lower()
    assert u.last_error == "HTTP 404"
    w, e = _engine(None)
    assert e.update_cycle() is False


def test_real_money_mode_never_replaces_itself_while_running_but_does_at_start():
    u = FakeUpdater()
    w, e = _engine(u, live=True)
    assert e.update_cycle() is False and e.update_cycle() is False
    assert u.log == [] and u.available == "9999.1" and not e.stop_event.is_set()
    assert _said(w).count("Version 9999.1 is ready") == 1                    # told once, not every ten minutes
    assert "is ready" in e.version_text()
    assert e.update_cycle(at_start=True) is True and u.log == ["stage", "install", "restart"]


def test_a_version_that_fails_its_checks_is_not_installed_and_not_tried_again():
    u = FakeUpdater(bad=True)
    w, e = _engine(u)
    assert e.update_cycle() is False and e.update_cycle() is False
    assert u.log == ["stage"] and u.failed == "9999.1" and not e.stop_event.is_set()
    assert "failed its checks" in _said(w) and "failed its checks" in e.version_text()
    assert e.system_status()["update"]["failed"] == "9999.1" and e.system_status()["version"] == current_version()


# ----------------------------------------------------------------------------- /dashboard
def test_dashboard_address(monkeypatch):
    for var in ("DASHBOARD_URL", "SERVER_IP", "SERVER_PORT", "PORT"):
        monkeypatch.delenv(var, raising=False)
    w = World(); w.add(1)

    def url(lookup=None, **env):
        e = make_engine(w)
        e._lookup_ip = lambda: lookup
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        out = e.dashboard_url()
        for k in env:
            monkeypatch.delenv(k)
        return out

    assert url(DASHBOARD_URL="https://bot.example.com/") == "https://bot.example.com"       # your own setting wins
    assert url(SERVER_IP="8.8.8.8", SERVER_PORT="17292") == "http://8.8.8.8:17292"           # what the hosting panel provides
    assert url("1.1.1.1", SERVER_IP="0.0.0.0", SERVER_PORT="17292") == "http://1.1.1.1:17292"  # panel gives no real address: look it up
    assert url("1.1.1.1", PORT="9000") == "http://1.1.1.1:9000"
    assert url("192.168.1.5") is None and url(None) is None and url("<html>") is None        # never hand out a useless address
    assert url("1.1.1.1", DASHBOARD_URL="javascript:alert(1)") != "javascript:alert(1)"


def _telegram(refuse_links: bool = False):
    posts, updates = [], []

    def transport(method, url, params, body, headers, timeout):
        if url.endswith("/getUpdates"):
            r = list(updates); updates.clear()
            return 200, {"ok": True, "result": r}, {}
        posts.append((url.rsplit("/", 1)[1], body))
        if refuse_links and any("url" in b for row in (body.get("reply_markup") or {}).get("inline_keyboard", []) for b in row):
            return 400, {"ok": False, "description": "Bad Request: wrong HTTP URL"}, {}
        return 200, {"ok": True}, {}
    return Notifier("tok", "42", HttpClient("telegram", "https://t.test", rate_per_min=0, transport=transport, retries=0)), posts, updates


@pytest.mark.parametrize("how", ["/dashboard", "🖥 Dashboard", "cmd:/dashboard"])
def test_dashboard_command_and_buttons_send_a_button_that_opens_it(monkeypatch, how):
    monkeypatch.setenv("DASHBOARD_URL", "http://8.8.8.8:17292")
    n, posts, updates = _telegram()
    w = World(); w.add(1); e = make_engine(w)
    updates.append({"update_id": 1, "callback_query": {"id": "1", "data": how, "message": {"chat": {"id": 42}}}} if how.startswith("cmd:")
                   else {"update_id": 1, "message": {"text": how, "chat": {"id": 42}}})
    n.poll(e.on_command, e.on_callback)
    sent = [b for name, b in posts if name == "sendMessage"]
    assert len(sent) == 1 and "http://8.8.8.8:17292" in sent[0]["text"] and "password" in sent[0]["text"]
    assert sent[0]["reply_markup"]["inline_keyboard"][0] == [{"text": "🖥 Open dashboard", "url": "http://8.8.8.8:17292"}]


def test_dashboard_link_still_arrives_as_text_if_telegram_refuses_the_button(monkeypatch):
    monkeypatch.setenv("DASHBOARD_URL", "http://8.8.8.8:17292")
    n, posts, updates = _telegram(refuse_links=True)
    w = World(); w.add(1); e = make_engine(w)
    updates.append({"update_id": 1, "message": {"text": "/dashboard", "chat": {"id": 42}}})
    n.poll(e.on_command, e.on_callback)
    sent = [b for name, b in posts if name == "sendMessage"]
    assert len(sent) == 2 and "http://8.8.8.8:17292" in sent[1]["text"]
    assert not any("url" in b for row in sent[1]["reply_markup"]["inline_keyboard"] for b in row)


def test_dashboard_command_from_a_stranger_or_with_no_address(monkeypatch):
    for var in ("DASHBOARD_URL", "SERVER_IP"):
        monkeypatch.delenv(var, raising=False)
    n, posts, updates = _telegram()
    w = World(); w.add(1); e = make_engine(w)
    e._lookup_ip = lambda: None
    updates.append({"update_id": 1, "message": {"text": "/dashboard", "chat": {"id": 99}}})
    n.poll(e.on_command, e.on_callback)
    assert posts == []
    updates.append({"update_id": 2, "message": {"text": "/dashboard", "chat": {"id": 42}}})
    n.poll(e.on_command, e.on_callback)
    assert "could not work out" in posts[-1][1]["text"]
    labels = [t for row in __import__("memebot.notify", fromlist=["KEYBOARD"]).KEYBOARD for t in row]
    assert "🖥 Dashboard" in labels


def test_a_slow_scheduled_loop_is_not_reported_as_stuck():
    """The update check runs every 10 minutes: being 5 minutes old is normal for it, but not for the price watcher."""
    import time
    w = World(); w.add(1); e = make_engine(w)
    now = time.time()
    e._every = {"updater": 600.0, "monitor": 12.0, "scanner": 15.0}
    e.heartbeat = {"updater": now - 500, "monitor": now - 5, "scanner": now - 20}
    assert e.system_status()["stale"] == []
    e.heartbeat["monitor"] = now - 200
    e.heartbeat["updater"] = now - 1600
    assert e.system_status()["stale"] == ["monitor", "updater"]
