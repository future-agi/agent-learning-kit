from urllib.parse import urlparse

from pydantic import BaseModel, field_validator


class ProtectInputAdapter(BaseModel):
    """Validate text, direct media URLs and media data URIs without resolving local paths."""

    input: str
    call_type: str = "protect"

    # --- Pydantic v2: run after parsing ---
    def model_post_init(self, __context) -> None:
        try:
            s = (self.input or "").strip()
            if not s:
                raise ValueError("Input cannot be empty or whitespace")

            if s.startswith("data:"):
                mime = s.split(";", 1)[0].split(":", 1)[-1].lower()
                if not (mime.startswith("audio/") or mime.startswith("image/")):
                    raise ValueError("Unsupported data URI mime; only audio/* or image/* allowed")
                return

            # Non-URL text can be a filename starting with //, not a URL authority.
            if not s[:8].lower().startswith(("http://", "https://")):
                return
            if self._is_blocked_url(s, urlparse(s)):
                raise ValueError(
                    "This link looks like a preview page, not a direct file. "
                    "Use a direct download URL (e.g., raw.githubusercontent.com for GitHub; "
                    "export=download for Google Drive; dl.dropboxusercontent.com for Dropbox)."
                )
        except Exception as e:
            # Fail fast with a clean message. Protect supports only text/image/audio.
            raise ValueError(f"Invalid Protect input: {e}") from e

    @staticmethod
    def _is_blocked_url(s: str, p) -> bool:
        host = (p.netloc or "").lower()
        path = (p.path or "").lower()

        # Known viewer / HTML pages that won't return raw bytes:
        # GitHub blob pages
        if host == "github.com" and "/blob/" in path:
            return True
        # Google Drive viewers
        if host in ("drive.google.com", "docs.google.com") and ("/file/" in path or "/uc" in path) and "export=download" not in s:
            return True
        # Dropbox share pages (use dl.dropboxusercontent.com for direct)
        if host == "www.dropbox.com" and "/s/" in path:
            return True
        # OneDrive viewer links
        if host == "onedrive.live.com" and "redir" in path:
            return True

        return False

    # An optional lightweight validator so callers get a nice error earlier if input is not a string.
    @field_validator("input")
    @classmethod
    def _validate_input_is_str(cls, v: str) -> str:
        if not isinstance(v, str):
            raise TypeError("Protect input must be a string")
        return v
