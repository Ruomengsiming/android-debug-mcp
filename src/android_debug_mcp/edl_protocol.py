"""edl_protocol.py —— sahara / firehose 协议层（基于 edl_transport.EdlDeviceIO）。

仅做协议语义（帧、命令号、握手、XML 命令），不含 USB 字节流（edl_transport.py）。

事实纪律（docs/PHASE2-EDL-FEASIBILITY.md §4）：
- 命令号 / exec_cmd / mode / image_id 全部来自参考实现 ``sahara_defs.py``（bkerler/edl，GPLv3），
  可核查；凡不确定者标 ``verify``/``unverified``，不编造。
- 帧头统一 ``<II``（cmd, length）；**length 为整包字节数（含 8 字节头）**，与参考实现一致。
- firehose 的 XML 元素名 / 属性名是 **loader 厂商自定义**（``firehose.py`` 内），本模块使用常见
  能力名（configure/read/program/erase/nop），标 **verify**——真机行为**未验证**（本机无 9008 硬件）。

**诚实标注**：本模块代码已实现但**未经真机验证**（无 9008 硬件）。规格 §12 泛化规则：`unverified`
用于禁止「声称已验证」，不用于禁止实现。
"""

from __future__ import annotations

import struct
import xml.etree.ElementTree as ET
from typing import Any, Callable, Dict, List, Optional

# ============================================================
# sahara 常量（sahara_defs.py，可核查）
# ============================================================
CMD_HELLO_REQ = 0x1
CMD_HELLO_RSP = 0x2
CMD_READ_DATA = 0x3
CMD_END_TRANSFER = 0x4
CMD_DONE_REQ = 0x5
CMD_DONE_RSP = 0x6
CMD_RESET_REQ = 0x7
CMD_RESET_RSP = 0x8
CMD_MEMORY_DEBUG = 0x9
CMD_MEMORY_READ = 0xA
CMD_CMD_READY = 0xB
CMD_SWITCH_MODE = 0xC
CMD_EXECUTE_REQ = 0xD
CMD_EXECUTE_RSP = 0xE
CMD_EXECUTE_DATA = 0xF
CMD_64BIT_MEMORY_DEBUG = 0x10
CMD_64BIT_MEMORY_READ = 0x11
CMD_64BIT_MEMORY_READ_DATA = 0x12

EXEC_NOP = 0x00
EXEC_SERIAL_NUM_READ = 0x01
EXEC_MSM_HW_ID_READ = 0x02
EXEC_OEM_PK_HASH_READ = 0x03
EXEC_SWITCH_TO_DMSS_DLOAD = 0x04
EXEC_SWITCH_TO_STREAM_DLOAD = 0x05
EXEC_READ_DEBUG_DATA = 0x06
EXEC_GET_SOFTWARE_VERSION_SBL = 0x07
EXEC_GET_COMMAND_ID_LIST = 0x08
EXEC_GET_TRAINING_DATA = 0x09
EXEC_READ_CHIP_ID_V3 = 0x0A

MODE_IMAGE_TX_PENDING = 0x0
MODE_IMAGE_TX_COMPLETE = 0x1
MODE_MEMORY_DEBUG = 0x2
MODE_COMMAND = 0x3

IMAGE_ID_FIREHOSE = 0xC  # >=0xC = firehose；0x7=nandprg、0xB=enandprg

# 9008 是 vendor-class bulk 端点设备；bulk IN/OUT 端点地址（设备描述符，0x81/0x01 为常见默认）。
EP_BULK_IN = 0x81
EP_BULK_OUT = 0x01

# 默认扇区大小（GPT 分区表单位，verify：不同 loader 可能不同）。
SECTOR_SIZE = 512

# 分块读缓冲（避免单次 bulk 过长）。
_CHUNK = 0x4000


class SaharaError(Exception):
    """sahara 协议错误（业务层，不自动重试）。"""


def _send(io: Any, data: bytes, timeout_ms: Optional[int] = None) -> None:
    io.bulk_write(EP_BULK_OUT, data, timeout_ms)


def _recv(io: Any, timeout_ms: Optional[int] = None) -> tuple:
    """读一个 sahara 包：<II 头 (cmd, length=整包字节数) + 余下 (length-8) 字节。"""
    header = io.bulk_read(EP_BULK_IN, 8, timeout_ms)
    if len(header) < 8:
        # 首包可能分片；再读补齐（有限次）。
        for _ in range(4):
            more = io.bulk_read(EP_BULK_IN, 8 - len(header), timeout_ms)
            if not more:
                break
            header += more
            if len(header) >= 8:
                break
        if len(header) < 8:
            raise SaharaError(f"sahara 首包不足 8 字节: {len(header)}")
    cmd, length = struct.unpack("<II", header[:8])
    if length < 8:
        length = 8
    remaining = length - 8
    payload = b""
    while remaining > 0:
        chunk = io.bulk_read(EP_BULK_IN, min(remaining, _CHUNK), timeout_ms)
        if not chunk:
            break
        payload += chunk
        remaining -= len(chunk)
    return cmd, payload


def sahara_hello(io: Any, timeout_ms: Optional[int] = None) -> Dict[str, Any]:
    """sahara handshake：读 HELLO_REQ，回 HELLO_RSP，返回设备参数（§4.1）。"""
    cmd, payload = _recv(io, timeout_ms)
    if cmd == CMD_HELLO_REQ:
        # pkt_hello_req：cmd,length,version,version_supported,cmd_packet_length,mode,reserved1..6
        if len(payload) >= 40:
            fields = struct.unpack("<10I", payload[:40])
            version, version_supported, cmd_packet_length, mode = fields[0], fields[1], fields[2], fields[3]
        else:
            version, version_supported, cmd_packet_length, mode = 1, 1, 0x40, MODE_IMAGE_TX_PENDING
    elif b"<?xml" in payload or b"<?xml" in payload[:16]:
        # 设备直接发 firehose XML（跳过 sahara）→ 调用方应转 firehose。
        return {"version": 0, "version_supported": 0, "cmd_packet_length": 0, "mode": MODE_COMMAND, "firehose": True}
    elif cmd == CMD_READ_DATA:
        raise SaharaError("设备在 HELLO 阶段发 READ_DATA（意外）")
    else:
        raise SaharaError(f"sahara HELLO_REQ 期望 cmd=0x1，得到 0x{cmd:X}")
    rsp = struct.pack(
        "<IIIIIIIIIIII",
        CMD_HELLO_RSP, 0x30, 2, 1, 0, mode, 1, 2, 3, 4, 5, 6,
    )
    _send(io, rsp, timeout_ms)
    return {
        "version": version,
        "version_supported": version_supported,
        "cmd_packet_length": cmd_packet_length,
        "mode": mode,
        "firehose": False,
    }


def sahara_switch_mode(io: Any, mode: int, timeout_ms: Optional[int] = None) -> None:
    """切到指定 sahara 模式（COMMAND=0x3）。部分设备回 CMD_READY/END_TRANSFER，忽略（verify）。"""
    _send(io, struct.pack("<III", CMD_SWITCH_MODE, 0xC, mode), timeout_ms)


def sahara_execute(io: Any, exec_cmd: int, timeout_ms: Optional[int] = None) -> bytes:
    """在 COMMAND 模式执行一个 exec_cmd，返回 data_len 字节响应体（§4.2）。"""
    _send(io, struct.pack("<III", CMD_EXECUTE_REQ, 0xC, exec_cmd), timeout_ms)
    rsp_cmd, rsp = _recv(io, timeout_ms)
    if rsp_cmd != CMD_EXECUTE_RSP:
        raise SaharaError(f"EXECUTE_RSP 期望 0x{E:X}，得到 0x{rsp_cmd:X}")
    # EXECUTE_RSP = <IIII> cmd,len,client_cmd,data_len；去掉 8 字节头后余 client_cmd + data_len（8 字节）。
    if len(rsp) < 8:
        raise SaharaError(f"EXECUTE_RSP 过短: {len(rsp)}")
    data_len = struct.unpack("<I", rsp[4:8])[0]
    _send(io, struct.pack("<III", CMD_EXECUTE_DATA, 0xC, exec_cmd), timeout_ms)
    data = b""
    remaining = int(data_len)
    while remaining > 0:
        chunk = io.bulk_read(EP_BULK_IN, min(remaining, _CHUNK), timeout_ms)
        if not chunk:
            break
        data += chunk
        remaining -= len(chunk)
    return data


def sahara_read_chipinfo(io: Any, timeout_ms: Optional[int] = None) -> Dict[str, Any]:
    """读 chipinfo：serial / msm_hw_id / sbl_version（§4.2，字段依 sahara 版本取不同 exec_cmd）。

    返回 {chipId, elementId, swVersion, serial}。**emmcOrUfs 无法仅凭 sahara 判定**，调用方取 "unknown"。
    """
    hello = sahara_hello(io, timeout_ms)
    sahara_switch_mode(io, MODE_COMMAND, timeout_ms)
    serial_data = sahara_execute(io, EXEC_SERIAL_NUM_READ, timeout_ms)
    hw_data = sahara_execute(io, EXEC_MSM_HW_ID_READ, timeout_ms)
    sw_data = sahara_execute(io, EXEC_GET_SOFTWARE_VERSION_SBL, timeout_ms)
    serial = _as_text(serial_data)
    chip_id = None
    element_id = None
    if len(hw_data) >= 4:
        chip_id = struct.unpack("<I", hw_data[:4])[0]
        if len(hw_data) >= 8:
            element_id = struct.unpack("<I", hw_data[4:8])[0]
    sw_version = _as_text(sw_data)
    return {
        "chipId": chip_id,
        "elementId": element_id,
        "swVersion": sw_version,
        "serial": serial,
        "helloVersion": hello.get("version"),
        "cmdPacketLength": hello.get("cmd_packet_length"),
    }


def _as_text(data: bytes) -> str:
    return data.rstrip(b"\x00").decode("utf-8", errors="replace").strip()


def sahara_upload_loader(
    io: Any,
    image_path: str,
    image_id: int = IMAGE_ID_FIREHOSE,
    timeout_ms: Optional[int] = None,
    *,
    on_progress: Optional[Callable[[int, int], None]] = None,
) -> bool:
    """sahara 上传编程器：READ_DATA 循环切片发送，END_TRANSFER 后 DONE_REQ/RSP（§4.3）。

    **uploaded 判定**：sahara 传输完成 ≠ firehose 可用；真正「已加载」需后续 configure 成功
    （见 edl.py edl_upload_firehose 的 `uploaded` 语义——收到 `<?xml` 且 configure 成功）。
    """
    with open(image_path, "rb") as handle:
        image = handle.read()
    while True:
        cmd, payload = _recv(io, timeout_ms)
        if cmd in (CMD_READ_DATA, CMD_64BIT_MEMORY_READ_DATA):
            if len(payload) < 12:
                raise SaharaError(f"READ_DATA 过短: {len(payload)}")
            img_id, offset, length = struct.unpack("<III", payload[:12])
            if img_id not in (image_id, 0x7, 0xB):
                raise SaharaError(f"READ_DATA 请求未预期的 image_id: 0x{img_id:X}")
            chunk = image[offset: offset + length]
            if len(chunk) < length:
                chunk = chunk + b"\xFF" * (length - len(chunk))
            io.bulk_write(EP_BULK_OUT, chunk, timeout_ms)
            if on_progress:
                on_progress(offset + len(chunk), len(image))
        elif cmd == CMD_END_TRANSFER:
            if len(payload) >= 8:
                status = struct.unpack("<I", payload[4:8])[0]
                if status != 0:
                    raise SaharaError(f"END_TRANSFER image_tx_status=0x{status:X}（加载失败）")
            _send(io, struct.pack("<II", CMD_DONE_REQ, 0x8), timeout_ms)
            done_cmd, _ = _recv(io, timeout_ms)
            if done_cmd != CMD_DONE_RSP:
                raise SaharaError(f"DONE_RSP 期望 0x{CMD_DONE_RSP:X}，得到 0x{done_cmd:X}")
            return True
        elif cmd == CMD_HELLO_REQ:
            # 设备要求重新握手（reset 场景）；回 HELLO_RSP 后继续。
            sahara_hello(io, timeout_ms)
        else:
            raise SaharaError(f"上传循环收到未预期命令 0x{cmd:X}")


# ============================================================
# firehose（XML 命令；元素名/属性名为 loader 厂商自定义，verify）
# ============================================================
class FirehoseError(Exception):
    """firehose 协议错误。"""


def _send_xml(io: Any, xml_text: str, timeout_ms: Optional[int] = None) -> None:
    io.bulk_write(EP_BULK_OUT, xml_text.encode("utf-8"), timeout_ms)


def _recv_xml(io: Any, timeout_ms: Optional[int] = None) -> str:
    """读 firehose 响应 XML（直到出现闭合 `</data>`）。"""
    buf = b""
    while b"</data>" not in buf:
        chunk = io.bulk_read(EP_BULK_IN, _CHUNK, timeout_ms)
        if not chunk:
            break
        buf += chunk
        if len(buf) > 1 << 22:  # 4 MB 上限，防御异常
            break
    return buf.decode("utf-8", errors="replace")


def _parse_xml(text: str) -> ET.Element:
    try:
        return ET.fromstring(text)
    except ET.ParseError as exc:
        raise FirehoseError(f"firehose 响应 XML 解析失败: {exc}") from exc


def firehose_command(io: Any, xml_text: str, timeout_ms: Optional[int] = None) -> ET.Element:
    """发一条 firehose 命令并解析响应（`<data>...</data>`）。"""
    _send_xml(io, xml_text, timeout_ms)
    resp_text = _recv_xml(io, timeout_ms)
    if not resp_text.strip():
        raise FirehoseError("firehose 无响应（可能为 skipresponse 设备）")
    root = _parse_xml(resp_text)
    _check_status(root)
    return root


def _check_status(root: ET.Element) -> None:
    if root.tag != "data":
        raise FirehoseError(f"firehose 响应根元素非 <data>: {root.tag}")
    status = root.find("response")
    if status is not None and status.get("status") == "fail":
        raise FirehoseError(f"firehose 命令失败: {status.get('error', '') or status.get('errorMessage', '')}")


def firehose_configure(io: Any, timeout_ms: Optional[int] = None) -> Dict[str, Any]:
    """configure：查询 supported_functions / target_name / max_payload_size（§4.4）。"""
    root = firehose_command(io, "<data><configure /></data>", timeout_ms)
    cfg = root.find("configure")
    out: Dict[str, Any] = {"supported_functions": [], "target_name": None, "max_payload_size": None}
    if cfg is None:
        return out
    out["target_name"] = cfg.get("TargetName") or cfg.get("target_name")
    out["max_payload_size"] = cfg.get("MaxPayloadSize") or cfg.get("max_payload_size")
    funcs = cfg.get("supported_functions", "")
    out["supported_functions"] = [f.strip() for f in funcs.split(",") if f.strip()]
    return out


def firehose_read(io: Any, start_sector: int, num_sectors: int, sector_size: int = SECTOR_SIZE, lun: int = 0,
                  timeout_ms: Optional[int] = None) -> bytes:
    """firehose 读 `num_sectors` 个扇区（start_sector 起，指定 lun），返回原始字节（§4.6）。"""
    payload = int(num_sectors) * int(sector_size)
    xml = (
        f'<data><read lbl="read" start_sector="{int(start_sector)}" '
        f'num_partition_sectors="{int(num_sectors)}" sector_size="{int(sector_size)}" lun="{int(lun)}" /></data>'
    )
    firehose_command(io, xml, timeout_ms)
    data = b""
    remaining = payload
    while remaining > 0:
        chunk = io.bulk_read(EP_BULK_IN, min(remaining, _CHUNK), timeout_ms)
        if not chunk:
            break
        data += chunk
        remaining -= len(chunk)
    return data


def firehose_program(io: Any, partition: str, data: bytes, sector_size: int = SECTOR_SIZE, lun: int = 0,
                     timeout_ms: Optional[int] = None) -> None:
    """firehose program 写分区（§4.6；按扇区分块）。"""
    num_sectors = (len(data) + sector_size - 1) // sector_size
    for idx in range(num_sectors):
        start = idx * sector_size
        chunk = data[start: start + sector_size]
        if len(chunk) < sector_size:
            chunk = chunk + b"\x00" * (sector_size - len(chunk))
        xml = (
            f'<data><program SECTOR_SIZE_IN_BYTES="{int(sector_size)}" num_partition_sectors="1" '
            f'start_sector="{start // sector_size}" physical_partition_number="{int(lun)}" '
            f'sparse="false" zero_out="false" skip="0" partition="{partition}" /></data>'
        )
        # program 响应的数据段先于 XML；firehose 命令先发 XML 再发数据（verify）。
        _send_xml(io, xml, timeout_ms)
        io.bulk_write(EP_BULK_OUT, chunk, timeout_ms)
        _recv_xml(io, timeout_ms)


def firehose_erase(io: Any, partition: str, start_sector: int, num_sectors: int, sector_size: int = SECTOR_SIZE,
                   lun: int = 0, timeout_ms: Optional[int] = None) -> None:
    """firehose erase 分区（§4.6）。"""
    xml = (
        f'<data><erase partition="{partition}" num_partition_sectors="{int(num_sectors)}" '
        f'start_sector="{int(start_sector)}" physical_partition_number="{int(lun)}" /></data>'
    )
    firehose_command(io, xml, timeout_ms)


# ============================================================
# GPT 解析（§4.5；verify：默认 0 时的自动推断未核）
# ============================================================
_GPT_SIGNATURE = b"EFI PART"


def parse_gpt(data: bytes, sector_size: int = SECTOR_SIZE) -> List[Dict[str, Any]]:
    """解析 GPT 头 + 分区项（返回 {name, startSector, sizeSectors, type}）。"""
    if len(data) < sector_size + 128:
        return []
    header = data[sector_size: sector_size + 92]
    if header[:8] != _GPT_SIGNATURE:
        return []
    num_entries = struct.unpack("<I", header[80:84])[0]
    entry_size = struct.unpack("<I", header[84:88])[0]
    first_lba = struct.unpack("<Q", header[72:80])[0]
    entry_start_byte = sector_size + int(first_lba) * sector_size
    partitions: List[Dict[str, Any]] = []
    if num_entries == 0 or entry_size == 0 or entry_size < 56:
        return partitions
    for i in range(num_entries):
        off = entry_start_byte + i * entry_size
        if off + 56 > len(data):
            break
        entry = data[off: off + entry_size]
        type_guid = _guid_le(entry[0:16])
        if type_guid == "00000000-0000-0000-0000-000000000000":
            continue
        first = struct.unpack("<Q", entry[32:40])[0]
        last = struct.unpack("<Q", entry[40:48])[0]
        name_bytes = entry[56: 56 + 72]
        name = _gpt_name(name_bytes)
        partitions.append(
            {
                "name": name,
                "startSector": first,
                "sizeSectors": max(last - first + 1, 0),
                "type": type_guid,
            }
        )
    return partitions


def _guid_le(raw: bytes) -> str:
    if len(raw) < 16:
        return ""
    d1 = struct.unpack("<I", raw[0:4])[0]
    d2 = struct.unpack("<H", raw[4:6])[0]
    d3 = struct.unpack("<H", raw[6:8])[0]
    return f"{d1:08x}-{d2:04x}-{d3:04x}-{raw[8:10].hex()}-{raw[10:16].hex()}"


def _gpt_name(raw: bytes) -> str:
    # GPT 分区名为 UTF-16LE；去尾随空字符。
    return raw.decode("utf-16-le", errors="replace").rstrip("\x00").strip()


def firehose_read_gpt(io: Any, sector_size: int = SECTOR_SIZE, lun: int = 0,
                      timeout_ms: Optional[int] = None) -> List[Dict[str, Any]]:
    """读 GPT 表（头部 + 项区），解析分区表。verify：gpt-* 参数默认 0 时可能需显式（设备/loader 相关）。"""
    # 读头部 34 个扇区（GPT 头 + 128 项 × 128 B 常见；默认读足量，verify）。
    data = firehose_read(io, 0, 34, sector_size, lun, timeout_ms)
    return parse_gpt(data, sector_size)
