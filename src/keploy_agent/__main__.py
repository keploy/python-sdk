"""python -m keploy_agent build [root]: see build.py."""

import sys

from keploy_agent.build import main

sys.exit(main(sys.argv[1:]))
