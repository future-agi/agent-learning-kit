"""Detect shared SDK files removed by an agent-learning-kit upgrade."""

_checked = False


def warn_if_shared_fi_files_missing() -> None:
    global _checked
    try:
        if _checked:
            return
        _checked = True

        from importlib import metadata

        dist = metadata.distribution("futureagi")
        for path in dist.files or ():
            if path.as_posix() != "fi/api/auth.py":
                continue
            if not dist.locate_file(path).exists():
                import logging

                logging.getLogger("fi.alk").warning(
                    "The futureagi SDK's shared fi.api files are missing, likely removed "
                    "when agent-learning-kit was upgraded from 0.3.x. To restore them, "
                    "run: pip install --force-reinstall --no-deps futureagi"
                )
            return
    except Exception:
        return
