"""Entry point: ``python -m safety_layer``."""

from __future__ import annotations

import argparse
import logging
import os

from .config import Config
from .gateway import create_app
from .layer import SafetyLayer


def main() -> None:
    parser = argparse.ArgumentParser(description="Safety layer between the agent and the controller")
    parser.add_argument("--supervisor", choices=["off", "life", "full"], help="override SAFETY_SUPERVISOR(_LEVEL)")
    parser.add_argument("--port", type=int, help="override SAFETY_PORT")
    parser.add_argument("--controller-url", help="override SAFETY_CONTROLLER_URL")
    args = parser.parse_args()

    if args.supervisor:
        os.environ["SAFETY_SUPERVISOR"] = "0" if args.supervisor == "off" else "1"
        if args.supervisor != "off":
            os.environ["SAFETY_SUPERVISOR_LEVEL"] = args.supervisor
    if args.port:
        os.environ["SAFETY_PORT"] = str(args.port)
    if args.controller_url:
        os.environ["SAFETY_CONTROLLER_URL"] = args.controller_url

    logging.basicConfig(
        level=os.getenv("SAFETY_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("werkzeug").setLevel(logging.WARNING)

    config = Config.from_env()
    if not config.controller_token:
        logging.error("no controller token: set SAFETY_CONTROLLER_TOKEN or SAFETY_CONTROLLER_ENV_FILE "
                      "(path to the datacenter's local-deploy/.env)")
        raise SystemExit(2)
    if not config.agent_token:
        logging.warning("SAFETY_AGENT_TOKEN not set: the agent must use the controller token (no separation)")
    elif config.agent_token == config.controller_token:
        logging.error("SAFETY_AGENT_TOKEN must differ from the controller token")
        raise SystemExit(2)
    layer = SafetyLayer(config)
    layer.start()
    logging.info("safety layer -> %s, listening on %s:%s, supervisor=%s",
                 config.controller_url, config.listen_host, config.listen_port,
                 config.supervisor_level if config.supervisor_enabled else "off")
    create_app(layer).run(host=config.listen_host, port=config.listen_port, threaded=True)


if __name__ == "__main__":
    main()
