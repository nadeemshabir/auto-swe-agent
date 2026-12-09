"""URL slugs for article titles."""
import re
import unicodedata


def slugify(text, separator="-", max_length=None):
    """Turn a title into a URL slug: 'Crème Brûlée: A Recipe!' becomes
    'creme-brulee-a-recipe'.

    With `max_length`, whole words are dropped from the end until the slug
    fits; a first word longer than the limit is cut to `max_length`.
    """
    if max_length is not None and max_length < 1:
        raise ValueError("max_length must be at least 1")
    ascii_text = (unicodedata.normalize("NFKD", text)
                  .encode("ascii", "ignore").decode("ascii"))
    words = re.findall(r"[a-z0-9]+", ascii_text.lower())
    if max_length is None:
        return separator.join(words)
    while len(words) > 1 and len(separator.join(words)) > max_length:
        words.pop()
    return separator.join(words)[:max_length]
