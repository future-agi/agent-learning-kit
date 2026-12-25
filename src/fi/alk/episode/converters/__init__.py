"""Built-in voice provider converters, registered on package import."""

from __future__ import annotations

from ..convert import register_converter
from .retell import convert_retell_call
from .vapi import convert_vapi_call

register_converter("vapi", convert_vapi_call)
register_converter("retell", convert_retell_call)
