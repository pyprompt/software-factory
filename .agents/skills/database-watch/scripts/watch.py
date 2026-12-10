"""Run database-watch commands in the calling PyPrompt runtime."""

from argparse import ArgumentParser

from software_factory.database_watch import connect, disconnect, status


def main(argv: list[str] | None = None) -> None:
    parser = ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("connect", help="Watch an existing SQLite file").add_argument("database")
    commands.add_parser("status", help="Check the active watch")
    commands.add_parser("disconnect", help="Stop the active watch")
    args = parser.parse_args(argv)

    if args.command == "connect":
        print(connect(args.database))
    elif args.command == "status":
        print(status())
    else:
        print(disconnect())


if __name__ == "__main__":
    main()
