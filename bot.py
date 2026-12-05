#!/usr/bin/env python3

"""Backward-compatible entry point.

Some hosting platforms (e.g. Render.com) have ``python bot.py`` baked
into their start command. Keeping this file around means existing
deployments need no configuration change after the refactor — it simply
delegates to ``main.main()``.

For new deployments prefer ``python main.py`` directly.
"""

from main import main

if __name__ == "__main__":
    main()
