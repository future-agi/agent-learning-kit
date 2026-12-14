"""Optional TOML reader for project metadata on all supported Python versions."""

try:
    import tomllib
except ImportError:  # Python 3.10
    try:
        import tomli as tomllib
    except ImportError:
        tomllib = None
