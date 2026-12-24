"""Active ICE-TCP for the Cosmos ICE-lite peer, using aioice's STUN checks."""

import asyncio
from importlib.metadata import version

from aioice import Candidate, Connection, stun
from aioice.candidate import candidate_foundation, candidate_priority
from aioice.ice import CandidatePair, StunProtocol

from .media import MediaError


class _TcpProtocol(StunProtocol, asyncio.Protocol):
    def __init__(self, connection, candidate):
        super().__init__(connection)
        self.local_candidate = candidate
        self.transport = None
        self.buffer = bytearray()

    def connection_made(self, transport):
        super().connection_made(transport)
        self.peer = transport.get_extra_info("peername")
        self.local_candidate.host = transport.get_extra_info("sockname")[0]

    def data_received(self, data):
        self.buffer.extend(data)
        while len(self.buffer) >= 2:
            end = 2 + int.from_bytes(self.buffer[:2], "big")
            if len(self.buffer) < end:
                return
            frame = bytes(self.buffer[2:end])
            del self.buffer[:end]
            if frame:
                self.datagram_received(frame, self.peer)

    async def request(self, request, addr, integrity_key=None, retransmissions=None):
        if self.transport is None:
            try:
                await asyncio.wait_for(
                    asyncio.get_running_loop().create_connection(lambda: self, *addr),
                    timeout=4,
                )
            except (OSError, TimeoutError) as exc:
                raise stun.TransactionTimeout() from exc
        if self.transport.is_closing():
            raise stun.TransactionTimeout()
        retries = 1 if retransmissions is None else retransmissions
        return await super().request(request, addr, integrity_key, retries)

    def _write_frame(self, frame):
        self.transport.write(len(frame).to_bytes(2, "big") + frame)

    def send_stun(self, message, addr):
        self._write_frame(bytes(message))

    async def send_data(self, data, addr):
        if self.transport.is_closing():
            raise ConnectionError("ICE TCP connection closed")
        self._write_frame(data)

    async def close(self):
        if self.transport is not None:
            if self.transport.get_write_buffer_size():
                # A dead network never takes the rest, and waiting for that
                # would keep the call up for good.
                self.transport.abort()
            await super().close()


class _TcpConnection(Connection):
    async def gather_candidates(self):
        # Cosmos JOIN sends ICE credentials. The route for each active TCP
        # candidate is chosen by the OS when we connect to the answer's address.
        self._local_candidates_start = True
        self._local_candidates_end = True

    def _pair_remote_candidate(self, remote):
        if remote.transport.lower() != "tcp":
            return super()._pair_remote_candidate(remote)
        if remote.tcptype != "passive":
            return
        if any(pair.remote_candidate is remote for pair in self._check_list):
            return
        host = "::" if ":" in remote.host else "0.0.0.0"
        local = Candidate(
            candidate_foundation("host", "tcp", host), remote.component, "tcp",
            candidate_priority(remote.component, "host"), host, 9, "host", tcptype="active",
        )
        protocol = _TcpProtocol(self, local)
        self._protocols.append(protocol)
        self._local_candidates.append(local)
        self._check_list.append(CandidatePair(protocol, remote))


def use_tcp(ice):
    """Install the TCP transport before aiortc gathers candidates."""
    gatherer = getattr(ice, "iceGatherer", None)
    if not (all(hasattr(ice, name) for name in ("_connection", "_recv", "_send"))
            and hasattr(gatherer, "_connection") and hasattr(Connection, "_pair_remote_candidate")):
        raise MediaError(f"Incompatible ICE-TCP internals (aiortc {version('aiortc')}, "
                         f"aioice {version('aioice')}). Reinstall muse-cli[voice].")
    connection = _TcpConnection(ice_controlling=False)
    ice._connection = connection
    gatherer._connection = connection
    ice._recv = connection.recv
    ice._send = connection.send
