#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""华为 4G CPE 短信 → 飞书 双向程序（树莓派适用）

功能
----
1. 轮询 CPE 短信收件箱，将新收到的短信推送到飞书群机器人；
2. 通过 /api/sms/sms-count-contact（老固件回退 /api/sms/sms-count）动态读取
   设备允许的最大短信条数 LocalMax —— 无需事先知道容量是多少；
3. 已用量达到阈值（默认 80%）时自动清理旧短信，防止"收件箱满导致
   收不到新短信"。清理只删除"已成功转发到飞书"的短信，并始终保留
   最新的 keep_newest 条。
4. （可选）在飞书里直接指挥机器人发短信：给飞书机器人发
   "手机号+内容"，程序调用 CPE 发送短信并回复发送状态。
   需在飞书开放平台创建企业自建应用（长连接模式，无需公网 IP），
   并在 config.ini 的 [feishu_app] 中填写 app_id/app_secret。

用法
----
    python3 main.py --config config.ini                # 常驻轮询（配置了飞书应用时同时监听发送指令）
    python3 main.py --config config.ini --info         # 查看设备与容量信息
    python3 main.py --config config.ini --once         # 只跑一轮（可配合 cron）
    python3 main.py --config config.ini --clean-now    # 立即清理旧短信
    python3 main.py --config config.ini --test-feishu  # 测试飞书连通性
    python3 main.py --config config.ini --send 13800138000 "你好"  # 命令行直接发短信

依赖：pip3 install -r requirements.txt
"""

from __future__ import annotations

import argparse
import base64
import configparser
import hashlib
import hmac
import json
import logging
import math
import os
import re
import sys
import threading
import time
from datetime import datetime
from urllib.parse import quote, urlparse

import requests
from huawei_lte_api.Client import Client
from huawei_lte_api.Connection import Connection
from huawei_lte_api.enums.sms import BoxTypeEnum, SortTypeEnum
from huawei_lte_api.Tools import Tools

LOG = logging.getLogger("sms2feishu")

MAX_STATE_KEYS = 5000  # 状态文件最多保留多少条"已转发"记录


def safe_int(value, default=0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def msg_key(phone: str, date_time: datetime, content: str) -> str:
    """短信唯一键。设备里的短信索引(Index)删除后会被复用，不能作为稳定标识，
    因此用 号码+时间+内容 的哈希。"""
    raw = "%s|%s|%s" % (phone, date_time.isoformat(), content)
    return hashlib.sha1(raw.encode("utf-8", "ignore")).hexdigest()


class FeishuBot:
    """飞书群自定义机器人，支持"签名校验"安全设置"""

    def __init__(self, webhook: str, secret: str = "") -> None:
        self.webhook = (webhook or "").strip()
        self.secret = (secret or "").strip()
        self.timeout = 10

    def _sign(self, timestamp: str) -> str:
        # 官方算法：string_to_sign = timestamp + "\n" + secret，
        # 以 string_to_sign 为 key 做 HMAC-SHA256（消息体为空），再 Base64
        string_to_sign = "%s\n%s" % (timestamp, self.secret)
        hmac_code = hmac.new(
            string_to_sign.encode("utf-8"), digestmod=hashlib.sha256
        ).digest()
        return base64.b64encode(hmac_code).decode("utf-8")

    def send_text(self, text: str, retries: int = 2) -> bool:
        if not self.webhook:
            LOG.error("未配置飞书 webhook，无法发送")
            return False
        payload = {"msg_type": "text", "content": {"text": text}}
        if self.secret:
            timestamp = str(int(time.time()))
            payload["timestamp"] = timestamp
            payload["sign"] = self._sign(timestamp)
        for attempt in range(1, retries + 2):
            try:
                resp = requests.post(self.webhook, json=payload, timeout=self.timeout)
                data = resp.json()
                code = data.get("code", data.get("StatusCode", -1))
                if code == 0:
                    return True
                LOG.warning(
                    "飞书返回错误: code=%s msg=%s",
                    code,
                    data.get("msg") or data.get("StatusMessage") or "",
                )
            except Exception as exc:
                LOG.warning("飞书请求异常（第 %d 次）: %s", attempt, exc)
            if attempt <= retries:
                time.sleep(2)
        return False


class State:
    """记录已转发短信：避免重启后重复推送，同时作为"允许删除"的白名单"""

    def __init__(self, path: str) -> None:
        self.path = path
        self.seen: list = []
        self.seen_set: set = set()
        self.first_run: bool = True
        self._load()

    def _load(self) -> None:
        if not os.path.exists(self.path):
            return
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            self.seen = list(data.get("seen", []))[-MAX_STATE_KEYS:]
            self.seen_set = set(self.seen)
            self.first_run = bool(data.get("first_run", True))
        except Exception as exc:
            LOG.warning("状态文件读取失败，按首次运行处理: %s", exc)

    def is_seen(self, key: str) -> bool:
        return key in self.seen_set

    def mark(self, key: str) -> None:
        if key not in self.seen_set:
            self.seen.append(key)
            self.seen_set.add(key)
            if len(self.seen) > MAX_STATE_KEYS:
                drop = self.seen[:-MAX_STATE_KEYS]
                self.seen = self.seen[-MAX_STATE_KEYS:]
                self.seen_set.difference_update(drop)
        self.first_run = False
        self.save()

    def save(self) -> None:
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "seen": self.seen,
                    "first_run": self.first_run,
                    "updated": datetime.now().isoformat(timespec="seconds"),
                },
                fh,
                ensure_ascii=False,
            )
        os.replace(tmp, self.path)


def load_config(path: str) -> argparse.Namespace:
    if not os.path.exists(path):
        raise SystemExit(
            "找不到配置文件: %s（可复制 config.example.ini 为 config.ini 后填写）" % path
        )
    cp = configparser.ConfigParser()
    with open(path, "r", encoding="utf-8") as fh:
        cp.read_file(fh)

    cfg = argparse.Namespace()
    cfg.host = cp.get("cpe", "host", fallback="http://192.168.8.1")
    cfg.username = cp.get("cpe", "username", fallback="admin")
    cfg.password = cp.get("cpe", "password", fallback="")
    cfg.timeout = cp.getfloat("cpe", "timeout", fallback=15)

    cfg.webhook = cp.get("feishu", "webhook", fallback="").strip()
    cfg.secret = cp.get("feishu", "secret", fallback="").strip()

    # 飞书自建应用（可选）：用于在飞书里接收"发短信"指令
    cfg.app_id = cp.get("feishu_app", "app_id", fallback="").strip()
    cfg.app_secret = cp.get("feishu_app", "app_secret", fallback="").strip()
    cfg.max_sms_len = cp.getint("feishu_app", "max_sms_len", fallback=140)

    cfg.interval = cp.getfloat("run", "interval", fallback=30)
    cfg.first_run_forward_all = cp.getboolean("run", "first_run_forward_all", fallback=True)
    cfg.state_file = cp.get("run", "state_file", fallback="state.json")

    cfg.threshold = cp.getfloat("capacity", "threshold", fallback=0.8)
    cfg.keep_newest = cp.getint("capacity", "keep_newest", fallback=20)

    if not 0.3 <= cfg.threshold <= 1.0:
        raise SystemExit("配置错误: [capacity] threshold 必须在 0.3~1.0 之间")
    if cfg.keep_newest < 0:
        raise SystemExit("配置错误: [capacity] keep_newest 不能为负数")
    return cfg


def build_connection_url(cfg: argparse.Namespace) -> str:
    """拼出 http://user:pass@host/ 形式的连接串（密码做 URL 转义）"""
    host = cfg.host.strip()
    if "://" not in host:
        host = "http://" + host
    parsed = urlparse(host)
    netloc = parsed.hostname or "192.168.8.1"
    if parsed.port:
        netloc = "%s:%s" % (netloc, parsed.port)
    if cfg.username or cfg.password:
        netloc = "%s:%s@%s" % (
            quote(cfg.username or "admin", safe=""),
            quote(cfg.password or "", safe=""),
            netloc,
        )
    return "%s://%s/" % (parsed.scheme or "http", netloc)


def read_capacity(client: Client):
    """读取短信容量，返回 (已用条数, 最大容量)；识别失败返回 (None, None)。

    优先 /api/sms/sms-count-contact（新固件），回退 /api/sms/sms-count（老固件）。
    其中 LocalMax 即设备允许保存的最大短信条数，程序据此动态识别，无需写死。
    """
    for fn in (client.sms.sms_count_contact, client.sms.sms_count):
        try:
            data = fn() or {}
        except Exception as exc:
            LOG.debug("容量接口调用失败: %s", exc)
            continue
        local_max = safe_int(data.get("LocalMax"))
        if local_max <= 0:
            continue
        used = safe_int(data.get("LocalUsed"))
        if used <= 0:
            used = sum(
                safe_int(data.get(k)) for k in ("LocalNew", "LocalUnread", "LocalRead")
            )
        return used, local_max
    return None, None


def _poll_send_status(client: Client, timeout: int = 20):
    """轮询 /api/sms/send-status 获取最近一条短信的发送结果。

    常见固件定义：SendStatus 0=发送中，1=发送成功，2=发送失败。
    返回 True=成功 / False=失败 / None=设备未提供该接口或超时未知。
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            data = client.sms.send_status() or {}
        except Exception:
            return None
        if not isinstance(data, dict) or data.get("SendStatus") is None:
            return None
        st = safe_int(data.get("SendStatus"), -1)
        if st == 1:
            return True
        if st == 2:
            return False
        time.sleep(1)
    return None


def send_sms_via_cpe(cfg: argparse.Namespace, phone: str, content: str):
    """通过 CPE 发送短信，返回 (是否成功, 状态描述)"""
    conn = Connection(build_connection_url(cfg), timeout=cfg.timeout)
    try:
        client = Client(conn)
        try:
            client.sms.send_sms(phone_numbers=[phone], message=content)
        except Exception as exc:
            return False, "发送指令被设备拒绝: %s" % exc
        result = _poll_send_status(client)
        if result is True:
            return True, "发送成功（设备已确认发出）"
        if result is False:
            return False, "发送失败（设备报告失败，请检查 SIM 卡状态/话费/信号）"
        return True, "发送指令已被设备接受，最终投递结果未知（该固件不提供发送状态）"
    finally:
        try:
            conn.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 飞书指令监听：在飞书里给机器人发 "手机号 内容"，自动调用 CPE 发短信并回复状态
# ---------------------------------------------------------------------------

HELP_TEXT = (
    "用法：直接发送「手机号 短信内容」\n"
    "例如：13800138000 你好，下午三点开会\n"
    "说明：号码与内容之间用空格分隔；群聊中请先 @机器人"
)

_recent_msg_ids: list = []  # 事件去重
_msg_id_lock = threading.Lock()


def parse_send_command(text: str):
    """解析「手机号 内容」格式，返回 (phone, content)；不合法返回 None"""
    text = re.sub(r"@_user_\d+", " ", text or "")  # 去掉群聊 @机器人 的占位符
    text = re.sub(r"^\s*发\s*送?\s*", "", text.strip())  # 容忍"发/发送"前缀
    m = re.match(r"^(\+?\d{5,20})\s+([\s\S]+)$", text.strip())
    if not m:
        return None
    return m.group(1), m.group(2).strip()


def start_feishu_listener(cfg: argparse.Namespace) -> bool:
    """启动飞书长连接监听（后台线程）。配置不完整或 SDK 缺失时返回 False"""
    if not (cfg.app_id and cfg.app_secret):
        LOG.info("未配置 [feishu_app] 的 app_id/app_secret，跳过飞书指令监听")
        return False
    try:
        import lark_oapi as lark
        from lark_oapi.api.im.v1 import P2ImMessageReceiveV1
    except ImportError:
        LOG.warning("未安装 lark-oapi（pip3 install lark-oapi），飞书指令监听不可用")
        return False

    lark_client = lark.Client.builder().app_id(cfg.app_id).app_secret(cfg.app_secret).build()

    def reply_text(message_id: str, text: str) -> None:
        try:
            req = (
                lark.api.im.v1.ReplyMessageRequest.builder()
                .message_id(message_id)
                .request_body(
                    lark.api.im.v1.ReplyMessageRequestBody.builder()
                    .msg_type("text")
                    .content(json.dumps({"text": text}, ensure_ascii=False))
                    .build()
                )
                .build()
            )
            resp = lark_client.im.v1.message.reply(req)
            if not resp.success():
                LOG.warning("飞书回复失败: code=%s msg=%s", resp.code, resp.msg)
        except Exception as exc:
            LOG.warning("飞书回复异常: %s", exc)

    def on_message(data: P2ImMessageReceiveV1) -> None:
        try:
            message = data.event.message
            message_id = message.message_id
            with _msg_id_lock:
                if message_id in _recent_msg_ids:
                    return
                _recent_msg_ids.append(message_id)
                if len(_recent_msg_ids) > 200:
                    del _recent_msg_ids[:100]
            if message.message_type != "text":
                reply_text(message_id, "只支持文本消息。" + HELP_TEXT)
                return
            text = json.loads(message.content or "{}").get("text", "")
            parsed = parse_send_command(text)
            if not parsed:
                reply_text(message_id, "格式不对哦。\n" + HELP_TEXT)
                return
            phone, content = parsed
            if len(content) > cfg.max_sms_len:
                reply_text(
                    message_id,
                    "内容过长（%d 字），请精简到 %d 字以内再发" % (len(content), cfg.max_sms_len),
                )
                return
            reply_text(message_id, "收到，正在通过 CPE 发送短信给 %s …" % phone)
            ok, status = send_sms_via_cpe(cfg, phone, content)
            LOG.info("飞书指令发短信 → %s：%s", phone, status)
            reply_text(
                message_id,
                "【短信发送%s】\n收件人: %s\n内容: %s\n状态: %s"
                % ("成功" if ok else "失败", phone, content, status),
            )
        except Exception as exc:
            LOG.error("处理飞书消息事件失败: %s", exc)

    def run_listener() -> None:
        while True:
            try:
                event_handler = (
                    lark.EventDispatcherHandler.builder("", "")
                    .register_p2_im_message_receive_v1(on_message)
                    .build()
                )
                ws_client = lark.ws.Client(
                    cfg.app_id,
                    cfg.app_secret,
                    event_handler=event_handler,
                    log_level=lark.LogLevel.WARNING,
                )
                ws_client.start()
            except Exception as exc:
                LOG.warning("飞书长连接断开: %s，5 秒后重连", exc)
            time.sleep(5)

    thread = threading.Thread(target=run_listener, name="feishu-listener", daemon=True)
    thread.start()
    LOG.info("飞书指令监听已启动（长连接模式）")
    return True


def forward_new_messages(client: Client, state: State, bot: FeishuBot, forward_all: bool) -> int:
    """拉取收件箱全部短信，把未转发过的推送到飞书，返回成功转发条数"""
    messages = list(client.sms.get_messages(box_type=BoxTypeEnum.LOCAL_INBOX))
    if not messages:
        LOG.info("收件箱为空")
        return 0
    messages.sort(key=lambda m: m.date_time)  # 旧的先发，飞书里阅读顺序更自然
    sent = 0
    for m in messages:
        key = msg_key(m.phone, m.date_time, m.content)
        if not forward_all and state.is_seen(key):
            continue
        text = "【CPE短信】\n发件人: %s\n时间: %s\n内容: %s" % (
            m.phone,
            m.date_time.strftime("%Y-%m-%d %H:%M:%S"),
            m.content,
        )
        if bot.send_text(text):
            state.mark(key)
            sent += 1
            LOG.info("已转发: %s %s", m.phone, m.date_time)
        else:
            LOG.error("转发失败（飞书不可达?），下轮重试: %s %s", m.phone, m.date_time)
    return sent


def collect_all_messages_oldest_first(client: Client) -> list:
    """按时间从旧到新取回收件箱全部短信（原始 dict，含 Index 字段）"""
    collected = []
    page = 1
    while page <= 50:  # 安全上限
        batch = client.sms.get_sms_list(
            page=page,
            box_type=BoxTypeEnum.LOCAL_INBOX,
            read_count=50,
            sort_type=SortTypeEnum.DATE,
            ascending=True,
        )
        total = safe_int(batch.get("Count"))
        messages = (batch.get("Messages") or {}).get("Message") or []
        if not messages:
            break
        collected.extend(messages)
        if total and len(collected) >= total:
            break
        page += 1
    return collected


def raw_key(raw: dict) -> str:
    date_str = raw.get("Date")
    dt = None
    if date_str:
        try:
            dt = Tools.string_to_datetime(date_str)
        except Exception:
            dt = None
    return msg_key(
        raw.get("Phone") or "", dt or datetime.min, raw.get("Content") or ""
    )


def cleanup(client: Client, state: State, bot: FeishuBot, cfg: argparse.Namespace,
            force: bool = False) -> None:
    """容量管理：达到阈值时删除旧短信。

    - 触发条件: 已用 >= LocalMax * threshold（force=True 时忽略阈值）
    - 删除目标: 从最旧的开始删，直到降到 LocalMax * (threshold - 10%) 以下
    - 安全策略: 只删已成功转发过的；始终保留最新 keep_newest 条
    """
    used, local_max = read_capacity(client)
    if not local_max:
        LOG.warning("无法从设备识别短信最大容量，跳过容量管理")
        return
    high = math.ceil(local_max * cfg.threshold)
    low = math.ceil(local_max * max(cfg.threshold - 0.1, 0.3))
    LOG.info("短信容量: %s/%s 条（自动清理阈值 %s 条）", used, local_max, high)

    if not force and used is not None and used < high:
        return
    if force:
        LOG.info("手动清理：将删除除最新 %d 条之外、已转发过的短信", cfg.keep_newest)

    all_msgs = collect_all_messages_oldest_first(client)
    candidates = all_msgs[: max(0, len(all_msgs) - cfg.keep_newest)]
    if not candidates:
        LOG.warning("当前短信都在保留范围内（keep_newest=%d），无可清理项", cfg.keep_newest)
        return

    deleted = 0
    for raw in candidates:
        if not state.is_seen(raw_key(raw)):
            LOG.info("跳过未转发过的短信 Index=%s（转发成功后才会删除）", raw.get("Index"))
            continue
        try:
            client.sms.delete_sms(safe_int(raw.get("Index"), -1))
            deleted += 1
        except Exception as exc:
            LOG.warning("删除 Index=%s 失败: %s", raw.get("Index"), exc)
        if not force and used is not None and (used - deleted) <= low:
            break

    if deleted:
        used_now, _ = read_capacity(client)
        LOG.info("清理完成：删除 %d 条，当前 %s/%s", deleted, used_now, local_max)
        bot.send_text(
            "【CPE短信清理】已自动删除旧短信 %d 条，当前存储 %s/%s 条。"
            % (deleted, used_now, local_max)
        )
    else:
        LOG.warning("没有可安全删除的短信：候选短信均未转发过，请先正常运行完成转发")


def run_cycle(cfg: argparse.Namespace, state: State, bot: FeishuBot) -> None:
    """一轮完整流程：登录 → 转发新短信 → 检查并管理容量"""
    conn = Connection(build_connection_url(cfg), timeout=cfg.timeout)
    try:
        client = Client(conn)
        forward_all = state.first_run and cfg.first_run_forward_all
        sent = forward_new_messages(client, state, bot, forward_all)
        if sent:
            LOG.info("本轮转发 %d 条短信", sent)
        state.first_run = False
        state.save()
        cleanup(client, state, bot, cfg)
    finally:
        try:
            conn.close()
        except Exception:
            pass


def show_info(cfg: argparse.Namespace) -> None:
    conn = Connection(build_connection_url(cfg), timeout=cfg.timeout)
    try:
        client = Client(conn)
        try:
            dev = client.device.information() or {}
            print("设备型号 : %s" % dev.get("DeviceName", "未知"))
            print("硬件版本 : %s" % dev.get("HardwareVersion", ""))
            print("固件版本 : %s" % dev.get("SoftwareVersion", ""))
        except Exception as exc:
            print("设备信息读取失败: %s" % exc)
        used, local_max = read_capacity(client)
        if local_max:
            print(
                "短信容量 : 已用 %s 条 / 最大 %s 条（使用率 %.0f%%）"
                % (used, local_max, used / local_max * 100)
            )
        else:
            print("短信容量 : 未能识别（该固件可能不提供 LocalMax 字段）")
    finally:
        try:
            conn.close()
        except Exception:
            pass


def main() -> None:
    parser = argparse.ArgumentParser(description="华为 4G CPE 短信转发到飞书")
    parser.add_argument("--config", default="config.ini", help="配置文件路径（默认 config.ini）")
    parser.add_argument("--once", action="store_true", help="只执行一轮后退出（可配合 cron）")
    parser.add_argument("--info", action="store_true", help="查看设备与短信容量信息后退出")
    parser.add_argument(
        "--clean-now",
        action="store_true",
        help="立即清理旧短信（忽略阈值；仍保留最新 keep_newest 条、只删已转发的）",
    )
    parser.add_argument("--test-feishu", action="store_true", help="向飞书发送一条测试消息后退出")
    parser.add_argument("--send", nargs=2, metavar=("手机号", "内容"),
                        help="通过 CPE 直接发送一条短信后退出（不依赖飞书）")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )

    cfg = load_config(args.config)
    # 相对路径的状态文件统一放在配置文件旁边，避免 systemd 工作目录差异
    if not os.path.isabs(cfg.state_file):
        cfg.state_file = os.path.join(
            os.path.dirname(os.path.abspath(args.config)), cfg.state_file
        )

    try:
        if args.info:
            show_info(cfg)
            return

        bot = FeishuBot(cfg.webhook, cfg.secret)

        if args.test_feishu:
            ok = bot.send_text("【CPE短信】飞书连通性测试成功")
            print("飞书发送%s" % ("成功" if ok else "失败，请检查 webhook/签名密钥/关键词设置"))
            return

        if args.send:
            ok, status = send_sms_via_cpe(cfg, args.send[0], args.send[1])
            print("发送%s：%s" % ("成功" if ok else "失败", status))
            return

        state = State(cfg.state_file)

        if args.clean_now:
            conn = Connection(build_connection_url(cfg), timeout=cfg.timeout)
            try:
                cleanup(Client(conn), state, bot, cfg, force=True)
            finally:
                try:
                    conn.close()
                except Exception:
                    pass
            return

        if args.once:
            run_cycle(cfg, state, bot)
            return

        LOG.info(
            "服务启动：轮询间隔 %.0f 秒，容量清理阈值 %.0f%%，保留最新 %d 条",
            cfg.interval,
            cfg.threshold * 100,
            cfg.keep_newest,
        )
        start_feishu_listener(cfg)
        while True:
            try:
                run_cycle(cfg, state, bot)
            except Exception as exc:
                LOG.error("本轮执行失败: %s", exc)
            time.sleep(max(5.0, cfg.interval))
    except KeyboardInterrupt:
        LOG.info("收到退出信号，结束。")
    except Exception as exc:
        LOG.error("执行失败: %s", exc)
        sys.exit(1)


if __name__ == "__main__":
    main()
