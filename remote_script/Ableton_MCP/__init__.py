"""Ableton Live's entry point for the Ableton_MCP MIDI Remote Script."""


def create_instance(c_instance):
    from .surface import AbletonMCP

    return AbletonMCP(c_instance)
