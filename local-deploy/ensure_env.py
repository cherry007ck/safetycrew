#!/usr/bin/env python3
"""Create or validate local-deploy/.env (stdlib only).

- Copies .env.example to .env the first time.
- Generates SAFETY_AGENT_TOKEN if it is empty or too short.
- Checks that a controller token can be resolved and differs from the agent token.

Never prints a token. Exit code 0 on success, 1 on a configuration error.
"""

from __future__ import annotations

import os
import secrets
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ENV_PATH = os.path.join(HERE, ".env")
EXAMPLE_PATH = os.path.join(HERE, ".env.example")
MIN_TOKEN = 16


def read(path: str) -> dict[str, str]:
    values: dict[str, str] = {}
    if not os.path.exists(path):
        return values
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, _, value = line.partition("=")
                values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def set_value(path: str, key: str, value: str) -> None:
    lines = open(path, encoding="utf-8").read().splitlines() if os.path.exists(path) else []
    for i, line in enumerate(lines):
        if line.strip().startswith(f"{key}="):
            lines[i] = f"{key}={value}"
            break
    else:
        lines.append(f"{key}={value}")
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(lines) + "\n")
    if os.name != "nt":
        os.chmod(path, 0o600)


def main() -> int:
    if not os.path.exists(ENV_PATH):
        shutil.copyfile(EXAMPLE_PATH, ENV_PATH)
        if os.name != "nt":
            os.chmod(ENV_PATH, 0o600)
        print(f"[ENV] created {ENV_PATH} from .env.example")

    env = read(ENV_PATH)
    agent = os.getenv("SAFETY_AGENT_TOKEN") or env.get("SAFETY_AGENT_TOKEN", "")
    if len(agent) < MIN_TOKEN:
        agent = secrets.token_urlsafe(32)
        set_value(ENV_PATH, "SAFETY_AGENT_TOKEN", agent)
        print("[ENV] generated a new SAFETY_AGENT_TOKEN in .env")

    controller = os.getenv("SAFETY_CONTROLLER_TOKEN") or env.get("SAFETY_CONTROLLER_TOKEN", "")
    source = "SAFETY_CONTROLLER_TOKEN"
    if not controller:
        env_file = os.getenv("SAFETY_CONTROLLER_ENV_FILE") or env.get("SAFETY_CONTROLLER_ENV_FILE", "")
        if env_file and not os.path.isabs(env_file):
            env_file = os.path.normpath(os.path.join(HERE, env_file))
        controller = read(env_file).get("CONTROLLER_AUTH_TOKEN", "") if env_file else ""
        source = env_file or "(no SAFETY_CONTROLLER_ENV_FILE)"
    if not controller:
        print("[ENV][ERROR] no controller token found. Start the datacenter once (it creates its .env), "
              "or set SAFETY_CONTROLLER_TOKEN / SAFETY_CONTROLLER_ENV_FILE in .env.", file=sys.stderr)
        print(f"[ENV][ERROR] looked in: {source}", file=sys.stderr)
        return 1
    if controller == agent:
        print("[ENV][ERROR] SAFETY_AGENT_TOKEN must differ from the controller token.", file=sys.stderr)
        return 1
    print(f"[ENV] controller token found ({source}); agent token set; they differ")
    return 0


if __name__ == "__main__":
    sys.exit(main())
