"""Run once as root with --install. The timer uses a pinned, root-owned copy."""

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

REPOSITORY = "zentrotechnologies/ev_automobile"
REMOTE = f"https://github.com/{REPOSITORY}.git"
APP = Path("/django/ev_automobile")
ROOT = Path("/opt/ev-automobile")
CURRENT = ROOT / "current"
INITIAL = ROOT / "initial"
RELEASES = ROOT / "releases"
SERVICE = "ev_automobile.service"
TIMER = "ev-update.timer"
DOMAIN = "ev-automobiles.zentrotechnologies.com"
UNITS = Path("/etc/systemd/system")
DROPIN = UNITS / f"{SERVICE}.d/50-ev-release.conf"
WORKFLOW = ".github/workflows/ev-ci.yml"


def run(*args, cwd="/", capture=False, **kwargs):
    if capture:
        kwargs.update(stdout=subprocess.PIPE, text=True)
    result = subprocess.run(
        args,
        cwd=cwd,
        check=True,
        **kwargs,
    )
    if capture:
        return result.stdout.strip()


def git(*args):
    return run("git", "-C", APP, *args, capture=True, timeout=90)


def tip():
    commit = git("ls-remote", "--exit-code", REMOTE, "refs/heads/main").split()[0]
    if not re.fullmatch("[0-9a-f]{40}", commit):
        raise ValueError("Unexpected branch reference")
    return commit


def passed(runs, sha):
    matching = [
        r
        for r in runs
        if r["head_sha"] == sha
        and r["head_branch"] == "main"
        and r["path"] == WORKFLOW
        and r["event"] in ("push", "workflow_dispatch")
        and (r.get("head_repository") or {}).get("full_name") == REPOSITORY
    ]
    if not matching:
        return False
    last = max(matching, key=lambda r: r["id"])
    return last["status"] == "completed" and last["conclusion"] == "success"


def approved(sha):
    url = (
        f"https://api.github.com/repos/{REPOSITORY}/actions/workflows/"
        f"ev-ci.yml/runs?branch=main&head_sha={sha}"
    )
    with urllib.request.urlopen(url, timeout=20) as response:
        return passed(json.load(response)["workflow_runs"], sha)


def healthy():
    req = urllib.request.Request(
        "http://127.0.0.1:8016/api/home", headers={"Host": DOMAIN}
    )
    try:
        try:
            reply = urllib.request.urlopen(req, timeout=3)
        except urllib.error.HTTPError as exc:
            reply = exc
        with reply:
            if (
                reply.code not in (200, 401)
                or reply.headers.get("WWW-Authenticate") != "Bearer"
            ):
                return False
            result = json.load(reply)["response"]
            return (
                result["n"] == 0
                and result["status"] == "error"
                and (reply.code == 401 or result["code"] == 401)
            )
    except (OSError, ValueError, KeyError, TypeError):
        return False


def restart():
    run("systemctl", "restart", SERVICE)
    for _ in range(20):
        time.sleep(1)
        if healthy():
            return
    raise RuntimeError("EV API failed its local authentication health check")


def link(target, name):
    temporary = name.with_name(name.name + ".next")
    temporary.symlink_to(target)
    temporary.replace(name)


def publish(release):
    previous = CURRENT.resolve(strict=True)
    link(release, CURRENT)
    try:
        restart()
    except BaseException:
        print("Restoring previous application", previous, flush=True)
        link(previous, CURRENT)
        restart()
        raise


def unpack(sha, web):
    with tempfile.TemporaryFile() as archive:
        run("git", "-C", APP, "archive", "--format=tar", sha, stdout=archive)
        archive.seek(0)
        web("tar", "--no-same-owner", "-xf", "-", stdin=archive)


def build(sha):
    # Only this supervisor runs as root. Never run repository Python or pip as root.
    release = Path(tempfile.mkdtemp(prefix=sha[:12] + "-", dir=RELEASES))
    release.chmod(0o755)
    app, env = release / "app", release / "venv"
    for path in (app, env):
        run("install", "-d", "-o", "www-data", "-g", "www-data", "-m", "755", path)

    def web(*args, **kwargs):
        return run(
            "runuser",
            "-u",
            "www-data",
            "--",
            "env",
            "-i",
            "PATH=/usr/local/bin:/usr/bin:/bin",
            "HOME=/var/www",
            "PYTHONDONTWRITEBYTECODE=1",
            *args,
            cwd=app,
            **kwargs,
        )

    try:
        unpack(sha, web)
        web("ln", "-s", APP / "ev_automobile/.env", "ev_automobile/.env")
        web("ln", "-s", APP / "media", "media")
        web("python3", "-m", "venv", env)
        python = env / "bin/python"
        web(
            python,
            "-m",
            "pip",
            "install",
            "--no-cache-dir",
            "--disable-pip-version-check",
            "-q",
            "-r",
            "requirements-production.txt",
        )
        web(python, "-m", "pip", "check")
        web(python, "manage.py", "check")
        web(
            python,
            "manage.py",
            "shell",
            "-c",
            "from django.conf import settings as s; "
            "assert not s.DEBUG and not s.EV_DEMO and "
            "s.DATABASES['default']['NAME']=='ev_automobile' and "
            f"'{DOMAIN}' in s.ALLOWED_HOSTS",
        )
        web(python, "manage.py", "collectstatic", "--noinput", "--verbosity", "0")
        web(
            env / "bin/gunicorn",
            "--check-config",
            "--no-control-socket",
            "ev_automobile.wsgi:application",
        )
        # Leave the shared media and environment symlink targets untouched.
        run("chown", "-hR", "root:root", app, env)
        (release / "static").symlink_to(app / "collected_static")
        (release / "commit").write_text(sha)
        return release
    except BaseException:
        shutil.rmtree(release)
        raise


def database_check(release, allow_migrations):
    # Use the candidate's code and environment, never the older live checkout.
    def manage(*args):
        return run(
            "runuser",
            "-u",
            "www-data",
            "--",
            "env",
            "-i",
            "PATH=/usr/local/bin:/usr/bin:/bin",
            "HOME=/var/www",
            "PYTHONDONTWRITEBYTECODE=1",
            release / "venv/bin/python",
            "manage.py",
            *args,
            cwd=release / "app",
        )

    if allow_migrations:
        manage("migrate", "--noinput")
    # Django's --check exits nonzero for pending migrations without applying any.
    manage("migrate", "--check", "--noinput")


def update(allow_migrations=False):
    sha = tip()
    active = CURRENT.resolve(strict=True)
    if (active / "commit").read_text().strip() == sha:
        return
    if not approved(sha):
        print("Waiting for successful EV API checks on", sha)
        return
    run("git", "-C", APP, "fetch", "--no-tags", REMOTE, "refs/heads/main", timeout=100)
    if git("rev-parse", "FETCH_HEAD") != sha:
        print("Main advanced during fetch. Retrying next cycle.")
        return
    # Reject history rewrites. Reverts should be new main commits.
    git("merge-base", "--is-ancestor", (active / "commit").read_text().strip(), sha)
    print("Preparing", sha, flush=True)
    release = build(sha)
    try:
        ready = tip() == sha and approved(sha)
    except BaseException:
        shutil.rmtree(release)
        raise
    if not ready:
        shutil.rmtree(release)
        print("Main or CI status changed during build")
        return
    try:
        database_check(release, allow_migrations)
        publish(release)
    except BaseException:
        if CURRENT.resolve(strict=True) == active:
            shutil.rmtree(release)
        raise
    print("Deployed", sha, flush=True)
    # Only remove old releases created by this supervisor. Retain the previous one.
    for old in RELEASES.iterdir():
        if (
            old not in (active, release)
            and not old.is_symlink()
            and old.is_dir()
            and re.fullmatch(r"[0-9a-f]{12}-[a-z0-9_]{8}", old.name)
        ):
            shutil.rmtree(old)


def install(allow_migrations=False):
    os.umask(0o022)
    run("systemctl", "is-active", "--quiet", SERVICE)
    if not healthy() or not (APP / "ev_automobile/.env").is_file():
        raise RuntimeError("Check the existing EV API and .env before installing")
    if git("status", "--porcelain", "--untracked-files=no"):
        raise RuntimeError("Review tracked changes on the server before installing")
    static = APP / "collected_static"
    backup = APP / ".ev-initial-static"
    if (
        not static.is_dir()
        or static.is_symlink()
        or not (APP / "venv/bin/gunicorn").exists()
        or any(
            os.path.lexists(p)
            for p in (ROOT, backup, DROPIN, UNITS / TIMER, UNITS / "ev-update.service")
        )
    ):
        raise RuntimeError(
            "Existing installation or unexpected server layout. No changes made."
        )
    ROOT.mkdir(mode=0o755)
    RELEASES.mkdir(mode=0o755)
    INITIAL.mkdir(mode=0o755)
    (INITIAL / "app").symlink_to(APP)
    (INITIAL / "venv").symlink_to(APP / "venv")
    (INITIAL / "static").symlink_to(backup)
    (INITIAL / "commit").write_text(git("rev-parse", "HEAD"))
    CURRENT.symlink_to(INITIAL)
    shutil.copyfile(__file__, ROOT / "supervisor.py")
    DROPIN.parent.mkdir(exist_ok=True)
    DROPIN.write_text(f"""[Service]
User=www-data
Group=www-data
WorkingDirectory={CURRENT}/app
Environment=PATH={CURRENT}/venv/bin:/usr/bin:/bin
ExecStart=
ExecStart={CURRENT}/venv/bin/gunicorn --workers 3 --worker-class gthread --threads 4 --timeout 120 --no-control-socket --bind 127.0.0.1:8016 --access-logfile - --error-logfile - ev_automobile.wsgi:application
""")
    (UNITS / "ev-update.service").write_text(f"""[Unit]
Description=Deploy tested EV main revision
After=network-online.target

[Service]
Type=oneshot
Environment=GIT_TERMINAL_PROMPT=0
ExecStart=/usr/bin/python3 -I -u {ROOT}/supervisor.py --update{" --auto-migrate" if allow_migrations else ""}
TimeoutStartSec=20min
""")
    (UNITS / TIMER).write_text("""[Unit]
Description=Check EV main for tested releases

[Timer]
OnActiveSec=5s
OnUnitInactiveSec=2min
AccuracySec=5s
Unit=ev-update.service

[Install]
WantedBy=timers.target
""")
    static.rename(backup)
    try:
        static.symlink_to(CURRENT / "static")
    except BaseException:
        backup.rename(static)
        raise
    run("systemctl", "daemon-reload")
    run("systemctl", "enable", "--now", TIMER)
    print("EV update timer enabled. View progress: journalctl -fu ev-update.service")


if __name__ == "__main__":
    if os.getuid() != 0:
        raise SystemExit("Run as root")
    import argparse

    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--install", action="store_true")
    mode.add_argument("--update", action="store_true")
    parser.add_argument(
        "--auto-migrate",
        action="store_true",
        help="Apply committed production migrations before activating the candidate",
    )
    args = parser.parse_args()
    if args.install:
        install(args.auto_migrate)
    else:
        update(args.auto_migrate)
