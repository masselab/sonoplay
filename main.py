from logging_config import configure_logging
from version import print_banner

configure_logging()
print_banner()

from plex.plexserver import start_plex_server  # noqa: E402  (logging must be configured first)

if __name__ == "__main__":
    start_plex_server()
