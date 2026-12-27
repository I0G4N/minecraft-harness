"""The submission broker must reject over-long Unix socket paths up front."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from minecraft_harness.execution.broker import SubmissionBroker


class BrokerSocketPathTests(unittest.IsolatedAsyncioTestCase):
    def gateway(self, path):
        return SimpleNamespace(agent_ids=['alice'], config={'cli_broker_socket': str(path)})

    async def test_too_long_path_rejected_before_bind(self):
        path = Path('/tmp') / ('x' * 120) / 'socket'
        self.assertGreater(len(str(path).encode()), 107)
        broker = SubmissionBroker(self.gateway(path))
        with self.assertRaises(ValueError) as context:
            await broker.start()
        self.assertIn('too long', str(context.exception))

    async def test_short_path_binds_and_closes(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'broker' / 'socket'
            broker = SubmissionBroker(self.gateway(path))
            await broker.start()
            try:
                self.assertTrue(path.is_socket())
                self.assertEqual(broker.url, 'http://localhost')
            finally:
                await broker.close()
            self.assertFalse(path.exists())

    async def test_broker_shields_submit_across_op_timeout(self):
        import asyncio
        import json

        finished = asyncio.Event()
        cancelled = False
        session = {
            'agent_id': 'alice',
            'run_id': 'run-1',
            'world_epoch': 0,
            'session_id': 'sess-1',
        }

        async def slow_submit(agent, source, timeout_ms, request_id, *, nonblocking_admission=False):
            nonlocal cancelled
            try:
                await asyncio.sleep(0.15)
                finished.set()
                return {'execution_id': 'exec-1', 'status': 'accepted'}
            except asyncio.CancelledError:
                cancelled = True
                raise

        admission = asyncio.Event()
        admission.set()
        gateway = SimpleNamespace(
            agent_ids=['alice'],
            config={'cli_broker_op_timeout_s': 0.05},
            sessions={'alice': session},
            closing=False,
            admission=admission,
            control_paused=set(),
            submit=slow_submit,
        )
        broker = SubmissionBroker(gateway)
        broker.op_timeout_s = 0.05
        await broker.start()
        try:
            port = broker.server.sockets[0].getsockname()[1]
            reader, writer = await asyncio.open_connection('127.0.0.1', port)
            payload = json.dumps({
                'request_id': 'req-1',
                'source': 'return 1',
                'timeout_ms': 1000,
                'run_id': 'run-1',
                'world_epoch': 0,
                'session_id': 'sess-1',
            }).encode()
            req = (
                f'POST /v1/sessions/alice/programs HTTP/1.1\r\n'
                f'Host: 127.0.0.1\r\n'
                f'Authorization: Bearer {broker.tokens["alice"]}\r\n'
                f'Content-Length: {len(payload)}\r\n\r\n'
            ).encode() + payload
            writer.write(req)
            await writer.drain()
            resp = await reader.read()
            writer.close()
            await writer.wait_closed()
            self.assertIn(b'504 Result', resp)
            await asyncio.wait_for(finished.wait(), timeout=1.0)
            self.assertFalse(cancelled)
        finally:
            await broker.close()
