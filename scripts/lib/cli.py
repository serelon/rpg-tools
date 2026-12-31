"""Output settings for command-line entry points."""
import codecs
import io
import sys


def configure_output():
    """Keep names and symbols intact when Windows redirects output to a pipe."""
    for stream in (sys.stdout, sys.stderr):
        if not isinstance(stream, io.TextIOWrapper):
            continue
        if codecs.lookup(stream.encoding).name in ("utf-8", "utf-8-sig"):
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors=stream.errors)
        except io.UnsupportedOperation:
            # A stream already used for reading cannot change its encoding.
            continue
