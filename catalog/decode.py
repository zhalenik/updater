"""Short lived child, communicates only over stdin/stdout."""

import json
import sys

from .limits import MAX_BYTES, MAX_OUTPUT, InvalidWorkbook


def main():
    if sys.platform == "linux":
        import resource

        for key, budget in [
            (resource.RLIMIT_AS, 480 * 1024 * 1024),
            (resource.RLIMIT_CPU, 18),
            (resource.RLIMIT_FSIZE, 0),
            (resource.RLIMIT_CORE, 0),
            (resource.RLIMIT_NOFILE, 64),
        ]:
            resource.setrlimit(key, (budget, budget))
    from .books import parse

    try:
        book = parse(sys.stdin.buffer.read(MAX_BYTES + 1), sys.argv[1])
        result = json.dumps(book, ensure_ascii=False, separators=(",", ":")).encode()
        if len(result) > MAX_OUTPUT:
            raise InvalidWorkbook("Слишком много данных для предпросмотра. Разделите таблицу на части.")
    except InvalidWorkbook as exc:
        result = json.dumps({"error": str(exc)}, ensure_ascii=False).encode()
    sys.stdout.buffer.write(result)


if __name__ == "__main__":
    main()
