from sonoplay.core.logging import configure_logging
from sonoplay.plex.plexserver import start_plex_server
from sonoplay.version import print_banner


def main() -> None:
    configure_logging()
    print_banner()
    start_plex_server()


if __name__ == "__main__":
    main()
