"""交接文档中的相对链接与两段只读客户端示例必须能在干净检出中使用。"""
import asyncio
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import unquote, urlsplit

import pytest

from test_bridge_integrity import bridge_with_cards, sample
from viewer.bridge.runtime import Session


ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"


def test_numbered_docs_and_links():
    guide = ROOT / "README.md"
    index = guide.read_text(encoding="utf-8")
    numbered = sorted(DOCS.glob("[0-9][0-9]-*.md"))
    assert len(numbered) >= 9
    for number, path in enumerate(numbered, 1):
        assert path.name.startswith(f"{number:02d}-")
        assert f"(docs/{path.name})" in index
    for path in [guide, *numbered]:
        contents = path.read_text(encoding="utf-8")
        assert "\ufffd" not in contents, path
        for target in re.findall(r"\]\(([^)\s]+)\)", contents):
            url = urlsplit(target)
            if url.scheme or not url.path:
                continue
            resolved = (path.parent / unquote(url.path)).resolve()
            assert resolved.is_relative_to(ROOT) and resolved.exists(), (path, target)


@pytest.mark.parametrize("example", [0, 1], ids=["voltage", "typed"])
def test_readonly_tcp_examples_use_real_framing_on_loopback(example, tmp_path):
    guide = next(DOCS.glob("07-*.md")).read_text(encoding="utf-8")
    programs = re.findall(r"^~~~python\n(.*?)^~~~$", guide, re.MULTILINE | re.DOTALL)
    assert len(programs) == 2

    async def run():
        bridge, (model,) = bridge_with_cards("extended")
        card = model.card
        card.sessions.discard(model)
        card.config.update(ao=[], ao_writable=[], send_ms=5)
        if example:
            card.config["ai"] = []
        else:
            card.config["typed"] = []

        async def feed(session):
            while not (session.sampler or session.typed_channels):
                if session.closing:
                    return
                await asyncio.sleep(.005)
            stamp = session.typed_started_ns if example else session.stream_started_ns
            session.feed([sample(i, stamp + (i - 1) * 10_000_000) for i in range(1, 9)])
            session.flush()
            session.flush_typed()

        async def serve(reader, writer):
            session = Session(bridge, card, reader, writer)
            card.sessions.add(session)
            await asyncio.gather(session.run(), feed(session))
            assert not session.owner and not session.output_owner

        connections = []

        def connected(reader, writer):
            connections.append(asyncio.create_task(serve(reader, writer)))

        async with await asyncio.start_server(connected, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            # 客户端逐字取自第 07 篇，仅替换端口，避免接触正在工作的虚拟卡。
            endpoint = 'HOST, PORT = "127.0.0.1", 7000'
            assert programs[example].count(endpoint) == 1
            source = programs[example].replace(endpoint, f'HOST, PORT = "127.0.0.1", {port}')
            result = await asyncio.to_thread(
                subprocess.run, [sys.executable, "-I", "-X", "utf8", "-c", source],
                cwd=tmp_path, capture_output=True, timeout=10, encoding="utf-8")
            assert result.returncode == 0, result.stderr
            assert len(connections) == 1
            await asyncio.wait_for(connections[0], 3)
            assert not card.sessions and card.controller is None
            return result.stdout

    output = asyncio.run(run())
    if example:
        assert output.count("temp temperature None °C 有效 False") == 2
        assert output.count("count counter 9007199254740993 count 有效 True") == 2
    else:
        assert output.count("'sample_count': 1") == 2
        assert output.count("[0.4998779296875]") == 2
