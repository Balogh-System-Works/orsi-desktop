"""Identify the loopback listener without sending probes to an unrelated service."""
import ctypes as C
import socket
import struct
from time import monotonic, sleep

from app.runtime.owned_process import _api, _JobProcessIds


def _listeners(port):
    # TCP_TABLE_OWNER_PID_LISTENER. Include both address families, including
    # wildcard binds and localhost resolution. Reject ambiguous ports.
    owners = set()
    for family, row, port_index in ((socket.AF_INET, "<6I", 2), (socket.AF_INET6, "<14I", 5)):
        size = C.c_ulong()
        table = None
        for _ in range(4):
            status = C.windll.iphlpapi.GetExtendedTcpTable(table, C.byref(size), False, family, 3, 0)
            if status == 0 and table is not None:
                break
            if status != 122 or size.value > 16 * 1024**2:
                raise OSError("Preview listener lookup failed.")
            table = C.create_string_buffer(size.value)
        else:
            raise OSError("Preview listener table did not settle.")
        for i in range(struct.unpack_from("<I", table)[0]):
            fields = struct.unpack_from(row, table, 4 + i * struct.calcsize(row))
            if socket.ntohs(fields[port_index] & 65535) == port:
                owners.add(fields[-1])
    return owners


def owned_listener(port, server):
    if server.poll() is not None:
        return False
    owners = _listeners(port)
    if not owners:
        return False
    if owners == {server.pid}:
        return True
    # npm can start a child listener. The current worker's innermost Job
    # Object belongs to this single inspection and is released on cancellation.
    members = _JobProcessIds()
    if not _api().QueryInformationJobObject(None, 3, C.byref(members), C.sizeof(members), None):
        raise OSError("Cannot establish preview ownership.")
    ids = set(members.pids[:members.count])
    if server.pid not in ids or not owners <= ids:
        raise OSError("The port belongs to another process.")
    return True


def await_listener(port, server, timeout):
    deadline = monotonic() + min(10, timeout)
    while not owned_listener(port, server):
        if server.poll() is not None or monotonic() >= deadline:
            return False
        sleep(.05)
    return True
