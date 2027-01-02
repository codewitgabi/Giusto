def storable(text: str) -> str:
    """Replace what PostgreSQL can't hold, which is NUL and halves of characters."""
    text = text.replace("\x00", "\ufffd")
    return text.encode("utf-8", "replace").decode("utf-8")
