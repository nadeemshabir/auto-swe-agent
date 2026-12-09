"""URL slugs for article titles."""
import re
import unicodedata


def slugify(text, separator="-"):
    """Turn a title into a URL slug: 'Crème Brûlée: A Recipe!' becomes
    'creme-brulee-a-recipe'."""
    ascii_text = (unicodedata.normalize("NFKD", text)
                  .encode("ascii", "ignore").decode("ascii"))
    words = re.findall(r"[a-z0-9]+", ascii_text.lower())
    return separator.join(words)
