"""Self-contained TCP proxy executed by a transient, sandboxed systemd service.

The service receives validated arguments and this program as an inline command.
It never imports modules or reads executable configuration from VM storage.
"""

import asyncio
import os
import socket
import sys


async def copy_stream(source: asyncio.StreamReader, destination: asyncio.StreamWriter) -> None:
    while data := await source.read(65536):
        destination.write(data)
        await destination.drain()
    destination.write_eof()


async def proxy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, target: str, port: int, mark: int) -> None:
    upstream = None
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        # The mark identifies only outgoing guest connections to the kernel guard.
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_MARK, mark)
        sock.setblocking(False)
        await asyncio.wait_for(asyncio.get_running_loop().sock_connect(sock, (target, port)), 10)
        remote_reader, upstream = await asyncio.open_connection(sock=sock)
        tasks = [asyncio.create_task(copy_stream(reader, upstream)), asyncio.create_task(copy_stream(remote_reader, writer))]
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    except (OSError, TimeoutError):
        pass
    finally:
        if upstream is not None:
            upstream.close()
        else:
            sock.close()
        writer.close()


async def serve(host: str, host_port: int, target: str, guest_port: int, mark: int) -> None:
    async def connected(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await proxy(reader, writer, target, guest_port, mark)

    server = await asyncio.start_server(connected, host, host_port, family=socket.AF_INET)
    # Type=notify reports bind failures to the caller synchronously.
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as notify:
        address = os.environ["NOTIFY_SOCKET"]
        notify.connect("\0" + address[1:] if address.startswith("@") else address)
        notify.sendall(b"READY=1")
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(serve(sys.argv[1], int(sys.argv[2]), sys.argv[3], int(sys.argv[4]), int(sys.argv[5])))
