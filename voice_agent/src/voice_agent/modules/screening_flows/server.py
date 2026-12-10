"""Compatibility launcher for the standalone voice service."""

import sys

from voice_agent.cli import main
from voice_agent.main import create_app as create_flows_app

__all__ = ["create_flows_app"]


if __name__ == "__main__":
    main(["run", *sys.argv[1:]])
