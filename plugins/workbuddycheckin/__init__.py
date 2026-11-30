# -*- coding: utf-8 -*-
"""
WorkBuddy + Trae 每日自动签到插件
- WorkBuddy：通过 refreshToken 调腾讯 WorkBuddy 接口完成每日签到（+100积分/天）
- Trae：通过 refreshToken 调 Trae（api.trae.cn）接口领取每日签到积分
支持：定时签到、详情页一键签到、远程命令/API 触发、消息通知策略配置。
"""
import base64
import hashlib
import json
import platform
import re
import secrets
import threading
import time
import uuid
from datetime import datetime, timedelta
from typing import List, Dict

import requests
from apscheduler.triggers.cron import CronTrigger

from app.core.config import settings
from app.core.event import eventmanager, EventType
from app.log import logger
from app.plugins import _PluginBase
from app.schemas.types import NotificationType

# Trae 客户端固定参数（逆向自官方客户端，客户端大版本升级后可能需要同步调整）
TRAE_APP_ID = "6eefa01c-1036-4c7e-9ca5-d891f63bfcd8"
TRAE_CLIENT_ID = "ono9krqynydwx5"
TRAE_IDE_VERSION = "3.3.67"
TRAE_IDE_VERSION_CODE = "20260401"


class TokenInvalidError(Exception):
    """refreshToken 已失效（被服务端拒绝），需要用户重新提取并填写"""
    def __init__(self, detail: str = ""):
        self.detail = detail
        super().__init__(detail or "refreshToken 已失效")


class WorkBuddyCheckin(_PluginBase):
    """WorkBuddy 每日自动签到"""

    # 插件元数据
    plugin_name = "WorkBuddyCheckin"
    plugin_desc = "WorkBuddy 与 Trae 每日自动签到：自动领取积分，支持设置页保存后立即执行一次、定时签到、远程触发、消息通知策略。"
    plugin_version = "1.8.0"
    plugin_author = "Cxquang"
    plugin_icon = "https://raw.githubusercontent.com/jxxghp/MoviePilot-Plugins/main/icons/autosignin.png"
    plugin_order = 100
    auth_level = 1

    # 私有属性
    _enabled = False
    _refresh_token = ""
    _uid = ""
    _cron = "0 8 * * *"
    _notify_mode = "always"  # always=每次通知 / fail=仅失败通知 / off=关闭通知
    _message_type = ""  # 通知消息类型（NotificationType 名称），留空=不指定，发送到全部渠道
    _base_url = "https://www.workbuddy.cn"
    _session = None
    # Trae 配置
    _trae_enabled = False
    _trae_access_token = ""   # 直接填入 accessToken 时优先使用，绕过 refreshToken 换 token
    _trae_refresh_token = ""
    _trae_uid = ""
    _trae_host = "https://api.trae.cn"
    _trae_device_id = ""
    _trae_machine_id = ""
    _trae_client_id = ""      # 可选：替换默认 ClientID（不同客户端版本签发的 token 可能不同）
    _trae_token_expire = ""   # AccessToken 过期时间（由 /trae 指令从登录态脚本输出中解析）

    def init_plugin(self, config: dict = None):
        """初始化插件配置"""
        if config is None:
            config = self.get_config() or {}
        self._enabled = config.get("enabled", False)
        self._refresh_token = (config.get("refresh_token") or "").strip()
        self._uid = (config.get("uid") or "").strip()
        self._cron = (config.get("cron") or "0 8 * * *").strip() or "0 8 * * *"
        # 通知策略（兼容旧版布尔 notify 开关）
        notify_mode = config.get("notify_mode")
        if not notify_mode:
            notify_mode = "off" if config.get("notify") is False else "always"
        self._notify_mode = notify_mode if notify_mode in ("always", "fail", "off") else "always"
        # 通知消息类型：留空表示不指定（不受「设定-通知-消息类型」开关限制，发全部渠道）
        message_type = (config.get("message_type") or "").strip()
        self._message_type = message_type if message_type in {t.name for t in NotificationType} else ""
        # Trae 配置
        self._trae_enabled = config.get("trae_enabled", False)
        self._trae_access_token = self._extract_jwt((config.get("trae_access_token") or "").strip())
        if self._trae_access_token and len(self._trae_access_token) < 200:
            logger.warning(
                "WorkBuddyCheckin: 填入的 Trae Access Token 长度异常（%d 字符），"
                "请确认完整复制了以 eyJ 开头的三段式 JWT（约 1000 字符）"
                % len(self._trae_access_token)
            )
        self._trae_refresh_token = (config.get("trae_refresh_token") or "").strip()
        self._trae_uid = (config.get("trae_uid") or "").strip()
        self._trae_host = (config.get("trae_host") or "https://api.trae.cn").strip().rstrip("/")
        self._trae_device_id = (config.get("trae_device_id") or "").strip()
        self._trae_machine_id = (config.get("trae_machine_id") or "").strip()
        self._trae_client_id = (config.get("trae_client_id") or "").strip()
        self._trae_token_expire = (config.get("trae_token_expire") or "").strip()
        # Trae 客户端版本：填写真实客户端版本（如 2.3.76922），版本和随机设备指纹
        # 是服务端 9074 风控的关键维度——实测：真实指纹+真实版本 code=0 成功，
        # 随机指纹+旧版本 code=9074 拒绝
        self._trae_ide_version = (config.get("trae_ide_version") or "").strip() or TRAE_IDE_VERSION
        self._trae_ide_version_code = self._trae_ide_version.replace(".", "") \
            if self._trae_ide_version != TRAE_IDE_VERSION else TRAE_IDE_VERSION_CODE
        self._session = requests.Session()

        if self._enabled and not self._refresh_token:
            logger.warning("WorkBuddyCheckin: 已启用但未配置 refreshToken，请先配置")
        if self._trae_enabled and (not self._trae_access_token and not self._trae_refresh_token):
            logger.warning("WorkBuddyCheckin: Trae 已启用但 accessToken 和 refreshToken 都未配置，请先配置")

        # Trae 设备指纹需长期稳定，首次使用时生成并写入配置。
        # 注意：随机生成的指纹会在领取积分时被服务端 9074 风控，
        # 建议在表单中填写客户端真实 Device ID（iCubeAuthInfo://icube-dc:<数字>）
        if self._trae_enabled and not self._trae_device_id:
            self._trae_device_id = hashlib.sha256(secrets.token_hex(32).encode()).hexdigest()[:32]
            config["trae_device_id"] = self._trae_device_id
            try:
                self.update_config(config)
            except Exception as e:
                logger.warning(f"WorkBuddyCheckin: 保存 Trae 设备指纹失败: {e}")
            logger.warning(
                "WorkBuddyCheckin: 已自动生成随机 Trae Device ID。实测随机指纹领取积分会被"
                "服务端以 9074「当前参与用户太多」风控；若签到持续报 9074，请到设置页填写"
                "客户端真实 Device ID（storage.json 中 iCubeAuthInfo://icube-dc: 后面的数字）"
                "以及真实客户端版本号"
            )

        # 「保存后立即执行一次」开关：在后台线程执行一轮签到，不阻塞配置保存请求
        if config.get("run_once"):
            config["run_once"] = False
            try:
                self.update_config(config)
            except Exception as e:
                logger.warning(f"WorkBuddyCheckin: 复位「执行一次」开关失败: {e}")
            if self._enabled or self._trae_enabled:
                logger.info("WorkBuddyCheckin: 收到「立即执行一次」指令，开始后台执行签到")
                threading.Thread(
                    target=self._run_all_once,
                    name="WorkBuddyCheckin-RunOnce",
                    daemon=True,
                ).start()
            else:
                logger.warning("WorkBuddyCheckin: 已打开「执行一次」，但插件与 Trae 均未启用，跳过执行")

    def get_state(self) -> bool:
        return self._enabled or self._trae_enabled

    @staticmethod
    def get_command() -> List[dict]:
        """注册远程命令（聊天/微信触发）"""
        return [{
            "cmd": "/wb_checkin",
            "event": EventType.PluginAction,
            "desc": "WorkBuddy签到",
            "category": "签到管理",
            "data": {"action": "workbuddy_checkin"}
        }, {
            "cmd": "/trae_checkin",
            "event": EventType.PluginAction,
            "desc": "Trae签到",
            "category": "签到管理",
            "data": {"action": "trae_checkin"}
        }, {
            # /trae 指令：微信/企业微信直接发「/trae + 登录态脚本输出」，把
            # AccessToken / RefreshToken / User ID / Device ID / 客户端版本 / 过期时间
            # 增量写回配置，免去进设置页手动粘贴。show=False 只是不列进指令菜单
            #（该指令必须带参数才有意义），不影响指令本身可用。
            "cmd": "/trae",
            "event": EventType.PluginAction,
            "desc": "Trae Token 更新（/trae 后粘贴登录态脚本输出）",
            "category": "签到管理",
            "show": False,
            "data": {"action": "trae_update"}
        }]

    @eventmanager.register(EventType.PluginAction)
    def handle_command(self, event):
        """处理远程命令"""
        event_data = event.event_data
        if not event_data:
            return
        action = event_data.get("action")
        if action == "workbuddy_checkin":
            result = self._do_checkin()
        elif action == "trae_checkin":
            result = self._trae_do_checkin()
        elif action == "trae_update":
            # /trae 指令：解析消息里的 Trae 登录数据并增量更新配置
            self._handle_trae_update(str(event_data.get("arg_str") or ""))
            return
        else:
            return
        self._notify_result(result)

    def get_api(self) -> List[dict]:
        """注册 REST API 端点（详情页按钮/远程调用）"""
        return [{
            "path": "/checkin",
            "endpoint": self.api_checkin,
            "methods": ["GET", "POST"],
            "auth": "bear",
            "summary": "手动触发 WorkBuddy 签到"
        }, {
            "path": "/status",
            "endpoint": self.api_status,
            "methods": ["GET"],
            "auth": "bear",
            "summary": "查询 WorkBuddy 签到状态"
        }, {
            "path": "/trae_checkin",
            "endpoint": self.api_trae_checkin,
            "methods": ["GET", "POST"],
            "auth": "bear",
            "summary": "手动触发 Trae 签到"
        }, {
            "path": "/trae_status",
            "endpoint": self.api_trae_status,
            "methods": ["GET"],
            "auth": "bear",
            "summary": "查询 Trae 签到状态"
        }]

    def api_checkin(self):
        """API: 手动触发签到（详情页按钮 / 远程调用）"""
        if not self._refresh_token:
            return {"success": False, "message": "未配置 refreshToken，请先在插件配置中填写"}
        result = self._do_checkin()
        self._notify_result(result)
        return {
            "success": result.get("status") in ("success", "already"),
            "message": result.get("title", ""),
            "text": result.get("text", ""),
        }

    def api_status(self):
        """API: 查询签到状态"""
        if not self._refresh_token:
            return {"success": False, "message": "未配置 refreshToken"}
        try:
            status = self._get_checkin_status()
            return {"success": True, "data": status}
        except Exception as e:
            return {"success": False, "message": str(e)}

    def api_trae_checkin(self):
        """API: 手动触发 Trae 签到"""
        if not self._trae_access_token and not self._trae_refresh_token:
            return {"success": False, "message": "未配置 Trae accessToken 或 refreshToken，请先在插件配置中填写"}
        result = self._trae_do_checkin()
        self._notify_result(result)
        return {
            "success": result.get("status") in ("success", "already"),
            "message": result.get("title", ""),
            "text": result.get("text", ""),
        }

    def api_trae_status(self):
        """API: 查询 Trae 签到状态"""
        if not self._trae_access_token and not self._trae_refresh_token:
            return {"success": False, "message": "未配置 Trae accessToken 或 refreshToken"}
        try:
            token = self._trae_get_access_token()
            return {"success": True, "data": self._trae_get_status(token)}
        except Exception as e:
            return {"success": False, "message": str(e)}

    def get_service(self) -> List[dict]:
        """注册定时服务（WorkBuddy 与 Trae 共用同一个签到时间）"""
        has_wb = self._enabled and self._refresh_token
        has_trae = self._trae_enabled and (self._trae_access_token or self._trae_refresh_token)
        if not has_wb and not has_trae:
            return []
        try:
            return [{
                "id": "WorkBuddyCheckin",
                "name": "WorkBuddy/Trae 每日签到",
                "trigger": CronTrigger.from_crontab(self._cron),
                "func": self._scheduled_checkin,
                "kwargs": {}
            }]
        except Exception as e:
            logger.error(f"WorkBuddyCheckin: cron 表达式不正确({self._cron}): {e}")
            return []

    def _run_with_timeout(self, label: str, func, timeout: int, prefix: str) -> dict:
        """独立线程执行单个签到任务：超时直接返回失败结果，避免整体流程与通知被卡死

        requests 的 timeout 不覆盖 DNS 解析，容器内 DNS 异常时请求可能无限期挂起，
        因此这里用线程 join 做硬超时兜底。
        """
        box = {}

        def _worker():
            try:
                box["result"] = func()
            except Exception as e:
                box["error"] = e

        thread = threading.Thread(
            target=_worker, name=f"WorkBuddyCheckin-{label}", daemon=True
        )
        thread.start()
        thread.join(timeout)
        if thread.is_alive():
            logger.error(
                f"WorkBuddyCheckin: {label} 签到超过 {timeout}s 未返回，判定超时"
                f"（通常是 MoviePilot 容器的网络/DNS 无法访问目标站点）"
            )
            return self._finish(
                "timeout", f"{label}签到超时",
                f"请求超过 {timeout} 秒未返回，通常是网络或 DNS 无法解析目标域名。\n"
                f"请在 MoviePilot 容器内测试网络连通性后重试",
                prefix=prefix,
            )
        if "error" in box:
            logger.error(f"WorkBuddyCheckin: {label} 签到执行异常: {box['error']}")
            return self._finish("error", f"{label}签到异常", f"异常: {box['error']}", prefix=prefix)
        return box.get("result") or self._finish(
            "error", f"{label}签到异常", "无返回结果", prefix=prefix
        )

    def _collect_checkin_results(self) -> List[dict]:
        """按启用情况依次执行签到，返回结果列表，并把每一步写入插件日志"""
        results = []
        if self._enabled and self._refresh_token:
            logger.info("WorkBuddyCheckin: 开始执行 WorkBuddy 签到")
            result = self._run_with_timeout("WorkBuddy", self._do_checkin, 300, "checkin")
            logger.info(
                f"WorkBuddyCheckin: WorkBuddy 签到结果 -> {result.get('status')} | "
                f"{(result.get('text') or '').splitlines()[0] if result.get('text') else ''}"
            )
            results.append(result)
        elif self._enabled:
            logger.warning("WorkBuddyCheckin: WorkBuddy 已启用但未配置 refreshToken，跳过")

        if self._trae_enabled and (self._trae_access_token or self._trae_refresh_token):
            logger.info("WorkBuddyCheckin: 开始执行 Trae 签到")
            result = self._run_with_timeout("Trae", self._trae_do_checkin, 600, "trae")
            logger.info(
                f"WorkBuddyCheckin: Trae 签到结果 -> {result.get('status')} | "
                f"{(result.get('text') or '').splitlines()[0] if result.get('text') else ''}"
            )
            results.append(result)
        elif self._trae_enabled:
            logger.warning("WorkBuddyCheckin: Trae 已启用但未配置 accessToken/refreshToken，跳过")

        return results

    def _run_all_once(self):
        """「保存后立即执行一次」：后台线程执行一轮完整签到"""
        logger.info("WorkBuddyCheckin: ===== 手动执行一次签到开始 =====")
        try:
            results = self._collect_checkin_results()
            logger.info(f"WorkBuddyCheckin: 手动执行完成，共 {len(results)} 个结果")
            self._notify_results(results)
        except Exception as e:
            logger.error(f"WorkBuddyCheckin: 手动执行签到异常: {e}")
        logger.info("WorkBuddyCheckin: ===== 手动执行一次签到结束 =====")

    def _scheduled_checkin(self):
        """定时签到任务：WorkBuddy 与 Trae 依次签到，合并为一条通知"""
        logger.info(f"WorkBuddyCheckin: 定时签到任务开始（cron={self._cron}）")
        results = self._collect_checkin_results()
        self._notify_results(results)
        logger.info("WorkBuddyCheckin: 定时签到任务结束")

    # ==================== 签到核心逻辑 ====================

    def _do_checkin(self) -> dict:
        """执行签到全流程：刷新令牌 → 签到 → 查状态，并记录最近一次结果"""
        if not self._refresh_token:
            return self._finish("no_token", "WorkBuddy签到失败", "未配置 refreshToken")

        logger.info("WorkBuddyCheckin: WorkBuddy 签到流程开始（刷新令牌 → 签到 → 查询状态）")
        try:
            # 1. 刷新令牌（失效时抛 TokenInvalidError，走明确的重填提示）
            try:
                auth = self._refresh_token_api()
            except TokenInvalidError as e:
                return self._finish(
                    "token_invalid",
                    "WorkBuddy签到失败：refreshToken已失效",
                    " refreshToken 已被服务端拒绝，无法自动续期。\n"
                    "请重新提取 refreshToken 并到插件配置中更新！\n"
                    "常见原因：\n"
                    "1. WorkBuddy 客户端退出登录/换账号登录\n"
                    "2. 其他设备也在用同一账号签到，把 token 刷新走了——请只保留一处签到\n"
                    f"接口返回：{e.detail or '未知'}"
                )
            if not auth or not auth.get("accessToken"):
                return self._finish("fail", "WorkBuddy签到失败",
                                    "令牌刷新异常（临时故障），下次定时任务会自动重试")

            # 保存新 refreshToken（自动轮换续期）
            new_rt = auth.get("refreshToken", "")
            if new_rt and new_rt != self._refresh_token:
                self._refresh_token = new_rt
                config = self.get_config() or {}
                config["refresh_token"] = new_rt
                self.update_config(config)
                logger.info("WorkBuddyCheckin: refreshToken 已自动轮换更新")

            uid = self._uid or ""
            domain = auth.get("domain", "www.workbuddy.cn")
            logger.info("WorkBuddyCheckin: WorkBuddy 令牌刷新成功，开始调用签到接口")

            # 2. 签到
            checkin_result = self._claim_checkin(auth["accessToken"], uid, domain)

            # 3. 查状态
            status = self._get_status_with_token(auth["accessToken"], uid, domain)
            streak = status.get("streak_days", "?")
            total = status.get("total_credits", "?")

            code = checkin_result.get("code", -1)
            if code == 0:
                result = self._finish(
                    "success", "WorkBuddy签到成功",
                    f"签到成功 +{checkin_result.get('credit', 100)} 积分\n连签 {streak} 天 | 累计 {total} 分"
                )
            elif code == 10001:
                result = self._finish(
                    "already", "WorkBuddy今日已签到",
                    f"今天已签到（重复签到，正常）\n连签 {streak} 天 | 累计 {total} 分"
                )
            else:
                result = self._finish(
                    "fail", "WorkBuddy签到失败",
                    f"签到返回: code={code} {checkin_result.get('msg', '')}\n连签 {streak} 天 | 累计 {total} 分"
                )
            return result

        except requests.exceptions.ConnectionError:
            return self._finish("error", "WorkBuddy签到失败", "网络连接失败，请检查网络")
        except Exception as e:
            logger.error(f"WorkBuddyCheckin: 签到异常: {e}")
            return self._finish("error", "WorkBuddy签到失败", f"异常: {str(e)}")

    def _finish(self, status: str, title: str, text: str, prefix: str = "checkin") -> dict:
        """统一结果出口：记录最近一次签到结果到配置，供详情页展示"""
        result = {"status": status, "title": title, "text": text}
        try:
            config = self.get_config() or {}
            config[f"last_{prefix}_time"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            config[f"last_{prefix}_result"] = title
            self.update_config(config)
        except Exception as e:
            logger.warning(f"WorkBuddyCheckin: 保存签到记录失败: {e}")
        return result

    def _refresh_token_api(self) -> dict:
        """调用刷新令牌接口"""
        headers = {
            "X-Refresh-Token": self._refresh_token,
            "X-Auth-Refresh-Source": "plugin",
            "X-Domain": "www.workbuddy.cn",
        }
        if self._uid:
            headers["X-User-Id"] = self._uid
        resp = self._session.post(
            f"{self._base_url}/v2/plugin/auth/token/refresh",
            headers=headers, json={}, timeout=30
        )
        try:
            data = resp.json()
        except ValueError:
            data = {}
        # 判定令牌是否被服务端明确拒绝（HTTP 401/403，或业务码提示令牌无效）
        if resp.status_code in (401, 403):
            raise TokenInvalidError(f"HTTP {resp.status_code} {data.get('msg', '')}".strip())
        if resp.status_code == 200 and data.get("code") == 0:
            return data.get("data", {})
        # 其他状态 + 非零业务码：大概率是令牌过期/非法（服务端不同错误路径返回不同状态码）
        if data.get("code") not in (0, None):
            raise TokenInvalidError(f"HTTP {resp.status_code} code={data.get('code')} {data.get('msg', '')}".strip())
        logger.error(f"WorkBuddyCheckin: 刷新令牌失败: {resp.status_code} {data}")
        return {}

    def _claim_checkin(self, access_token: str, uid: str, domain: str) -> dict:
        """调用签到接口"""
        headers = self._build_auth_headers(access_token, uid, domain)
        resp = self._session.post(
            f"{self._base_url}/v2/billing/meter/daily-checkin",
            headers=headers, json={}, timeout=30
        )
        try:
            data = resp.json()
        except ValueError:
            data = {}
        return {
            "code": data.get("code", -1),
            "msg": data.get("msg", ""),
            "credit": (data.get("data") or {}).get("credit", 100) if data.get("code") == 0 else 0
        }

    def _get_status_with_token(self, access_token: str, uid: str, domain: str) -> dict:
        """查询签到状态"""
        headers = self._build_auth_headers(access_token, uid, domain)
        resp = self._session.post(
            f"{self._base_url}/v2/billing/meter/checkin-activity-status",
            headers=headers, json={}, timeout=30
        )
        try:
            data = resp.json()
        except ValueError:
            return {}
        if resp.status_code == 200 and data.get("code") == 0:
            return data.get("data", {})
        return {}

    def _get_checkin_status(self) -> dict:
        """供详情页/API 使用的状态查询（先刷新再查）"""
        auth = self._refresh_token_api()
        if not auth or not auth.get("accessToken"):
            raise Exception("令牌刷新失败")
        return self._get_status_with_token(
            auth["accessToken"],
            self._uid or "",
            auth.get("domain", "www.workbuddy.cn")
        )

    # ==================== Trae 签到逻辑 ====================

    # ==================== /trae 指令：登录态数据热更新 ====================

    @staticmethod
    def _trae_parse_login_data(text: str) -> Dict[str, str]:
        """解析 Trae 登录态脚本输出，返回可直接写入配置的字段

        兼容两种写法：
        1) 脚本原样输出（「字段 : 值」逐行 + ===== 分节 + token 单独成行）；
        2) 手写「字段: 值」多行（Access Token: eyJ... / RefreshToken: xxx）。
        只返回解析到的字段，未解析到的键不出现——调用方做增量更新，
        不会把已配置好的其他项清空。
        """
        data: Dict[str, str] = {}
        if not text:
            return data
        raw = text.replace("\r\n", "\n").replace("\r", "\n")

        # 聊天软件常把多行压成一行（或把「==========」分隔线粘在字段后面），
        # 这里在已知字段标签前补回换行，保证逐行解析与单行粘贴都能命中
        label = (r"(?:User\s*ID|Device\s*ID|客户端版本|IDE\s*版本|Client\s*Version"
                 r"|Access\s*Token\s*过期|AccessToken\s*过期|过期时间|Expire[sd]?"
                 r"|Refresh\s*Token|RefreshToken|Access\s*Token|AccessToken"
                 r"|Token\s*长度|Token\s*校验)")
        raw = re.sub(r"[ \t=]*(" + label + r")[ \t]*[:：]",
                     lambda m: "\n" + m.group(1) + " : ", raw)
        raw = re.sub(r"[ \t=]{3,}", "\n", raw)

        def grab(pattern: str) -> str:
            match = re.search(pattern, raw, re.IGNORECASE | re.MULTILINE)
            return match.group(1).strip().strip('"') if match else ""

        uid = grab(r"^[ \t]*(?:User\s*ID|用户\s*ID|userId|x-uid)[ \t]*[:：=][ \t]*([0-9A-Za-z_-]+)")
        if uid:
            data["trae_uid"] = uid
        device_id = grab(
            r"^[ \t]*(?:Device\s*ID|设备\s*ID|deviceId)[ \t]*[:：=][ \t]*([0-9A-Za-z_-]+)")
        if device_id:
            data["trae_device_id"] = device_id
        version = grab(
            r"^[ \t]*(?:客户端版本|IDE\s*版本|Client\s*Version|client_version)"
            r"[ \t]*[:：=][ \t]*v?([0-9][0-9A-Za-z._-]*)")
        if version:
            data["trae_ide_version"] = version
        expire = grab(
            r"^[ \t]*(?:Access\s*Token\s*过期|AccessToken\s*过期|过期时间|Expire[sd]?)"
            r"[ \t]*[:：=][ \t]*([0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9:.]*Z?)")
        if expire:
            data["trae_token_expire"] = expire

        # AccessToken：优先抓 JWT（脚本里常混有剪贴板提示等干扰文字）
        jwt = re.search(r"eyJ[A-Za-z0-9_-]+\.eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", raw)
        if jwt:
            data["trae_access_token"] = jwt.group(0)
        else:
            token = grab(r"^[ \t]*(?:Access\s*Token|AccessToken|access_token)[ \t]*[:：=][ \t]*(\S{40,})")
            if token:
                data["trae_access_token"] = token

        # RefreshToken：优先取「Refresh Token」分节（===== 下面第一行），其次取标签行
        refresh = ""
        section = re.search(
            r"^[ \t=]*Refresh\s*Token[^\n]*\n(?:[ \t=]*\n)*[ \t=]*([A-Za-z0-9+/=_.\-]{16,})",
            raw, re.IGNORECASE | re.MULTILINE)
        if section:
            refresh = section.group(1).strip()
        if not refresh:
            refresh = grab(
                r"^[ \t]*(?:Refresh\s*Token|RefreshToken|refresh_token)[ \t]*[:：=][ \t]*(\S{16,})")
        if refresh:
            data["trae_refresh_token"] = refresh
        return data

    def _handle_trae_update(self, arg: str):
        """处理 /trae 指令：把聊天里粘贴的登录态数据增量写入配置并回发结果

        设计要点：
        - 只覆盖解析到的字段，其余配置原样保留，避免误清空 Device ID / 客户端版本；
        - 写入后立即用新 token 查一次状态做在线校验，校验失败也算更新成功（可能只是网络问题）；
        - 结果无条件通过消息渠道回发（不受「通知策略」限制），因为这是用户主动发起的操作。
        """
        text = (arg or "").strip()
        if not text:
            self._notify_trae_update(
                "Trae Token 更新：缺少数据\n\n"
                "用法：把登录态脚本的输出整段贴在 /trae 后面一起发，例如\n"
                "/trae\n"
                "User ID: 1536465181611563\n"
                "Device ID: 76313742634011\n"
                "客户端版本: 2.3.76922\n"
                "AccessToken 过期: 2026-12-06T17:34:59.500Z\n"
                "Access Token: eyJ...\n"
                "RefreshToken: HBJs-...\n\n"
                "也可以直接把脚本输出整段粘贴（含「========== Trae 登录信息 ==========」等分隔行）——\n"
                "解析到什么就更新什么，没写的项保持原值")
            return

        fields = self._trae_parse_login_data(text)
        if fields.get("trae_access_token"):
            token = fields["trae_access_token"]
            # JWT 里的 exp/id 才是权威值：脚本没写、或写的是旧值时都按 token 自身校准
            jwt_expire = self._trae_jwt_expire(token)
            if jwt_expire is not None:
                # 存本地时间（不带 Z），详情页直接展示，避免 UTC 反复换算
                fields["trae_token_expire"] = jwt_expire.strftime("%Y-%m-%d %H:%M:%S")
            if not fields.get("trae_uid"):
                jwt_uid = self._trae_jwt_uid(token)
                if jwt_uid:
                    fields["trae_uid"] = jwt_uid
        if not fields:
            self._notify_trae_update(
                "Trae Token 更新失败：没有识别到任何字段\n\n"
                "至少需要一行「Access Token: eyJ...」（或脚本里以 eyJ 开头的完整 JWT）。\n"
                "常见原因：token 被聊天软件截断、换行丢失，或粘贴内容不是登录态脚本的输出")
            return

        config = self.get_config() or {}
        labels = {
            "trae_access_token": "Access Token",
            "trae_refresh_token": "RefreshToken",
            "trae_uid": "User ID",
            "trae_device_id": "Device ID",
            "trae_ide_version": "客户端版本",
            "trae_token_expire": "过期时间",
        }
        changed = []
        for key, value in fields.items():
            if key == "trae_access_token":
                logger.info(f"WorkBuddyCheckin: /trae 解析到 Access Token（长度 {len(value)}）")
                changed.append(f"· Access Token（长度 {len(value)}）")
            elif key == "trae_refresh_token":
                logger.info(f"WorkBuddyCheckin: /trae 解析到 RefreshToken（长度 {len(value)}）")
                changed.append(f"· RefreshToken（长度 {len(value)}）")
            else:
                logger.info(f"WorkBuddyCheckin: /trae 解析到 {labels.get(key, key)} = {value}")
                changed.append(f"· {labels.get(key, key)}：{value}")

        # 先用新数据在线校验，确认可用再落库——避免粘错 token 把原本能用的配置覆盖掉
        new_token = fields.get("trae_access_token") or self._trae_access_token
        new_uid = fields.get("trae_uid") or self._trae_uid
        state, verify_text = self._trae_verify_token(new_token, new_uid)
        if state == "invalid":
            self._notify_trae_update(
                "Trae Token 更新已取消：新 Token 校验未通过，原配置保持不变\n\n"
                + "\n".join(changed) + "\n\n"
                + f"校验结果：{verify_text}\n\n"
                + "请确认粘贴的是最新登录态；若原 Token 已过期，可先重新提取后再发一次")
            return
        if state == "expired":
            self._notify_trae_update(
                "Trae Token 更新已取消：粘贴的 Token 已过期\n\n"
                + "\n".join(changed) + "\n\n"
                + f"{verify_text}\n"
                + "请重新运行登录态脚本取一份新 Token 后再发")
            return

        for key, value in fields.items():
            config[key] = value
        config["last_trae_token_update"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        try:
            self.update_config(config)
        except Exception as e:
            logger.error(f"WorkBuddyCheckin: /trae 保存配置失败: {e}")
            self._notify_trae_update(f"Trae Token 更新失败：保存配置出错\n{e}")
            return

        # 同步内存中的运行时属性，本次会话后续签到立即生效（无需重载插件）
        self._trae_access_token = self._extract_jwt(config.get("trae_access_token") or "")
        self._trae_refresh_token = (config.get("trae_refresh_token") or "").strip()
        self._trae_uid = (config.get("trae_uid") or "").strip()
        self._trae_device_id = (config.get("trae_device_id") or "").strip()
        self._trae_ide_version = (config.get("trae_ide_version") or "").strip() or TRAE_IDE_VERSION
        self._trae_ide_version_code = self._trae_ide_version.replace(".", "") \
            if self._trae_ide_version != TRAE_IDE_VERSION else TRAE_IDE_VERSION_CODE
        self._trae_token_expire = (config.get("trae_token_expire") or "").strip()

        lines = [f"Trae Token 更新成功（{len(fields)} 项）", ""] + changed
        expire_text = self._trae_expire_text(self._trae_token_expire) if self._trae_token_expire else ""
        if expire_text:
            lines.append(f"· 有效期至：{expire_text}")
        if verify_text:
            lines.append("")
            lines.append(f"校验：{verify_text}")
        script_check = self._trae_parse_script_check(text)
        if script_check and verify_text:
            lines.append(f"脚本自检：{script_check}")
        if not self._trae_enabled:
            lines.append("")
            lines.append("⚠ 注意：Trae 签到当前未启用，请到插件设置打开「启用 Trae 签到」")

        logger.info(f"WorkBuddyCheckin: /trae 指令更新完成，共 {len(fields)} 项")
        self._notify_trae_update("\n".join(lines))

    @staticmethod
    def _trae_expire_text(expire: str) -> str:
        """把过期时间格式化为「2026-12-06 17:34（剩余 6 天）」"""
        raw = (expire or "").strip()
        if not raw:
            return "未知"
        utc = raw.endswith("Z")
        try:
            moment = datetime.strptime(raw[:19].replace("T", " "), "%Y-%m-%d %H:%M:%S")
        except (ValueError, TypeError):
            return raw
        if utc:
            # 脚本给的是 UTC（结尾 Z），换成本地时间再算剩余天数
            moment = moment - timedelta(seconds=time.timezone)
        seconds = int((moment - datetime.now()).total_seconds())
        text = moment.strftime("%Y-%m-%d %H:%M")
        if seconds <= 0:
            return f"{text}（已过期 {-(-seconds // 86400)} 天）"
        if seconds < 86400:
            return f"{text}（今天到期）"
        # 向上取整：token 还剩 9.9 天时说「剩余 10 天」，避免看起来凭空少一天
        days = -(-seconds // 86400)
        return f"{text}（剩余 {days} 天）"

    @staticmethod
    def _trae_jwt_claims(token: str) -> dict:
        """读取 JWT payload（不验签，只取 exp / id 这类提示用信息）"""
        parts = (token or "").split(".")
        if len(parts) != 3:
            return {}
        try:
            payload = parts[1] + "=" * (-len(parts[1]) % 4)
            data = json.loads(base64.urlsafe_b64decode(payload.encode()).decode("utf-8", "ignore"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    @classmethod
    def _trae_jwt_expire(cls, token: str):
        """从 JWT payload 里读出 exp 并转成本地时间；解不出返回 None"""
        claims = cls._trae_jwt_claims(token)
        nested = claims.get("data") if isinstance(claims.get("data"), dict) else {}
        exp = claims.get("exp") or nested.get("exp")
        try:
            return datetime.fromtimestamp(int(exp)) if exp else None
        except (TypeError, ValueError):
            return None

    @classmethod
    def _trae_jwt_uid(cls, token: str) -> str:
        """JWT 里的用户 id（签名主体），聊天里没写 User ID 时用它兜底"""
        claims = cls._trae_jwt_claims(token)
        nested = claims.get("data") if isinstance(claims.get("data"), dict) else {}
        for holder in (claims, nested):
            value = (holder.get("id") or holder.get("uid")
                     or holder.get("user_id") or holder.get("userId"))
            if value:
                return str(value).strip()
        return ""

    @staticmethod
    def _trae_parse_script_check(text: str) -> str:
        """抓取脚本里自带的「Token 校验」结论行，用于回执对照（不写入配置）"""
        match = re.search(
            r"^[ \t]*(?:Token\s*校验|Token\s*Check)[ \t]*[:：][ \t]*(.+)$",
            text or "", re.IGNORECASE | re.MULTILINE)
        return match.group(1).strip() if match else ""

    def _trae_verify_token(self, token: str = "", uid: str = "") -> tuple:
        """用指定 token 在线校验一次，返回 (状态, 可读结论)

        状态取值：ok / invalid（鉴权被拒，不应写入配置）/ expired（本地判定已过期）/
        unknown（网络或其它异常，无法判定——此时按可用处理，只是提示校验未完成）。
        """
        token = self._extract_jwt(token or self._trae_access_token)
        uid = (uid or self._trae_uid or "").strip()
        if not token:
            return "unknown", "未提供 Access Token，跳过校验"
        expire = self._trae_jwt_expire(token)
        if expire is not None and expire < datetime.now():
            return "expired", f"Token 已于 {expire.strftime('%Y-%m-%d %H:%M')} 过期"
        if not uid:
            return "unknown", "未填写 User ID，跳过在线校验"
        try:
            status = self._trae_get_status(token)
        except TokenInvalidError as e:
            return "invalid", f"❌ 鉴权被拒（{e.detail or '未知原因'}）"
        except Exception as e:
            logger.warning(f"WorkBuddyCheckin: /trae 在线校验失败: {e}")
            return "unknown", f"⚠ 在线校验未完成（{e}）"
        code = status.get("code", -1)
        if code == 0:
            return "ok", (f"✅ 有效（今日已签到={bool(status.get('checked_in'))}，"
                          f"基础积分={status.get('credits', '?')}）")
        if code == 1001:
            return "invalid", "❌ 状态接口返回 1001（鉴权失败），请重新提取完整 Access Token"
        return "unknown", f"⚠ 状态接口返回 code={code} {status.get('message', '')}"

    def _notify_trae_update(self, text: str):
        """回发 /trae 指令的执行结果（不受「通知策略」限制，用户主动操作必定回执）"""
        title = "Trae Token 更新"
        try:
            kwargs = {"title": title, "text": text}
            if self._message_type:
                kwargs["mtype"] = NotificationType[self._message_type]
            self.post_message(**kwargs)
            logger.info(f"WorkBuddyCheckin: Token 更新结果已回发 -> {text.splitlines()[0]}")
        except Exception as e:
            logger.error(f"WorkBuddyCheckin: 回发 Token 更新结果失败: {e}")

    def _trae_headers(self, access_token: str) -> dict:
        """构建 Trae 客户端同款鉴权头（设备指纹长期复用，避免被识别为旁路请求）"""
        system = platform.system()
        device_type = {"Windows": "windows", "Darwin": "mac", "Linux": "linux"}.get(system, "unknown")
        os_version = f"{system} {platform.release()}"
        return {
            "Authorization": f"Cloud-IDE-JWT {access_token}",
            "X-Cloudide-Token": access_token,
            "x-uid": self._trae_uid,
            "x-app-id": TRAE_APP_ID,
            "x-device-id": self._trae_device_id,
            "x-machine-id": self._trae_machine_id,
            "x-request-id": str(uuid.uuid4()),
            "x-ide-version": self._trae_ide_version,
            "x-ide-version-code": self._trae_ide_version_code,
            "x-device-type": device_type,
            "x-os-version": os_version,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def _trae_exchange_token(self) -> str:
        """用 refreshToken 换取 accessToken；refreshToken 被拒绝时抛 TokenInvalidError"""
        if not self._trae_refresh_token:
            raise TokenInvalidError("未配置 Trae refreshToken")
        if not self._trae_uid:
            raise TokenInvalidError("未配置 Trae User ID（x-uid）")
        client_id = self._trae_client_id or TRAE_CLIENT_ID
        logger.info("WorkBuddyCheckin: 请求 Trae ExchangeToken 接口（ClientID=%s）" % client_id)
        resp = self._session.post(
            f"{self._trae_host}/cloudide/api/v3/trae/oauth/ExchangeToken",
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            json={
                "ClientID": client_id,
                "RefreshToken": self._trae_refresh_token,
                "ClientSecret": "-",
                "UserID": self._trae_uid,
            },
            timeout=(5, 20),
        )
        try:
            data = resp.json()
        except ValueError:
            data = {}
        result = data.get("Result") or {}
        token = result.get("Token")
        # 若服务端下发了新 refreshToken，自动轮换保存
        new_rt = result.get("RefreshToken")
        if new_rt and new_rt != self._trae_refresh_token:
            self._trae_refresh_token = new_rt
            config = self.get_config() or {}
            config["trae_refresh_token"] = new_rt
            self.update_config(config)
            logger.info("WorkBuddyCheckin: Trae refreshToken 已自动轮换更新")
        if token:
            return token
        # 区分错误类型：ClientID 不匹配时提示用户填正确的 ClientID
        body = json.dumps(data, ensure_ascii=False) if data else resp.text
        if "not matched" in body.lower() or "refresh token is not matched" in body:
            raise TokenInvalidError(
                f"HTTP {resp.status_code} 服务端提示 refreshToken 与 ClientID 不匹配。\n"
                f"当前使用的 ClientID={client_id}，请在 Trae 客户端抓包确认实际 ClientID 后填入配置。\n"
                f"（或直接在「Access Token」处粘贴从登录态解密出来的 accessToken，绕过换 token 步骤）"
            )
        if resp.status_code in (401, 403):
            raise TokenInvalidError(f"HTTP {resp.status_code} {body[:200]}")
        detail = data.get("Message") or data.get("Error") or data.get("message") or body
        raise TokenInvalidError(f"HTTP {resp.status_code} {detail}".strip())

    @staticmethod
    def _extract_jwt(text: str) -> str:
        """从填入内容中提取 JWT，兼容误带标签/换行/空格的粘贴"""
        if not text:
            return ""
        match = re.search(r"eyJ[A-Za-z0-9_-]+\.eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", text)
        return match.group(0) if match else text

    def _trae_get_access_token(self) -> str:
        """优先使用用户手动配置的 accessToken，否则用 refreshToken 自动换新"""
        if self._trae_access_token:
            return self._trae_access_token
        return self._trae_exchange_token()

    def _trae_get_status(self, access_token: str) -> dict:
        """查询 Trae 今日签到状态"""
        logger.info(
            "WorkBuddyCheckin: 请求 Trae 状态接口 .../checkin_credits/status"
            f"（token 长度 {len(access_token)}）"
        )
        resp = self._session.post(
            f"{self._trae_host}/trae/api/v2/ug/checkin_credits/status",
            headers=self._trae_headers(access_token), json={}, timeout=(5, 20)
        )
        try:
            data = resp.json()
        except ValueError:
            data = {}
        logger.info(
            f"WorkBuddyCheckin: Trae 状态接口返回 HTTP {resp.status_code} "
            f"code={data.get('code')} checked_in={data.get('checked_in')}"
        )
        if resp.status_code in (401, 403):
            raise TokenInvalidError(f"HTTP {resp.status_code} {data.get('message', '')}".strip())
        return data

    def _trae_get_usage(self, access_token: str) -> dict:
        """查询 Trae 积分总览（总额/已消耗/积分包到期），失败不影响签到"""
        logger.info("WorkBuddyCheckin: 请求 Trae 积分总览接口 .../pay/ide_user_ent_usage")
        try:
            resp = self._session.post(
                f"{self._trae_host}/trae/api/v2/pay/ide_user_ent_usage",
                headers=self._trae_headers(access_token),
                json={"require_usage": True, "req_source": 1},
                timeout=(5, 20)
            )
        except Exception as e:
            logger.warning(f"WorkBuddyCheckin: Trae 积分总览请求失败: {e}")
            return {}
        try:
            data = resp.json()
        except ValueError:
            data = {}
        if resp.status_code != 200 or not isinstance(data, dict):
            logger.warning(f"WorkBuddyCheckin: Trae 积分总览接口返回 HTTP {resp.status_code}")
            return {}
        logger.info("WorkBuddyCheckin: Trae 积分总览接口返回 HTTP 200")
        return data

    @staticmethod
    def _trae_fmt_num(value) -> str:
        """积分数字格式化：整数去掉小数点"""
        try:
            num = float(value)
        except (TypeError, ValueError):
            return str(value)
        return str(int(num)) if num == int(num) else f"{num:.2f}"

    @classmethod
    def _trae_format_usage(cls, usage: dict) -> str:
        """把积分总览格式化为通知文本：总积分、已消耗、剩余及积分包到期情况"""
        if not usage:
            return ""
        summary = usage.get("usage_summary") or {}
        lines = []
        total = summary.get("total_amount")
        consumed = summary.get("consumed_amount")
        if total is not None:
            try:
                remain = max(float(total) - float(consumed or 0), 0)
            except (TypeError, ValueError):
                remain = None
            ratio = summary.get("consumption_ratio")
            pct = ""
            if ratio:
                try:
                    pct = f"（{float(ratio) * 100:.1f}%）"
                except (TypeError, ValueError):
                    pct = ""
            tail = f" | 剩余约 {cls._trae_fmt_num(remain)}" if remain is not None else ""
            lines.append(
                f"总积分 {cls._trae_fmt_num(total)} | 已消耗 "
                f"{cls._trae_fmt_num(consumed or 0)}{pct}{tail}"
            )

        now = time.time()
        packs = []
        expired = []
        pack_total = 0.0
        for pack in usage.get("user_entitlement_pack_list") or []:
            base = pack.get("entitlement_base_info") or {}
            limit = (base.get("quota") or {}).get("credits_limit")
            if not isinstance(limit, (int, float)) or limit <= 0:
                continue
            try:
                used = float((pack.get("usage") or {}).get("credits_amount") or 0)
            except (TypeError, ValueError):
                used = 0.0
            remain_pack = max(float(limit) - used, 0)
            if remain_pack <= 0:
                continue
            name = pack.get("display_desc") or "积分包"
            expire = pack.get("expire_time") or base.get("end_time")
            expire_ts = float("inf")
            if expire:
                try:
                    expire_ts = float(expire)
                    days = int((expire_ts - now) // 86400)
                    day_text = datetime.fromtimestamp(expire_ts).strftime("%Y-%m-%d")
                    if days < 0:
                        expired.append(
                            f"{name} 剩 {cls._trae_fmt_num(remain_pack)} 分，已于 {day_text} 过期")
                        continue
                    if days == 0:
                        desc = (f"{name} 剩 {cls._trae_fmt_num(remain_pack)} 分，"
                                f"{day_text} 到期（不足 1 天）")
                    else:
                        desc = (f"{name} 剩 {cls._trae_fmt_num(remain_pack)} 分，"
                                f"{day_text} 到期（{days} 天）")
                except (TypeError, ValueError, OSError):
                    desc = f"{name} 剩 {cls._trae_fmt_num(remain_pack)} 分"
            else:
                desc = f"{name} 剩 {cls._trae_fmt_num(remain_pack)} 分"
            pack_total += remain_pack
            packs.append((expire_ts, desc))

        if packs:
            lines.append(f"积分包合计剩余 {cls._trae_fmt_num(pack_total)} 分：")
            packs.sort(key=lambda item: item[0])
            lines.extend(f"· {desc}" for _, desc in packs)
        if expired:
            lines.append("已过期未用：")
            lines.extend(f"· {desc}" for desc in expired)
        return "\n".join(lines)

    def _trae_claim(self, access_token: str) -> dict:
        """调用 Trae 领取签到积分接口，对 9074 高峰限流做带抖动的退避重试"""
        attempts = 4
        waits = (5, 10, 20)
        data = {}
        for attempt in range(attempts):
            logger.info(f"WorkBuddyCheckin: 请求 Trae 领取接口（第 {attempt + 1}/{attempts} 次）")
            resp = self._session.post(
                f"{self._trae_host}/trae/api/v2/ug/checkin_credits/claim",
                headers=self._trae_headers(access_token), json={}, timeout=(5, 20)
            )
            try:
                data = resp.json()
            except ValueError:
                data = {}
            logger.info(
                f"WorkBuddyCheckin: Trae 领取接口返回 HTTP {resp.status_code} "
                f"code={data.get('code')} message={data.get('message', '')}"
            )
            if resp.status_code in (401, 403):
                raise TokenInvalidError(f"HTTP {resp.status_code} {data.get('message', '')}".strip())
            # 9074 = 服务端高峰限流：带抖动退避后重试
            if data.get("code") == 9074 and attempt < len(waits):
                wait = waits[attempt] + secrets.randbelow(4)
                logger.warning(
                    f"WorkBuddyCheckin: Trae 领取接口限流 9074（第 {attempt + 1}/{attempts} 次），"
                    f"{wait}s 后重试"
                )
                time.sleep(wait)
                continue
            return data
        return data  # 重试后仍然限流，返回最后一次结果

    def _trae_do_checkin(self) -> dict:
        """执行 Trae 签到全流程：取 token（优先 accessToken）→ 查状态 → 未签则领取"""
        if not self._trae_uid:
            return self._finish("no_token", "Trae签到失败",
                                "未配置 Trae User ID（x-uid），请从客户端登录态中获取 userId 后填入",
                                prefix="trae")
        if not self._trae_access_token and not self._trae_refresh_token:
            return self._finish(
                "no_token", "Trae签到失败",
                "未配置 Trae accessToken 或 refreshToken，至少填其一", prefix="trae")
        logger.info(
            "WorkBuddyCheckin: Trae 签到流程开始（令牌来源: %s）"
            % ("AccessToken 直填" if self._trae_access_token else "RefreshToken 换取")
        )
        try:
            token = self._trae_get_access_token()
            status = self._trae_get_status(token)
            code = status.get("code", -1)
            if code == 1001:
                return self._finish(
                    "fail", "Trae签到失败：Token 已失效",
                    f"状态接口返回 code=1001（鉴权失败），当前 Token 已过期或被服务端作废。\n\n"
                    "最快的更新方式：在企业微信/微信直接发「/trae」，把登录态脚本的输出整段贴在后面一起发，"
                    "插件会自动解析并更新 Token（不用进设置页）。\n\n"
                    f"也可以进设置页手动粘贴：当前 AccessToken 长度 {len(self._trae_access_token)} 字符，"
                    "完整 JWT 约 1000 字符、以 eyJ 开头、三段用英文句点分隔（不要带标签文字或换行）",
                    prefix="trae")
            if code != 0:
                return self._finish(
                    "fail", "Trae签到失败",
                    f"状态查询返回: code={code} {status.get('message', '')}", prefix="trae")

            credits = status.get("credits", "?")
            extra = status.get("extra_credits")
            summary = f"基础 {credits} 分" + (f" | 额外 {extra} 分" if extra is not None else "")

            # 顺带查询积分总览（总额/已消耗/各积分包到期），失败不影响签到结果
            usage_text = ""
            try:
                usage_text = self._trae_format_usage(self._trae_get_usage(token))
            except Exception as e:
                logger.warning(f"WorkBuddyCheckin: Trae 积分总览解析失败: {e}")
            usage_block = f"\n\n【积分总览】\n{usage_text}" if usage_text else ""

            if status.get("checked_in"):
                return self._finish(
                    "already", "Trae今日已签到",
                    f"今天已签到（重复签到，正常）\n{summary}{usage_block}", prefix="trae")

            claim = self._trae_claim(token)
            ccode = claim.get("code", -1)
            if ccode == 0:
                cdata = claim.get("data") or {}
                gained = claim.get("gained_credits")
                if gained is None:
                    gained = claim.get("credits_gained")
                if gained is None:
                    gained = claim.get("reward")
                if gained is None:
                    gained = cdata.get("gained_credits")
                gain_text = f" +{gained} 积分" if gained not in (None, "") else ""
                return self._finish(
                    "success", "Trae签到成功",
                    f"签到成功{gain_text}\n{summary}{usage_block}", prefix="trae")

            if ccode == 9074:
                return self._finish(
                    "fail", "Trae签到失败：被服务端风控拦截",
                    "领取接口返回 9074「当前参与用户太多」，重试 4 次仍失败。\n"
                    "该提示并非时段高峰，实测是 Trae 服务端对「陌生设备/旧版客户端」发放"
                    "积分的风控拦截：客户端每天都能成功是因为它用的是真实绑定设备与真实版本号。\n"
                    "解决办法：在插件设置页填写真实值——\n"
                    "① Trae Device ID：storage.json 中 iCubeAuthInfo://icube-dc: 后面的数字"
                    "（如 76313742634011）\n"
                    "② Trae 客户端版本：客户端「帮助-关于」或 iCubeLastVersion（如 2.3.76922）\n"
                    "其中 Device ID 起决定作用，填真实值后即可签到成功",
                    prefix="trae")

            return self._finish(
                "fail", "Trae签到失败",
                f"领取返回: code={ccode} {claim.get('message', '')}\n{summary}", prefix="trae")

        except TokenInvalidError as e:
            return self._finish(
                "token_invalid", "Trae签到失败：令牌获取失败",
                f"{e.detail or '未知错误'}\n\n"
                "最快的更新方式：在微信/企业微信发「/trae」+ 登录态脚本输出，自动更新全部令牌配置。\n\n"
                "常见解决办法：\n"
                "1. 优先使用 Access Token（从客户端登录态直接提取，绕过换 token 步骤）\n"
                "2. 若必须用 RefreshToken，请确认 ClientID 与签发 refreshToken 的客户端版本匹配\n"
                "3. 确保同一账号只在一个地方执行签到，避免多个脚本互相轮换刷新令牌",
                prefix="trae")
        except requests.exceptions.ConnectionError:
            return self._finish(
                "error", "Trae签到失败",
                "网络连接失败，请检查 MoviePilot 能否访问 api.trae.cn", prefix="trae")
        except Exception as e:
            logger.error(f"WorkBuddyCheckin: Trae签到异常: {e}")
            return self._finish("error", "Trae签到失败", f"异常: {str(e)}", prefix="trae")

    @staticmethod
    def _build_auth_headers(access_token: str, uid: str, domain: str) -> dict:
        """构建需要 Bearer 认证的请求头"""
        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
        }
        if uid:
            headers["X-User-Id"] = uid
        if domain:
            headers["X-Domain"] = domain
        return headers

    # ==================== 通知 ====================

    def _notify_result(self, result: dict):
        """单条结果通知（手动签到/命令触发）"""
        self._notify_results([result])

    def _notify_results(self, results: List[dict]):
        """按通知策略通过 MoviePilot 消息渠道（如企业微信）推送签到结果，多服务合并为一条"""
        results = [r for r in results if r]
        if not results or self._notify_mode == "off":
            logger.info("WorkBuddyCheckin: 通知策略为关闭或无结果，跳过通知")
            return
        fail_status = ("fail", "token_invalid", "error", "no_token", "timeout")
        if self._notify_mode == "fail" and not any(
                r.get("status") in fail_status for r in results):
            logger.info("WorkBuddyCheckin: 通知策略为仅失败通知，本次全部成功，跳过通知")
            return
        if len(results) == 1:
            title = results[0].get("title") or "签到结果"
            text = results[0].get("text", "")
        else:
            title = "每日签到结果"
            text = "\n\n".join(
                f"{r.get('title', '')}\n{r.get('text', '')}".strip() for r in results)
        try:
            kwargs = {"title": title, "text": text}
            if self._message_type:
                kwargs["mtype"] = NotificationType[self._message_type]
            self.post_message(**kwargs)
            logger.info(
                f"WorkBuddyCheckin: 通知已发送（消息类型: "
                f"{self._message_type or '未指定，全部渠道'}） -> {title}"
            )
        except Exception as e:
            logger.error(f"WorkBuddyCheckin: 发送通知失败: {e}")

    # ==================== 界面 ====================

    def get_form(self) -> tuple:
        """插件配置表单"""
        return [
            {
                "component": "VForm",
                "content": [
                    {
                        "component": "VSwitch",
                        "props": {
                            "model": "enabled",
                            "label": "启用插件",
                        }
                    },
                    {
                        "component": "VTextarea",
                        "props": {
                            "model": "refresh_token",
                            "label": "RefreshToken",
                            "placeholder": "粘贴 eyJ 开头的 refreshToken（约700字符）",
                            "rows": 3,
                            "hint": "从 WorkBuddy 桌面端提取；令牌每次签到自动轮换续期，无需频繁更新"
                        }
                    },
                    {
                        "component": "VTextField",
                        "props": {
                            "model": "uid",
                            "label": "User ID（可选）",
                            "placeholder": "如 330111451029",
                            "hint": "WorkBuddy 用户 ID，留空则不发送 X-User-Id 头"
                        }
                    },
                    {
                        "component": "VTextField",
                        "props": {
                            "model": "cron",
                            "label": "签到时间（Cron）",
                            "placeholder": "0 8 * * *（每天8点）",
                            "hint": "标准 Cron 表达式：分 时 日 月 周；WorkBuddy 与 Trae 在该时间一起签到"
                        }
                    },
                    {
                        "component": "VSelect",
                        "props": {
                            "model": "notify_mode",
                            "label": "消息通知",
                            "items": [
                                {"title": "每次签到都通知", "value": "always"},
                                {"title": "仅失败时通知（含令牌失效）", "value": "fail"},
                                {"title": "关闭通知", "value": "off"},
                            ],
                            "hint": "通过 MoviePilot 已配置的消息渠道（如企业微信）推送",
                            "persistent-hint": True,
                        }
                    },
                    {
                        "component": "VSelect",
                        "props": {
                            "model": "message_type",
                            "label": "通知消息类型",
                            "items": [
                                {"title": "不指定（发送到全部渠道）", "value": ""},
                                *[{"title": f"{t.value}（{t.name}）", "value": t.name}
                                  for t in NotificationType],
                            ],
                            "hint": "对应「设定-通知-消息类型」中的分类开关；"
                                    "不指定则不受分类开关限制，消息发到全部已启用渠道。"
                                    "签到类消息一般选「插件」",
                            "persistent-hint": True,
                        }
                    },
                    {
                        "component": "VAlert",
                        "props": {
                            "type": "info",
                            "variant": "tonal",
                            "density": "compact",
                            "class": "mt-2 mb-1",
                            "text": "Trae 签到（api.trae.cn）：建议直接填 Access Token，"
                                    "绕过 refreshToken 换 token 步骤（不同客户端版本的 ClientID 可能不同）；"
                                    "与 WorkBuddy 共用上面的签到时间、通知策略与消息类型，"
                                    "两者签到完成后合并为一条通知"
                        }
                    },
                    {
                        "component": "VSwitch",
                        "props": {
                            "model": "trae_enabled",
                            "label": "启用 Trae 签到",
                        }
                    },
                    {
                        "component": "VTextarea",
                        "props": {
                            "model": "trae_access_token",
                            "label": "Trae Access Token（推荐）",
                            "placeholder": "粘贴 Trae 登录态中的 token（eyJ 开头的 JWT）",
                            "rows": 2,
                            "hint": "直接调用签到接口，最稳定；从客户端 storage.json 解密出来的登录态 JSON 里的 token 字段。"
                                    "有效期约 15-30 天。过期后不用进设置页：在企业微信/微信直接发「/trae」指令，"
                                    "把登录态脚本的输出整段贴在后面一起发，插件会自动解析并更新（token/RefreshToken/"
                                    "User ID/Device ID/客户端版本/过期时间）"
                        }
                    },
                    {
                        "component": "VTextarea",
                        "props": {
                            "model": "trae_refresh_token",
                            "label": "Trae RefreshToken（备选）",
                            "placeholder": "粘贴 Trae 登录态中的 refreshToken",
                            "rows": 2,
                            "hint": "留空则只使用 Access Token；某些客户端版本的 refreshToken 与默认 ClientID 不匹配，"
                                    "报 400 时可尝试填 ClientID 或直接只用 Access Token"
                        }
                    },
                    {
                        "component": "VTextField",
                        "props": {
                            "model": "trae_uid",
                            "label": "Trae User ID",
                            "placeholder": "登录态中的 userId",
                            "hint": "x-uid 请求头必填（Access Token 换 token 时也要用到）"
                        }
                    },
                    {
                        "component": "VTextField",
                        "props": {
                            "model": "trae_client_id",
                            "label": "Trae ClientID（可选）",
                            "placeholder": "留空用默认 ono9krqynydwx5",
                            "hint": "用于 refreshToken 换 accessToken，不同客户端版本可能不同；"
                                    "报 400 refresh token 与 ClientID 不匹配时，从 Trae 客户端抓包确认后填入"
                        }
                    },
                    {
                        "component": "VTextField",
                        "props": {
                            "model": "trae_host",
                            "label": "Trae API 地址",
                            "placeholder": "https://api.trae.cn",
                            "hint": "国内版默认 https://api.trae.cn，一般无需修改"
                        }
                    },
                    {
                        "component": "VTextField",
                        "props": {
                            "model": "trae_device_id",
                            "label": "Trae Device ID（强烈建议填真实值）",
                            "placeholder": "如 76313742634011",
                            "hint": "即客户端登录态中 iCubeAuthInfo://icube-dc: 后面的数字。"
                                    "实测：随机生成的指纹领取积分会被服务端以 9074「当前参与用户太多」风控拒绝，"
                                    "真实指纹才能签到成功"
                        }
                    },
                    {
                        "component": "VTextField",
                        "props": {
                            "model": "trae_machine_id",
                            "label": "Trae Machine ID（可选）",
                            "placeholder": "可留空",
                            "hint": "实测留空/随机值不影响签到，可不填"
                        }
                    },
                    {
                        "component": "VTextField",
                        "props": {
                            "model": "trae_ide_version",
                            "label": "Trae 客户端版本（建议填真实值）",
                            "placeholder": "如 2.3.76922，留空用内置 3.3.67",
                            "hint": "填客户端「帮助-关于」里的版本号，或登录态 iCubeLastVersion 的值。"
                                    "版本和真实设备指纹是服务端领取接口风控的两个关键维度，"
                                    "旧版本硬编码也是 9074 被拒的原因之一；版本代码自动按去掉点的数字生成"
                        }
                    },
                    {
                        "component": "VDivider",
                        "props": {"class": "my-3"},
                    },
                    {
                        "component": "VAlert",
                        "props": {
                            "type": "info",
                            "variant": "tonal",
                            "density": "compact",
                            "class": "mb-2",
                            "text": "把「保存后立即执行一次签到」打开后保存配置，"
                                    "插件会立刻在后台执行一轮 WorkBuddy + Trae 签到，执行完自动复位为关闭。"
                                    "全部执行过程都会写入插件日志（插件卡片上的「日志」按钮）。"
                        }
                    },
                    {
                        "component": "VSwitch",
                        "props": {
                            "model": "run_once",
                            "label": "保存后立即执行一次签到",
                            "color": "primary",
                            "hint": "打开并保存后立即在后台执行一次签到；执行结束自动复位为关闭，不影响定时任务",
                            "persistent-hint": True,
                        }
                    },
                ]
            }
        ], {
            "enabled": False,
            "refresh_token": "",
            "uid": "",
            "cron": "0 8 * * *",
            "notify_mode": "always",
            "message_type": "",
            "trae_enabled": False,
            "trae_access_token": "",
            "trae_refresh_token": "",
            "trae_uid": "",
            "trae_host": "https://api.trae.cn",
            "trae_client_id": "",
            "trae_device_id": "",
            "trae_machine_id": "",
            "trae_ide_version": "",
            "trae_token_expire": "",
            "run_once": False,
        }

    @staticmethod
    def _stat_row(label: str, value: str, value_class: str = "") -> dict:
        """详情页单行统计数据"""
        return {
            "component": "div",
            "props": {"class": "d-flex justify-space-between align-center px-4 py-1"},
            "content": [
                {"component": "span", "props": {"class": "text-medium-emphasis"}, "text": label},
                {"component": "span", "props": {"class": value_class}, "text": value},
            ],
        }

    def get_page(self) -> List[dict]:
        """详情页：仅展示缓存的上次签到结果（不做任何实时网络请求，避免页面卡住）"""
        config = self.get_config() or {}
        last_time = config.get("last_checkin_time", "")
        last_result = config.get("last_checkin_result", "")
        trae_last_time = config.get("last_trae_time", "")
        trae_last_result = config.get("last_trae_result", "")

        wb_rows = []
        if self._refresh_token:
            wb_rows.append(self._stat_row("已配置", "是", "text-success"))
        else:
            wb_rows.append(self._stat_row("已配置", "否", "text-warning"))
        wb_rows.append(self._stat_row("签到时间", config.get("cron", "0 8 * * *")))
        wb_rows.append(self._stat_row(
            "通知策略", {
                "always": "每次通知",
                "fail": "仅失败通知",
                "off": "关闭通知",
            }.get(config.get("notify_mode", "always"), config.get("notify_mode"))
        ))
        mtype_name = (config.get("message_type") or "").strip()
        wb_rows.append(self._stat_row(
            "消息类型",
            {t.name: t.value for t in NotificationType}.get(mtype_name, "未指定（全部渠道）")
        ))
        if last_result:
            wb_rows.append(self._stat_row("上次签到", f"{last_result}（{last_time}）"))

        trae_rows = []
        if self._trae_access_token or self._trae_refresh_token:
            trae_rows.append(self._stat_row("已配置", "是", "text-success"))
        else:
            trae_rows.append(self._stat_row("已配置", "否", "text-warning"))
        if self._trae_access_token:
            trae_rows.append(self._stat_row("令牌来源", "Access Token（直连）"))
        elif self._trae_refresh_token:
            trae_rows.append(self._stat_row("令牌来源", "RefreshToken（自动续期）"))
        if self._trae_uid:
            trae_rows.append(self._stat_row("User ID", self._trae_uid))
        token_expire = (config.get("trae_token_expire") or "").strip()
        if token_expire:
            expire_value = self._trae_expire_text(token_expire)
            expire_class = "text-error" if "已过期" in expire_value else ""
            trae_rows.append(self._stat_row("Token 过期", expire_value, expire_class))
        last_update = (config.get("last_trae_token_update") or "").strip()
        if last_update:
            trae_rows.append(self._stat_row("Token 最近更新", last_update))
        if trae_last_result:
            trae_rows.append(self._stat_row("上次签到", f"{trae_last_result}（{trae_last_time}）"))

        return [
            {
                "component": "VAlert",
                "props": {
                    "type": "info", "variant": "tonal", "density": "compact",
                    "text": "本页仅展示缓存的签到结果。需要立即签到：到插件「设置」打开"
                            "「保存后立即执行一次签到」并保存，执行日志在插件「日志」中查看。"
                }
            },
            {
                "component": "VCard",
                "props": {"variant": "tonal"},
                "content": [
                    {
                        "component": "div",
                        "props": {"class": "px-4 pt-3 pb-1"},
                        "content": [
                            {"component": "span", "props": {"class": "text-h6"}, "text": "WorkBuddy 签到"},
                        ],
                    },
                    *wb_rows,
                ]
            },
            {
                "component": "VCard",
                "props": {"variant": "tonal", "class": "mt-3"},
                "content": [
                    {
                        "component": "div",
                        "props": {"class": "px-4 pt-3 pb-1"},
                        "content": [
                            {"component": "span", "props": {"class": "text-h6"}, "text": "Trae 签到"},
                        ],
                    },
                    *trae_rows,
                ]
            },
        ]

    def stop_service(self):
        """停止插件"""
        if self._session:
            try:
                self._session.close()
            except Exception:
                pass
            self._session = None
