import sys


def count(text):
    return {"lines": text.count("\n"), "words": len(text.split()), "chars": len(text)}


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    path = argv[0]
    with open(path, encoding="utf-8") as f:
        c = count(f.read())
    print(f"{c['lines']} {c['words']} {c['chars']} {path}")


if __name__ == "__main__":
    main()
