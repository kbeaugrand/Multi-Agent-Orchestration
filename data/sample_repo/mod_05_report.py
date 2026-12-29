"""Report rendering for the nightly job."""

import io


def render(rows, columns):
    buffer = io.StringIO()
    buffer.write("| " + " | ".join(columns) + " |\n")
    for row in rows:
        buffer.write("| " + " | ".join(str(row.get(c, "")) for c in columns) + " |\n")
    return buffer.getvalue()


def render_safe(rows, columns):
    try:
        return render(rows, columns)
    except:
        return ""


def totals(rows, column):
    total = 0
    for row in rows:
        try:
            total += int(row.get(column, 0))
        except ValueError:
            continue
    return total
