from xenonmcp.prtest import Check, Report, scrub


def test_scrub_removes_secrets_identifiers_and_ips():
    data = {"system": {"cpukey": "AA", "dvdkey": "BB", "serial": "1", "consoleid": "2", "version": {"build": 17559}},
            "profiles": [{"gamertag": "Picard", "xuid": "0009"}],
            "text": "console at 10.0.1.20 said hi", "running": {"name": "\\Device\\Mass0\\Game\\default.xex"}}
    out = scrub(data, host="devkit-01")
    assert out["system"] == {"cpukey": "[redacted]", "dvdkey": "[redacted]", "serial": "[redacted]",
                             "consoleid": "[redacted]", "version": {"build": 17559}}
    assert out["profiles"] == [{"gamertag": "[redacted]", "xuid": "[redacted]"}]
    assert out["text"] == "console at <ip> said hi"
    assert out["running"]["name"] == "[redacted]"
    assert scrub("ping devkit-01", host="devkit-01") == "ping <console>"


def test_report_markdown_counts_and_never_leaks():
    rep = Report("XenonMCP support report: test", "10.0.1.20")
    rep.run("ok", lambda: {"cpukey": "E5A2", "addr": "10.0.1.20"})
    rep.run("boom", lambda: 1 / 0)
    rep.skip("later", "read-only run")
    md = rep.markdown()
    assert "1 passed, 1 failed, 1 skipped" in md
    assert "E5A2" not in md and "10.0.1.20" not in md
    assert "| `boom` | **FAIL** |" in md


def test_entry_points_are_not_mcp_tools():
    import asyncio

    from xenonmcp.server import mcp

    names = {t.name for t in asyncio.run(mcp.list_tools())}
    assert not any("test" in n and "pr" in n for n in names)
