"""Read-only FastMCP server exposing MSQUIZ SQLite data to the summary pipeline."""

__all__ = [
    "DEFAULT_DB_PATH",
    "create_mcp_server",
    "open_readonly_connection",
    "query_course_mcqs",
    "query_course_source_text",
    "query_list_courses",
    "query_qcm_traps",
]


def __getattr__(name: str):
    if name in __all__:
        from mcp_server import msquiz_mcp

        return getattr(msquiz_mcp, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
