"""Typed non-secret settings for {{plugin_name}}."""

from pydantic import Field

from reliaforge.plugins.settings import PluginSettings


class GeneratedRunbookSettings(PluginSettings):
    """Configuration for {{plugin_name}}."""

    environment_label: str = Field(default="staging", min_length=1, max_length=64)
