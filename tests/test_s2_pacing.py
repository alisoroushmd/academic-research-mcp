"""Semantic Scholar allows one request per second across every process."""

import asyncio
import io
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
import urllib3

import http_client
import s2_pacing

SOURCE = Path(s2_pacing.__file__).parent
IMPORT = "import s2_pacing as p"
S2_URL = f"https://{s2_pacing.HOST}/graph/v1/paper/x"


def test_waiting_requests_are_spaced(monkeypatch):
    monkeypatch.setattr(s2_pacing, "INTERVAL", 1.1)
    monkeypatch.setattr(s2_pacing.time, "time", lambda: 1000.0)
    assert [round(s2_pacing.reserve(), 3) for _ in range(3)] == [0.0, 1.1, 2.2]


def test_separate_processes_share_one_limit(tmp_path):
    code = (
        "import sys, time, pathlib; sys.path.insert(0, sys.argv[1]); IMPORT;"
        "p.SLOT_FILE = pathlib.Path(sys.argv[2]);"
        "print(*[time.time() + p.reserve() for _ in range(4)])"
    ).replace("IMPORT", IMPORT)
    args = [sys.executable, "-c", code, str(SOURCE), str(tmp_path / "slot")]
    running = [subprocess.Popen(args, stdout=subprocess.PIPE, text=True) for _ in range(3)]
    starts = sorted(float(t) for p in running for t in p.communicate()[0].split())
    assert len(starts) == 12
    assert min(b - a for a, b in zip(starts, starts[1:])) > 1.0


@pytest.mark.parametrize("content", ["junk", "", "nan", "9e99"])
def test_damaged_or_far_off_slot_does_not_block(content):
    s2_pacing.SLOT_FILE.write_text(content)
    assert s2_pacing.reserve() == 0


def test_unwritable_slot_file_still_paces_this_process(tmp_path, monkeypatch):
    (tmp_path / "file").write_text("")
    monkeypatch.setattr(s2_pacing, "SLOT_FILE", tmp_path / "file" / "slot")
    monkeypatch.setattr(s2_pacing, "INTERVAL", 1.1)
    s2_pacing.reserve()
    assert s2_pacing.reserve() > 1.0


def test_sync_requests_and_retries_wait_for_a_slot(monkeypatch):
    """Covers the first retry, which urllib3 sends with no delay of its own."""
    slots = []
    replies = iter([429, 200, 200])

    def fake_request(self, conn, method, url, **kwargs):
        return urllib3.HTTPResponse(
            body=io.BytesIO(), status=next(replies), preload_content=False
        )

    monkeypatch.setattr(http_client, "_session", None)
    monkeypatch.setattr(s2_pacing, "pace", lambda: slots.append(1))
    monkeypatch.setattr(urllib3.HTTPSConnectionPool, "_make_request", fake_request)
    http_client.get_session().trust_env = False  # no proxy: the fake replies directly
    assert http_client.get(S2_URL).status_code == 200
    assert len(slots) == 2
    http_client.get("https://api.openalex.org/works")
    assert len(slots) == 2


def test_async_requests_and_retries_wait_for_a_slot(monkeypatch):
    slots = []
    replies = iter([429, 200, 200])

    async def fake_pace():
        slots.append(1)

    async def no_sleep(_seconds):
        pass

    async def run():
        await http_client.async_get(S2_URL)
        await http_client.async_get("https://api.openalex.org/works")

    transport = httpx.MockTransport(lambda request: httpx.Response(next(replies)))
    monkeypatch.setattr(http_client, "_async_client", None)
    monkeypatch.setattr(http_client, "_get_async_transport", lambda: transport)
    monkeypatch.setattr(s2_pacing, "async_pace", fake_pace)
    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    asyncio.run(run())
    assert len(slots) == 2
