"""`qlar-email-hosted-worker`: the Qlar-run process that serves every hosted mailbox.

Configured by environment variables (KEY_VAULT_URI is optional) and nothing else; there is no
terminal to prompt on and
no `.env` to write.
"""

from __future__ import annotations

import logging
import os
import signal
import sys
from pathlib import Path

from .api import ControlPlaneClient
from .controller import HostedController
from .health import configured_port, start_health_server

REQUIRED = ("QLAR_BASE_URL", "QLAR_WORKER_API_KEY")
DEFAULT_STATE_DIR = "/state"


def main() -> int:
    missing = [name for name in REQUIRED if not os.environ.get(name, "").strip()]
    if missing:
        print(
            "missing required environment: " + ", ".join(missing) + ". Set "
            "QLAR_BASE_URL (ends in /api/email-gateway) and QLAR_WORKER_API_KEY.",
            file=sys.stderr,
        )
        return 1

    base_url = os.environ["QLAR_BASE_URL"].strip().rstrip("/")
    if not _base_url_allowed(base_url):
        print(
            "QLAR_BASE_URL must use https:// outside local testing (set QLAR_ALLOW_PLAIN_HTTP=true only when "
            "the control plane is on a private container network, as in Qlar on-premise)",
            file=sys.stderr,
        )
        return 1

    _configure_logging(os.environ.get("LOG_LEVEL", "INFO"))
    log = logging.getLogger("qlar_email_gateway.hosted")

    control = ControlPlaneClient(base_url, os.environ["QLAR_WORKER_API_KEY"])
    controller = HostedController(
        control,
        vault_uri=os.environ.get("KEY_VAULT_URI", "").strip(),
        base_url=base_url,
        state_dir=Path(os.environ.get("STATE_DIR", "").strip() or DEFAULT_STATE_DIR),
    )

    def handle_signal(signum, _frame):  # noqa: ANN001 - signal handler signature
        log.info("received signal %s, stopping", signum)
        controller.stop()

    # Once, for the whole process: every mailbox runtime shares this one handler.
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, handle_signal)

    health = None
    port = configured_port(os.environ)
    if port is not None:
        health = start_health_server(port, alive=controller.is_alive)

    try:
        controller.run_forever()
    except Exception:
        log.exception("the hosted worker crashed")
        return 1
    finally:
        if health is not None:
            health.shutdown()
        # Only now: no mailbox of this process runs any more.
        control.release_lease()
        control.close()
    return 0


def _base_url_allowed(base_url: str) -> bool:
    """https://, a loopback address, or plain http:// when the operator opted in explicitly.

    Qlar on-premise runs this worker next to messenger-be on an internal container network
    (`http://messenger-be:8104/api/email-gateway`): no TLS there, and nothing outside the host
    can reach it. The opt-in exists for that case only; a public control plane stays https.
    """
    if base_url.startswith("https://") or "localhost" in base_url or "127.0.0.1" in base_url:
        return True
    allow = os.environ.get("QLAR_ALLOW_PLAIN_HTTP", "").strip().lower() in ("1", "true", "yes")
    return allow and base_url.startswith("http://")


def _configure_logging(level: str) -> None:
    resolved = getattr(logging, level.upper(), logging.INFO)
    logging.basicConfig(level=resolved, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    if resolved > logging.DEBUG:
        for library in ("httpx", "httpcore", "azure"):
            logging.getLogger(library).setLevel(logging.WARNING)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
