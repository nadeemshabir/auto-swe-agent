"""Parameterised HTTP header values: Content-Type, Content-Disposition."""


def _split_params(value):
    """Split on the semicolons that are not inside double quotes."""
    parts, start, quoted = [], 0, False
    for i, ch in enumerate(value):
        if ch == '"':
            quoted = not quoted
        elif ch == ";" and not quoted:
            parts.append(value[start:i])
            start = i + 1
    parts.append(value[start:])
    return parts


def parse_header(value):
    """Split a header value into its main value and its parameters:
    'attachment; filename="report.pdf"' -> ('attachment', {'filename': 'report.pdf'}).

    The main value and the parameter names are lower-cased. Parameter values
    keep their case and lose their surrounding double quotes.
    """
    main, *params = _split_params(value)
    result = {}
    for param in params:
        name, _, val = param.partition("=")
        name, val = name.strip().lower(), val.strip()
        if len(val) >= 2 and val[0] == val[-1] == '"':
            val = val[1:-1]
        if name:
            result[name] = val
    return main.strip().lower(), result


def attachment_filename(header):
    """The file name a Content-Disposition header suggests, or None when the
    content is not an attachment or names no file."""
    kind, params = parse_header(header)
    if kind != "attachment":
        return None
    return params.get("filename")
