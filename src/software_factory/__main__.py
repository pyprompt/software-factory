from views import Window

from software_factory.factory import content


def main() -> None:
    Window(content, title="Factory").show()


if __name__ == "__main__":
    main()
