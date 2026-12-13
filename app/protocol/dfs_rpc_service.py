"""Limited original DistributedFile RPC over an explicitly nonfragmented path.

SMB secrets remain in memory. Storage providers handle lookup and the phone's
requests to replace an incoming descriptor or clear a restore marker.
"""
import importlib.util
from dataclasses import dataclass
import json
from pathlib import Path
import re
import struct
import sys

from channel_data_socket import _read_tlv, _tlv

try:
    import distributedfile_wire as codec
except ModuleNotFoundError as exc:
    if exc.name != 'distributedfile_wire':
        raise
    # Source checkout layout. A deployed bundle should ship this same codec
    # beside this module, or provide its existing rpc-bridge on PYTHONPATH.
    codec_path = Path(__file__).resolve().parent.parent / 'rpc-bridge/distributedfile_wire.py'
    if not codec_path.is_file():
        raise ImportError('Ship the original distributedfile_wire.py RPC codec') from exc
    spec = importlib.util.spec_from_file_location('distributedfile_wire', codec_path)
    codec = importlib.util.module_from_spec(spec)
    sys.modules['distributedfile_wire'] = codec
    spec.loader.exec_module(codec)

SambaUserInfo = codec.SambaUserInfo
PathInfo = codec.PathInfo


@dataclass(frozen=True, repr=False)
class NPacket:
    kind: int
    message_id: int
    payload: bytes


def encode_npacket(payload, *, message_id=0):
    """Original BySocket Packet.fromBytes/fromMessage TLV, before GCM.

    Root(type101,tagffff) carries kindBE16 then its group(type100,tag=kind).
    kind1 has one bytes child(type5,tag0). kind5 additionally has a uint16
    message-id child(type7,tag1). Ordinary Java RPC uses kind1 only.
    """
    if not isinstance(payload, bytes) or not 0 < len(payload) <= 1024:
        raise ValueError('NPacket payload exceeds the small demo bound')
    if type(message_id) is not int or not 0 <= message_id <= 0xffff:
        raise ValueError('Invalid NPacket uint16 message id')
    kind = 5 if message_id else 1
    children = _tlv(5, 0, payload)
    if message_id:
        children += _tlv(7, 1, struct.pack('>H', message_id))
    return _tlv(0x101, 0xffff, struct.pack('>H', kind) + _tlv(0x100, kind, children))


def decode_npacket(wire):
    if not isinstance(wire, bytes) or not 26 < len(wire) <= 1060:
        raise ValueError('Invalid small NPacket envelope')
    node_type, tag, body, end = _read_tlv(wire)
    if (node_type, tag) != (0x101, 0xffff) or end != len(wire) or len(body) < 2:
        raise ValueError('Invalid NPacket root')
    kind = struct.unpack_from('>H', body)[0]
    if kind not in (1, 5):
        raise ValueError('Unsupported application NPacket kind')
    group_type, group_tag, children, group_end = _read_tlv(body, 2)
    if (group_type, group_tag) != (0x100, kind) or group_end != len(body):
        raise ValueError('Invalid NPacket group')
    values = {}
    offset = 0
    while offset < len(children):
        child_type, child_tag, payload, offset = _read_tlv(children, offset)
        if child_tag in values:
            raise ValueError('Duplicate NPacket field')
        if (child_type, child_tag) == (5, 0):
            if not 0 < len(payload) <= 1024:
                raise ValueError('Invalid NPacket bytes field')
            values[0] = payload
        elif kind == 5 and (child_type, child_tag) == (7, 1) and len(payload) == 2:
            values[1] = struct.unpack('>H', payload)[0]
        else:
            raise ValueError('Unexpected NPacket field')
    if set(values) != ({0, 1} if kind == 5 else {0}):
        raise ValueError('Missing NPacket field')
    return NPacket(kind, values.get(1, 0), values[0])


def _no_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate JSON key')
        result[key] = value
    return result


def _no_nonfinite(_value):
    raise ValueError('Nonfinite JSON constant')


def _java_id(value):
    return type(value) is int and -(1 << 31) <= value < (1 << 31)


def _absolute_path(value):
    """Accept a canonical DFS absolute path, never an SMB URL or local path.

    The caller-owned provider must also confine lookups to its advertised test
    root. Pass the validated original string unchanged so no URL decoding or
    path normalization can silently redirect a lookup.
    """
    if (not isinstance(value, str) or not value.startswith('/') or
            '\\' in value or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise ValueError('Expected DFS absolute path')
    if value != '/' and any(part in ('', '.', '..') for part in value[1:].split('/')):
        raise ValueError('Expected canonical DFS absolute path')
    return value


class DfsRpcService:
    """Callable SDK Packet adapter for a confirmed raw, no-fragment branch.

    path_info_provider(peer_device_id)->list[PathInfo] supplies actual accessible
    SMB paths and capacity; this class invents no NAS path-type enumeration.
    Optional exists_provider(peer_short_id, absolute_path)->bool performs actual
    read-only lookups inside that provider's advertised root. Without it,
    isExist is unavailable. Its path is the original /share/path, not smb://.
    Set fragment_negotiated only from the real SDK socket negotiation. If true,
    this limited adapter refuses to decode or emit raw packets, even below1KiB.
    """
    supports_fragment = False

    def __init__(self, server_device_id, smb_info, path_info_provider, *,
                 expected_peer_device_id=None, exists_provider=None, remove_metadata=None, fragment_negotiated=False,
                 max_message_bytes=1024):
        if not isinstance(server_device_id, str) or not server_device_id or '\0' in server_device_id:
            raise ValueError('Expected own server device id')
        if not isinstance(smb_info, SambaUserInfo):
            raise ValueError('Expected in-memory SambaUserInfo')
        smb_info.to_wire()
        if not callable(path_info_provider):
            raise ValueError('Expected actual SMB path-info provider')
        if exists_provider is not None and not callable(exists_provider):
            raise ValueError('Expected read-only exists provider or None')
        if remove_metadata is not None and not callable(remove_metadata):
            raise ValueError('Expected metadata provider or None')
        if type(fragment_negotiated) is not bool or fragment_negotiated:
            raise ValueError('Raw RPC adapter requires fragment negotiation disabled')
        if type(max_message_bytes) is not int or not 128 <= max_message_bytes <= 1024:
            raise ValueError('Small RPC bound must be128..1024bytes')
        self.server_device_id = server_device_id
        self.smb_info = smb_info
        self.path_info_provider = path_info_provider
        self.exists_provider = exists_provider
        self.remove_metadata = remove_metadata
        self.peer_device_id = expected_peer_device_id
        self.fragment_negotiated = fragment_negotiated
        self.max_message_bytes = max_message_bytes
        self.initialized = False
        self._pending = set()
        self._next_id = 1
        self.callback_error_count = 0

    def _decode(self, raw):
        if self.fragment_negotiated:
            raise ValueError('SDK fragment framing requires a separate decoder')
        if not isinstance(raw, bytes) or not 0 < len(raw) <= self.max_message_bytes or raw[:1] != b'{':
            raise ValueError('Expected small raw UTF-8 JSON-RPC packet')
        try:
            message = json.loads(raw.decode('utf-8'), object_pairs_hook=_no_duplicate_keys,
                                 parse_constant=_no_nonfinite)
        except (ValueError, UnicodeError, RecursionError) as exc:
            raise ValueError('Invalid strict JSON-RPC packet') from exc
        # Reuse the established Java-derived handle/method and version checks.
        codec.decode(raw)
        if 'id' not in message or not _java_id(message['id']):
            raise ValueError('Supported synchronous RPC requires a Java int id')
        if 'method' in message:
            if set(message) - {'jsonrpc', 'id', 'method', 'params'}:
                raise ValueError('Unexpected RPC request fields')
        else:
            if set(message) - {'jsonrpc', 'id', 'result', 'error'} or ('result' in message) == ('error' in message):
                raise ValueError('Unexpected RPC response fields')
        return message

    def _encode(self, message):
        raw = codec.encode(message)
        if len(raw) > self.max_message_bytes:
            raise ValueError('RPC response exceeds the nonfragmented demo bound')
        return raw

    def _peer(self, value):
        if not isinstance(value, str) or not value or '\0' in value or len(value) > 512:
            raise ValueError('Invalid peer device id')
        if self.peer_device_id is not None and value != self.peer_device_id:
            raise ValueError('RPC device id changed within the authenticated channel')
        return value

    def _callback_id(self, exclude):
        if len(self._pending) >= 128:
            raise ValueError('Too many pending init callbacks')
        while self._next_id in self._pending or self._next_id == exclude:
            self._next_id = 1 if self._next_id == 0x7fffffff else self._next_id + 1
        value = self._next_id
        self._next_id = 1 if value == 0x7fffffff else value + 1
        return value

    def handle_json(self, raw):
        message = self._decode(raw)
        request_id = message['id']
        if 'method' not in message:
            if request_id not in self._pending:
                raise ValueError('RPC response does not match a pending callback')
            if 'error' in message:
                self.callback_error_count += 1
            elif message['result'] is not None:
                raise ValueError('Void init callback returned a non-null result')
            self._pending.remove(request_id)
            return []
        method = message['method']
        params = message.get('params')
        if method == 'distributedfile.init':
            try:
                if not isinstance(params, list) or len(params) != 2:
                    raise ValueError('Invalid init parameters')
                peer = self._peer(params[0])
                callback = codec.ServiceRef.from_status_callback(params[1])
            except ValueError:
                return [self._encode(codec.error(-32602, 'Invalid params', request_id=request_id))]
            callback_id = self._callback_id(request_id)
            output = [self._encode(codec.success(request_id, None)),
                self._encode(codec.init_callback(callback, self.server_device_id, 0,
                                                 self.smb_info, request_id=callback_id))]
            self.peer_device_id = peer
            self.initialized = True
            self._pending.add(callback_id)
            return output
        if method == 'distributedfile.getPathInfo':
            try:
                if not isinstance(params, list) or len(params) != 1:
                    raise ValueError('Invalid getPathInfo parameters')
                peer = self._peer(params[0])
            except ValueError:
                return [self._encode(codec.error(-32602, 'Invalid params', request_id=request_id))]
            try:
                paths = self.path_info_provider(peer)
            except (OSError, ValueError):
                return [self._encode(codec.error(-32603, 'Storage path unavailable', request_id=request_id))]
            if not isinstance(paths, list) or not all(isinstance(path, PathInfo) for path in paths):
                raise ValueError('SMB path-info provider must return PathInfo list')
            output = self._encode(codec.success(request_id, paths))
            self.peer_device_id = peer
            return [output]
        if method in ('distributedfile.isExist', 'distributedfile.removeDirectory'):
            removing = method == 'distributedfile.removeDirectory'
            provider = self.remove_metadata if removing else self.exists_provider
            if provider is None:
                return [self._encode(codec.error(-32601, 'Method unavailable', request_id=request_id))]
            try:
                if not isinstance(params, list) or len(params) != 2:
                    raise ValueError('Invalid isExist parameters')
                peer = self._peer(params[0])
                if not re.fullmatch(r'[0-9A-Fa-f]{8}', peer):
                    raise ValueError('Expected public short device id')
                path = _absolute_path(params[1])
            except ValueError:
                return [self._encode(codec.error(-32602, 'Invalid params', request_id=request_id))]
            try:
                result = provider(peer, path)
                if removing:
                    result = 0
                elif type(result) is not bool:
                    raise ValueError('Exists provider must return bool')
            except Exception:
                # Never report an unavailable filesystem as "does not exist",
                # or reflect a provider exception that may contain credentials.
                return [self._encode(codec.error(-32603, 'Filesystem lookup failed', request_id=request_id))]
            self.peer_device_id = peer
            return [self._encode(codec.success(request_id, result))]
        return [self._encode(codec.error(-32601, 'Method not found', request_id=request_id))]

    def handle_npacket(self, packet_wire):
        """Consume one decrypted SocketPacket, return unencrypted reply NPackets."""
        packet = decode_npacket(packet_wire)
        if packet.kind != 1 or packet.message_id:
            raise ValueError('Typed NPacket application messages are unsupported by RPC')
        return [encode_npacket(raw) for raw in self.handle_json(packet.payload)]

    def __call__(self, packet_wire, header_message_id):
        # Original LyraRpcTransport.send uses Packet.fromBytes, not fromMessage.
        if type(header_message_id) is not int or header_message_id != 0:
            raise ValueError('Typed/synchronous SDK Packet message IDs are unsupported')
        return [(0, wire) for wire in self.handle_npacket(packet_wire)]
