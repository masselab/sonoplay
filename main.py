from logging_config import configure_logging
from plex.plexserver import start_plex_server
from version import print_banner


def main() -> None:
    configure_logging()
    print_banner()
    start_plex_server()


if __name__ == "__main__":
    main()
