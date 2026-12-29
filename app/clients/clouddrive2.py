"""CloudDrive2 gRPC-Web 异步客户端。

基于 tv-workflow-Python 已验证的原生 Protobuf 编解码器，
改用 httpx.AsyncClient 实现全异步调用。
零 C++ 二进制依赖，跨平台运行。
"""

from __future__ import annotations

import asyncio
import logging
import struct
import urllib.parse
from datetime import datetime
from typing import Any

import httpx

from app.config import get_settings

log = logging.getLogger("mediaflow.clouddrive2")

_READ_RPC_METHODS = frozenset({"GetSubFiles", "FindFileByPath"})
_READ_RPC_MAX_RETRIES = 4
_READ_RPC_RETRY_BACKOFF_BASE = 1.0
_READ_RPC_RETRY_BACKOFF_MAX = 16.0
_RETRYABLE_HTTP_STATUS = frozenset({429, 502, 503, 504})
_RESETTABLE_TRANSPORT_ERRORS = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.RemoteProtocolError,
    httpx.ReadError,
    httpx.WriteError,
    httpx.PoolTimeout,
    OSError,
)
_RETRYABLE_TRANSPORT_ERRORS = _RESETTABLE_TRANSPORT_ERRORS + (
    httpx.TimeoutException,
    TimeoutError,
    asyncio.TimeoutError,
)


def _is_resettable_transport_error(exc: BaseException) -> bool:
    return isinstance(exc, _RESETTABLE_TRANSPORT_ERRORS)


def _is_retryable_rpc_error(exc: BaseException) -> bool:
    if isinstance(exc, _RETRYABLE_TRANSPORT_ERRORS):
        return True
    msg = str(exc)
    if "CloudDrive2 响应帧不完整" in msg or "CloudDrive2 响应缺少有效终态" in msg:
        return True
    for code in _RETRYABLE_HTTP_STATUS:
        if f"CloudDrive2 HTTP 错误 [{code}]" in msg:
            return True
    return False


# ──────────────────────────────────────────────────────────────────
# 轻量 Protobuf 编解码器
# ──────────────────────────────────────────────────────────────────

def _encode_varint(n: int) -> bytes:
    buf = bytearray()
    while n > 0x7F:
        buf.append((n & 0x7F) | 0x80)
        n >>= 7
    buf.append(n & 0x7F)
    return bytes(buf)


def _encode_field(field_num: int, wire_type: int, data: bytes) -> bytes:
    tag = (field_num << 3) | wire_type
    return _encode_varint(tag) + data


def _encode_string_field(field_num: int, s: str) -> bytes:
    b = s.encode("utf-8")
    return _encode_field(field_num, 2, _encode_varint(len(b)) + b)


def _encode_bool_field(field_num: int, b: bool) -> bytes:
    return _encode_field(field_num, 0, _encode_varint(1 if b else 0))


def _encode_int_field(field_num: int, n: int) -> bytes:
    return _encode_field(field_num, 0, _encode_varint(n))


def _decode_protobuf(buf: bytes) -> dict[int, list[Any]]:
    idx = 0
    fields: dict[int, list[Any]] = {}
    length = len(buf)
    while idx < length:
        key = 0
        shift = 0
        while idx < length:
            b = buf[idx]; idx += 1
            key |= (b & 0x7F) << shift
            if not (b & 0x80):
                break
            shift += 7
        field_num = key >> 3
        wire_type = key & 7
        if wire_type == 0:
            val = 0; shift = 0
            while idx < length:
                b = buf[idx]; idx += 1
                val |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
            fields.setdefault(field_num, []).append(val)
        elif wire_type == 2:
            val_len = 0; shift = 0
            while idx < length:
                b = buf[idx]; idx += 1
                val_len |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
            val = buf[idx:idx + val_len]; idx += val_len
            fields.setdefault(field_num, []).append(val)
        elif wire_type == 1:
            idx += 8
        elif wire_type == 5:
            idx += 4
        else:
            break
    return fields


def _make_grpc_frame(pb_buf: bytes, flag: int = 0x00) -> bytes:
    return struct.pack(">BI", flag, len(pb_buf)) + pb_buf


# ──────────────────────────────────────────────────────────────────
# 路径辅助
# ──────────────────────────────────────────────────────────────────

def _parent_dir(p: str) -> str:
    if not p or p == "/":
        return "/"
    normalized = p.rstrip("/")
    idx = normalized.rfind("/")
    return "/" if idx <= 0 else normalized[:idx]


def _base_name(p: str) -> str:
    if not p or p == "/":
        return ""
    return p.rstrip("/").rsplit("/", 1)[-1]


# ──────────────────────────────────────────────────────────────────
# 异常
# ──────────────────────────────────────────────────────────────────

class GrpcError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(f"CloudDrive2 gRPC 错误 [{status}]: {message}")
        self.status = status
        self.message = message


# ──────────────────────────────────────────────────────────────────
# 异步客户端
# ──────────────────────────────────────────────────────────────────

class CloudDrive2Client:
    """CloudDrive2 gRPC-Web 异步客户端。"""

    @staticmethod
    def _build_http_client(timeout: float = 30.0) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            timeout=timeout,
            verify=False,
            follow_redirects=False,
            limits=httpx.Limits(
                max_connections=20,
                max_keepalive_connections=10,
                keepalive_expiry=15.0,
            ),
        )

    def __init__(
        self,
        *,
        origin: str | None = None,
        token: str | None = None,
        timeout: float = 30.0,
    ) -> None:
        settings = get_settings()
        raw_origin = settings.cd2_url if origin is None else origin
        raw_token = settings.cd2_token if token is None else token
        self.origin = str(raw_origin or "").strip().rstrip("/")
        self.token = str(raw_token or "").strip()
        self._default_timeout = max(1.0, float(timeout or 30.0))
        self._client = (
            self._build_http_client()
            if self._default_timeout == 30.0
            else self._build_http_client(self._default_timeout)
        )
        self._owned_client = self._client
        self._client_gen = 0
        self._client_lock = asyncio.Lock()
        self._retired_clients: list[httpx.AsyncClient] = []

    async def _reset_client_if_same(self, expected_gen: int) -> None:
        """连接/协议层故障时安全切换全新连接池，不强行中断其他并发协程正在飞行的请求。"""
        async with self._client_lock:
            if self._client_gen != expected_gen:
                return
            # 若外部测试注入了自定义 _client / MockTransport，保持原实例不覆盖
            if self._client is not self._owned_client:
                return
            old_client = self._client
            new_client = (
                self._build_http_client()
                if self._default_timeout == 30.0
                else self._build_http_client(self._default_timeout)
            )
            self._client = new_client
            self._owned_client = new_client
            self._client_gen += 1
            self._retired_clients.append(old_client)
            # 防止长时间运行堆积过多旧实例：只保留最近 4 个待 close() 统一回收，更早的温和关闭
            while len(self._retired_clients) > 4:
                stale = self._retired_clients.pop(0)
                try:
                    await stale.aclose()
                except Exception:
                    pass

    async def _call_rpc(self, method: str, req_pb: bytes, timeout: int = 30) -> list[bytes]:
        """调用 CD2 gRPC-Web RPC 方法。"""
        url = f"{self.origin}/clouddrive.CloudDriveFileSrv/{method}"
        frame = _make_grpc_frame(req_pb)
        headers = {
            "Content-Type": "application/grpc-web+proto",
            "x-grpc-web": "1",
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/grpc-web+proto",
        }

        max_retries = _READ_RPC_MAX_RETRIES if method in _READ_RPC_METHODS else 0
        last_error: Exception | None = None

        for attempt in range(max_retries + 1):
            client = self._client
            client_gen = self._client_gen
            try:
                res = await client.post(url, content=frame, headers=headers, timeout=timeout)

                # 429 / 502 / 503 / 504 瞬态限流或网关错误退避重试
                if res.status_code in _RETRYABLE_HTTP_STATUS:
                    if attempt < max_retries:
                        delay = min(_READ_RPC_RETRY_BACKOFF_BASE * (2 ** attempt), _READ_RPC_RETRY_BACKOFF_MAX)
                        log.warning(
                            "CloudDrive2 %s HTTP %s（第 %d/%d 次重试，%.1fs 后重试）",
                            method, res.status_code, attempt + 1, max_retries, delay,
                        )
                        await asyncio.sleep(delay)
                        continue

                if res.status_code != 200:
                    raise RuntimeError(f"CloudDrive2 HTTP 错误 [{res.status_code}]: {res.text}")

                if "application/grpc-web" not in res.headers.get("content-type", "").lower():
                    raise RuntimeError("CloudDrive2 返回了非 gRPC-Web 响应")
                terminal_status = "grpc-status" in res.headers
                # Headers 中的 gRPC 状态
                if "grpc-status" in res.headers:
                    status = int(res.headers["grpc-status"])
                    msg = urllib.parse.unquote(res.headers.get("grpc-message", ""))
                    if status != 0:
                        raise GrpcError(status, msg)

                # 解码 gRPC-Web 数据帧
                raw = res.content
                ptr = 0
                data_frames: list[bytes] = []
                while ptr + 5 <= len(raw):
                    flag, payload_len = struct.unpack_from(">BI", raw, ptr)
                    if ptr + 5 + payload_len > len(raw):
                        raise RuntimeError("CloudDrive2 响应帧不完整")
                    payload = raw[ptr + 5: ptr + 5 + payload_len]
                    ptr += 5 + payload_len

                    if flag == 0x00:
                        data_frames.append(payload)
                    elif flag == 0x80:
                        trailer_str = payload.decode("utf-8", errors="replace")
                        status = 0; msg = ""
                        terminal_status = False
                        for line in trailer_str.split("\r\n"):
                            lower = line.lower()
                            if lower.startswith("grpc-status:"):
                                terminal_status = True
                                try: status = int(line.split(":")[1].strip())
                                except ValueError:
                                    raise RuntimeError("CloudDrive2 返回无效状态码")
                            elif lower.startswith("grpc-message:"):
                                msg = urllib.parse.unquote(line[line.find(":") + 1:].strip())
                        if status != 0:
                            raise GrpcError(status, msg)

                if ptr != len(raw) or not terminal_status:
                    raise RuntimeError("CloudDrive2 响应缺少有效终态")
                return data_frames

            except GrpcError:
                raise
            except Exception as e:
                last_error = e
                if attempt >= max_retries or not _is_retryable_rpc_error(e):
                    raise
                if _is_resettable_transport_error(e):
                    await self._reset_client_if_same(client_gen)
                delay = min(_READ_RPC_RETRY_BACKOFF_BASE * (2 ** attempt), _READ_RPC_RETRY_BACKOFF_MAX)
                log.warning(
                    "CloudDrive2 %s 调用异常（第 %d/%d 次重试，%.1fs 后重试）: %s",
                    method, attempt + 1, max_retries, delay, e,
                )
                await asyncio.sleep(delay)

        if last_error:
            raise last_error
        return []

    def _parse_file_entry(self, sf_buf: bytes, parent_path: str) -> dict[str, Any]:
        """解析单个文件/目录 protobuf 条目。"""
        f = _decode_protobuf(sf_buf)
        id_buf = (f.get(1) or [b""])[0]
        name_buf = (f.get(2) or [b""])[0]
        path_buf = (f.get(3) or [b""])[0]
        size_present = 4 in f
        size_val = (f.get(4) or [0])[0]
        is_dir_val = (f.get(30) or [0])[0]

        name = name_buf.decode("utf-8", errors="replace") if name_buf else ""
        full_path = (
            path_buf.decode("utf-8", errors="replace")
            if path_buf
            else (f"/{name}" if parent_path == "/" else f"{parent_path}/{name}")
        )
        is_dir = bool(is_dir_val == 1)

        modified = ""
        wt_buf = (f.get(7) or [None])[0]
        if wt_buf:
            wt = _decode_protobuf(wt_buf)
            sec = (wt.get(1) or [0])[0]
            if sec > 0:
                modified = datetime.fromtimestamp(sec).isoformat()

        return {
            "id": id_buf.decode("utf-8", errors="replace") if id_buf else "",
            "name": name,
            "path": full_path,
            "isDirectory": is_dir,
            "size": int(size_val) if size_val else 0,
            "size_known": bool(size_present or is_dir),
            "modified": modified,
        }

    async def list_files(self, dir_path: str, force_refresh: bool = False) -> list[dict[str, Any]]:
        """列出目录下所有文件/子目录。"""
        norm_path = dir_path.rstrip("/") if dir_path != "/" else "/"
        if not norm_path:
            norm_path = "/"

        req_pb = (
            _encode_string_field(1, norm_path) +
            _encode_bool_field(2, force_refresh)
        )
        frames = await self._call_rpc("GetSubFiles", req_pb)
        results: list[dict[str, Any]] = []

        for frame in frames:
            reply = _decode_protobuf(frame)
            sub_files = reply.get(1, [])
            for sf_buf in sub_files:
                results.append(self._parse_file_entry(sf_buf, norm_path))

        return results

    async def list_subdirectories(self, dir_path: str) -> list[dict[str, Any]]:
        """仅列出子目录（前端目录浏览器使用）。"""
        all_items = await self.list_files(dir_path)
        return [item for item in all_items if item["isDirectory"]]

    async def get_file_info(self, file_path: str) -> dict[str, Any] | None:
        """获取单个文件/目录的元信息。"""
        norm_path = file_path.rstrip("/") if file_path != "/" else "/"
        if norm_path == "/":
            return {"id": "root", "name": "", "path": "/", "isDirectory": True, "size": 0, "modified": ""}

        p_dir = _parent_dir(norm_path)
        b_name = _base_name(norm_path)
        req_pb = _encode_string_field(1, p_dir) + _encode_string_field(2, b_name)

        try:
            frames = await self._call_rpc("FindFileByPath", req_pb)
            if not frames:
                return None
            f = _decode_protobuf(frames[0])
            id_buf = (f.get(1) or [b""])[0]
            name_buf = (f.get(2) or [b""])[0]
            path_buf = (f.get(3) or [b""])[0]
            size_val = (f.get(4) or [0])[0]
            is_dir_val = (f.get(30) or [0])[0]

            modified = ""
            wt_buf = (f.get(7) or [None])[0]
            if wt_buf:
                wt = _decode_protobuf(wt_buf)
                sec = (wt.get(1) or [0])[0]
                if sec > 0:
                    modified = datetime.fromtimestamp(sec).isoformat()

            return {
                "id": id_buf.decode("utf-8", errors="replace") if id_buf else "",
                "name": name_buf.decode("utf-8", errors="replace") if name_buf else b_name,
                "path": path_buf.decode("utf-8", errors="replace") if path_buf else norm_path,
                "isDirectory": bool(is_dir_val == 1),
                "size": int(size_val) if size_val else 0,
                "modified": modified,
            }
        except GrpcError as ge:
            if ge.status == 5:  # NOT_FOUND
                return None
            raise

    async def move_file(self, source_path: str, target_parent_path: str, *, skip_existing: bool = False) -> dict[str, Any]:
        """移动文件/目录到目标父目录。"""
        norm_src = source_path.rstrip("/")
        norm_dest = target_parent_path.rstrip("/") or "/"
        req_pb = (
            _encode_string_field(1, norm_src) +
            _encode_string_field(2, norm_dest) +
            _encode_int_field(3, 2 if skip_existing else 0) +    # Skip / Overwrite
            _encode_bool_field(4, True)   # moveAcrossClouds
        )
        frames = await self._call_rpc("MoveFile", req_pb)
        if not frames:
            return {"success": True, "resultFilePaths": []}
        return self._decode_file_op_result(frames[0])

    async def rename_file(self, file_path: str, new_name: str) -> dict[str, Any]:
        """重命名文件/目录。"""
        norm_path = file_path.rstrip("/")
        clean_name = new_name.strip()
        req_pb = _encode_string_field(1, norm_path) + _encode_string_field(2, clean_name)
        frames = await self._call_rpc("RenameFile", req_pb)
        if not frames:
            return {"success": True}
        res = self._decode_file_op_result(frames[0])
        if not res.get("success", False):
            raise RuntimeError(f"CloudDrive2 重命名失败: {res.get('errorMessage') or '未知错误'}")
        return res

    async def delete_file(self, file_path: str) -> dict[str, Any]:
        """删除文件/目录（移至回收站）。"""
        norm_path = file_path.rstrip("/")
        req_pb = _encode_string_field(1, norm_path)
        frames = await self._call_rpc("DeleteFile", req_pb)
        if not frames:
            return {"success": True}
        res = self._decode_file_op_result(frames[0])
        if not res.get("success", False):
            raise RuntimeError(f"CloudDrive2 删除失败: {res.get('errorMessage') or '未知错误'}")
        return res

    async def mkdir(self, dir_path: str) -> dict[str, Any]:
        """创建目录。"""
        norm_path = dir_path.rstrip("/")
        p_dir = _parent_dir(norm_path)
        f_name = _base_name(norm_path)
        req_pb = _encode_string_field(1, p_dir) + _encode_string_field(2, f_name)
        frames = await self._call_rpc("CreateFolder", req_pb)
        if not frames:
            return {"success": True}
        outer = _decode_protobuf(frames[0])
        res_buf = (outer.get(2) or [None])[0]
        if res_buf:
            res = self._decode_file_op_result(res_buf)
            if not res["success"]:
                raise RuntimeError(f"CloudDrive2 创建目录失败: {res['errorMessage']}")
        return {"success": True}

    @staticmethod
    def _decode_file_op_result(buf: bytes) -> dict[str, Any]:
        fields = _decode_protobuf(buf)
        success_val = (fields.get(1) or [0])[0]
        err_msg_buf = (fields.get(2) or [b""])[0]
        paths = [b.decode("utf-8", errors="replace") for b in fields.get(3, [])]
        return {
            "success": bool(success_val == 1),
            "errorMessage": err_msg_buf.decode("utf-8", errors="replace") if err_msg_buf else "",
            "resultFilePaths": paths,
        }

    async def close(self) -> None:
        clients_to_close = [self._client, *self._retired_clients]
        self._retired_clients.clear()
        seen: set[int] = set()
        for cli in clients_to_close:
            if cli is None or id(cli) in seen:
                continue
            seen.add(id(cli))
            try:
                await cli.aclose()
            except Exception:
                pass
