import sys


def main():
    from sonoplay.core.logging import configure_logging
    configure_logging()
    from plex.plexserver import start_plex_server
    start_plex_server()


if __name__ == "__main__":
    sys.exit(main() or 0)
