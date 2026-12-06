from sonoplay.core.logging import configure_logging
from sonoplay.version import print_banner
from sonoplay.web.app import start_plex_server


def main() -> None:
    configure_logging()
    print_banner()
    start_plex_server()


if __name__ == "__main__":
    main()
