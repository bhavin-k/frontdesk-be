"""Create or stop only this project's disposable PostgreSQL test container.

`attach` prepares an existing empty database and Redis instead, such as CI service containers.
"""

import argparse
import hashlib
import json
import os
import secrets
import subprocess
import time
from pathlib import Path
from urllib.parse import quote, urlsplit

import psycopg

ROOT = Path(__file__).resolve().parents[1]
IMAGE = "pgvector/pgvector:0.8.7-pg16-bookworm"
REDIS_IMAGE = "redis:8-alpine"
PROJECT = hashlib.sha256(str(ROOT).encode()).hexdigest()[:10]
NAME = f"frontdesk-phase2-test-{PROJECT}"
REDIS_NAME = f"frontdesk-phase2-test-redis-{PROJECT}"
STATE = ROOT / ".local" / "test-database.json"


def docker(*args: str) -> str:
    return subprocess.check_output(["docker", *args], text=True).strip()


def start() -> None:
    if STATE.exists():
        state = json.loads(STATE.read_text("utf-8"))
        if state["container"] != NAME:
            raise RuntimeError("Test container ownership mismatch.")
        if docker("inspect", "--format", "{{.State.Running}}", NAME) == "true":
            print("The project test database is already running.")
            return
        raise RuntimeError("The saved test container stopped. Run stop before starting another.")
    STATE.parent.mkdir(exist_ok=True)
    admin_password = secrets.token_urlsafe(36)
    env_file = STATE.parent / "postgres.env"
    env_file.write_text(
        f"POSTGRES_USER=frontdesk_owner\nPOSTGRES_PASSWORD={admin_password}\n"
        "POSTGRES_DB=frontdesk_phase2_test\n",
        encoding="utf-8",
    )
    docker(
        "run",
        "--detach",
        "--name",
        NAME,
        "--label",
        f"recruitment.project={PROJECT}",
        "--label",
        "recruitment.purpose=phase2-tests",
        "--env-file",
        str(env_file),
        "--publish",
        "127.0.0.1::5432",
        "--tmpfs",
        "/var/lib/postgresql/data",
        IMAGE,
    )
    docker(
        "run",
        "--detach",
        "--name",
        REDIS_NAME,
        "--label",
        f"recruitment.project={PROJECT}",
        "--label",
        "recruitment.purpose=phase2-tests",
        "--publish",
        "127.0.0.1::6379",
        REDIS_IMAGE,
    )
    redis_port = docker("port", REDIS_NAME, "6379/tcp").splitlines()[0].rsplit(":", 1)[1]
    port = docker("port", NAME, "5432/tcp").splitlines()[0].rsplit(":", 1)[1]
    admin_url = f"postgresql://frontdesk_owner:{quote(admin_password)}@127.0.0.1:{port}/frontdesk_phase2_test"
    prepare(admin_url, f"redis://127.0.0.1:{redis_port}/0", NAME)
    if os.name != "nt":
        env_file.chmod(0o600)


def prepare(admin_url: str, redis_url: str, container: str | None) -> None:
    """Install the schema and roles, then save the logins the tests read."""
    owner = urlsplit(admin_url)
    if owner.path != "/frontdesk_phase2_test" or owner.username != "frontdesk_owner":
        raise RuntimeError("Attach only the frontdesk_owner login of frontdesk_phase2_test.")
    auth_password, worker_password, voice_password = (secrets.token_urlsafe(36) for _ in range(3))
    suffix = f"@{owner.hostname}:{owner.port or 5432}{owner.path}"
    for attempt in range(60):
        try:
            with psycopg.connect(admin_url, connect_timeout=2):
                break
        except psycopg.OperationalError:
            if attempt == 59:
                raise RuntimeError("The dedicated test database did not become ready.") from None
            time.sleep(0.5)
    env = {
        "FRONTDESK_PHASE2_TEST_OWNER": admin_url,
        "FRONTDESK_PHASE2_TEST_RUNTIME": f"postgresql://frontdesk_recruitment:{worker_password}{suffix}",
        "RECRUITMENT_MIGRATION_DATABASE_URL": admin_url.replace(
            "postgresql:", "postgresql+psycopg:"
        ),
        "RECRUITMENT_ENVIRONMENT": "test",
        "RECRUITMENT_PROVIDER_MODE": "fake",
        "RECRUITMENT_DB_AUTH_PASSWORD": auth_password,
        "FRONTDESK_PHASE2_PASSWORD": worker_password,
        "FRONTDESK_VOICE_PASSWORD": voice_password,
        "RECRUITMENT_AUTH_DATABASE_URL": f"postgresql+psycopg://recruitment_auth:{auth_password}{suffix}",
        "RECRUITMENT_PHASE2_DATABASE_URL": f"postgresql://frontdesk_recruitment:{worker_password}{suffix}",
        "RECRUITMENT_AUTH_SIGNING_KEY": secrets.token_urlsafe(36),
        "FRONTDESK_TEST_REDIS_URL": redis_url,
    }
    subprocess.run(
        [os.sys.executable, str(ROOT / "scripts/bootstrap_docker_database.py")],
        env={**os.environ, **env},
        check=True,
        cwd=ROOT,
    )
    STATE.write_text(
        json.dumps({"container": container, "environment": env}, indent=2), encoding="utf-8"
    )
    if os.name != "nt":
        STATE.chmod(0o600)
    print(
        f"Dedicated PostgreSQL test database ready on {owner.hostname}:{owner.port or 5432}. "
        "Credentials stay in .local/."
    )


def stop() -> None:
    if not STATE.exists():
        print("No project test database state exists.")
        return
    state = json.loads(STATE.read_text("utf-8"))
    if state["container"] is None:
        STATE.unlink()
        print("Forgot the attached test database; its server was left running.")
        return
    if state["container"] != NAME:
        raise RuntimeError("Refusing to stop an unrelated container.")
    names = [NAME]
    if "FRONTDESK_TEST_REDIS_URL" in state["environment"]:
        names.append(REDIS_NAME)
    for name in names:
        label = docker(
            "inspect", "--format", '{{index .Config.Labels "recruitment.project"}}', name
        )
        if label != PROJECT:
            raise RuntimeError(
                "Refusing to remove a container without this project's ownership label."
            )
    docker("rm", "--force", *names)
    STATE.unlink()
    (STATE.parent / "postgres.env").unlink(missing_ok=True)
    print("Only the disposable project test containers were removed.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("start", "stop", "attach"))
    parser.add_argument("--postgres", help="attach: owner URL of an empty frontdesk_phase2_test")
    parser.add_argument("--redis", help="attach: URL of a disposable Redis database")
    args = parser.parse_args()
    if args.action == "attach":
        if not (args.postgres and args.redis):
            parser.error("attach needs --postgres and --redis")
        if STATE.exists():
            parser.error("A test database is already saved; run stop first.")
        STATE.parent.mkdir(exist_ok=True)
        prepare(args.postgres, args.redis, None)
    else:
        start() if args.action == "start" else stop()
