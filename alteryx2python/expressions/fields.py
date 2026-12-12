"""Resolve Alteryx field references without changing the output schema."""


def field_value(record, name):
    try:
        return record[name]
    except KeyError:
        folded = name.casefold()
        matches = [key for key in record.keys() if isinstance(key, str) and key.casefold() == folded]
        if len(matches) == 1:
            return record[matches[0]]
        raise


def record_fields(frame, names):
    """Project before boxing records. Resolve missing fields only on the branch that uses them."""
    wanted = {name.casefold() for name in names}
    columns = [name for name in frame if isinstance(name, str) and name.casefold() in wanted]
    return frame.loc[:, columns] if columns else frame
