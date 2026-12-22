MIB = 1024 * 1024
MAX_BYTES = 12 * MIB
MAX_XML = 96 * MIB
MAX_OUTPUT = 24 * MIB
MAX_ROWS = 20_000
MAX_COLUMNS = 256
MAX_CELLS = 250_000
MAX_SHEETS = 32
MAX_TEXT = 1024
MAX_GOODS = 50_000


class InvalidWorkbook(ValueError):
    """Only raise with a safe, fixed message suitable for an end user."""
