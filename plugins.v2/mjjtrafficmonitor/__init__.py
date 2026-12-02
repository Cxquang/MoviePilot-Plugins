# -*- coding: utf-8 -*-
"""MJJ 主机专用流量监控

监控 https://share.cjy.me/users/userinfo/（MJJ 主机云评测平台 V3.0）账号的
「主机专用流量」余额：每天早上推送一次流量早报，并按设定的周期监控检查，
低于阈值时通过 MoviePilot 消息渠道提醒充值；余额恢复后发送恢复通知。

实现要点：
1. 账号密码登录（GET 取 CSRF Token -> POST /mjj6/），登录态 Cookie 持久化，
   失效后自动重新登录；登录前会清空并重建 Cookie，避免上一轮失效的
   csrftoken 让 CSRF 校验失败后站点静默跳回首页；
2. 直接解析用户信息页 HTML（站点为服务端渲染，无独立 JSON 接口），
   兼容两种版式：旧版 ``<li>主机专用流量: <code>10.0GB</code></li>``，
   以及新版 workspace 卡片（值不在 <code> 里，按「标签 + 最近文本」取值）；
3. 两套定时任务：
   - 每日早报（默认每天 09:00）：无论流量是否充足都推送一次当前流量概况；
   - 周期监控（默认每小时）：低于阈值时提醒充值，余额回到阈值以上时发送恢复通知；
4. 周期监控默认「低于阈值期间每次检查都提醒」，可切换为「仅在刚跌破阈值时提醒一次」，
   避免长时间不足时反复刷屏；
5. 检查失败按相同错误去重提醒。
"""
import re
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import requests
from apscheduler.triggers.cron import CronTrigger

from app.core.config import settings
from app.log import logger
from app.plugins import _PluginBase

BASE_URL = "https://share.cjy.me"
USERINFO_URL = f"{BASE_URL}/users/userinfo/"
LOGIN_POST_URL = f"{BASE_URL}/mjj6/"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
)
CN_TZ = timezone(timedelta(hours=8))
DATE_FMT = "%Y-%m-%d %H:%M:%S"
# 早报发出后短时间内不再重复推送低流量提醒（早报已包含不足提示）
DAILY_REPORT_GRACE_MINUTES = 5
# 恢复历史会话时要丢弃的 Cookie：csrftoken 与登录页表单里的 csrfmiddlewaretoken
# 是一次性配对的，带上旧值会让 Django 的 CSRF 校验失败，站点静默跳回首页
SESSION_COOKIE_SKIP = {"csrftoken"}

# 页面字段：(内部键, 详情页展示名, 页面上可能出现的标签写法)
# 站点 2025 版用户中心把标签改成了「主机专用」「隧道专用」「我评测他人」等，
# 这里按「精确标签优先、宽泛标签兜底」的顺序列出，取值时依次尝试。
TRAFFIC_FIELDS = [
    ("主机专用流量", "主机专用流量", ["主机专用流量", "主机专用", "专用流量", "剩余流量"]),
    ("隧道专用流量", "隧道专用流量", ["隧道专用流量", "隧道专用", "隧道流量"]),
    ("通用流量", "通用流量", ["通用流量"]),
    ("已评测", "已评测流量", ["我评测他人", "已评测流量", "已评测"]),
    ("被评测", "被评测流量", ["他人评测我", "被评测流量", "被评测"]),
]
# 容量类字段（取值按 "10.0GB" 形态校验）
SIZE_FIELDS = [name for name, _, _ in TRAFFIC_FIELDS]
# 页面上的全部标签写法，用于「取到下一个字段为止」的边界判断
ALL_LABELS = [label for _, _, labels in TRAFFIC_FIELDS for label in labels]
# 文本类字段（非容量）
TEXT_FIELDS = ["服务状态", "上次使用时间"]
# 魔力（站点通行券，用于兑换流量）：纯数值，不是容量单位
MAGIC_FIELDS = [("魔力余额", "魔力余额", ["魔力余额", "魔力"])]
MAGIC_PATTERN = r"[0-9]+(?:\.[0-9]+)?"
# 取值时的边界标签：遇到下一个字段标签就停，避免串到相邻字段（「魔力记录」不是字段，也要停）
BOUNDARY_LABELS = ALL_LABELS + TEXT_FIELDS + ["魔力余额", "魔力记录"]
# 登录页表单特征：页面上出现任一即视为未登录
LOGIN_FORM_MARKERS = ('id="id_username"', 'name="username"')
# 登录后才有的导航/版式特征：出现任一即可判定已登录
# （用户中心页可能不再直接展示「主机专用流量」字样，不能只靠字段名判断）
LOGGED_IN_MARKERS = ("我的主机", "我的隧道", "流量记录", "快捷入口", "ws-metric")
# 站点登录成功后下发的 Cookie（Django 默认 sessionid，改版后可能换名）
SESSION_COOKIE_HINTS = ("sessionid", "session", "sid")
# 「主机专用流量」字段的兜底写法（精确标签都取不到时再试）
DEDICATED_LABELS = ("主机专用流量", "主机专用", "专用流量", "剩余流量")
# 容量文本：10.0GB / 800 MB / 0B / 1.5 TB
SIZE_PATTERN = r"[0-9]+(?:\.[0-9]+)?\s*[KMGTP]?B"
# 单位 -> GB 换算系数
SIZE_UNITS = {
    "B": 1 / 1024 ** 3,
    "KB": 1 / 1024 ** 2,
    "MB": 1 / 1024,
    "GB": 1.0,
    "TB": 1024.0,
    "PB": 1024.0 ** 2,
}


class MjjTrafficMonitor(_PluginBase):
    # 插件名称
    plugin_name = "MJJ主机专用流量监控"
    # 插件描述
    plugin_desc = "监控 MJJ 主机云评测平台（share.cjy.me）账号的主机专用流量与魔力余额：每天早上推送流量早报（含魔力余额），并按周期检查，低于阈值时通过 MoviePilot 消息渠道提醒充值，余额恢复后发送恢复通知。"
    # 插件图标
    plugin_icon = "Speedtest.png"
    # 插件版本
    plugin_version = "1.0.6"
    # 插件作者
    plugin_author = "Cxquang"
    # 作者主页
    author_url = "https://github.com/Cxquang"
    # 插件配置项前缀
    plugin_config_prefix = "mjjtrafficmonitor_"
    # 加载顺序
    plugin_order = 50
    # 用户级别
    auth_level = 1

    _enabled: bool = False
    _username: str = ""
    _password: str = ""
    _threshold_gb: float = 2.0
    _cron: str = "0 * * * *"
    _daily_report_enabled: bool = True
    _daily_report_cron: str = "0 9 * * *"
    _alert_every_check: bool = True
    _proxy: str = ""
    _use_system_proxy: bool = True
    _notify_on_error: bool = True
    _last_result: Dict[str, Any] = {}

    # 手动检查与定时检查互斥，避免重复请求
    _lock = threading.Lock()

    def init_plugin(self, config: dict = None):
        """初始化插件配置"""
        if config is None:
            config = self.get_config() or {}
        self._enabled = bool(config.get("enabled"))
        self._username = (config.get("username") or "").strip()
        self._password = (config.get("password") or "").strip()
        try:
            threshold = config.get("threshold_gb")
            self._threshold_gb = float(threshold) if threshold not in (None, "") else 2.0
        except (TypeError, ValueError):
            self._threshold_gb = 2.0
        self._cron = (config.get("cron") or "0 * * * *").strip() or "0 * * * *"
        self._daily_report_enabled = bool(config.get("daily_report_enabled", True))
        self._daily_report_cron = (
            (config.get("daily_report_cron") or "0 9 * * *").strip() or "0 9 * * *"
        )
        self._alert_every_check = bool(config.get("alert_every_check", True))
        self._proxy = (config.get("proxy") or "").strip()
        self._use_system_proxy = bool(config.get("use_system_proxy", True))
        self._notify_on_error = bool(config.get("notify_on_error", True))
        self._last_result = self.get_data("last_result") or {}

        # 立即执行一次：开启并保存后触发，执行完自动关闭
        if config.get("run_once"):
            self._save_config(run_once=False)
            if self.get_state():
                logger.info("MjjTrafficMonitor: 已触发立即检查，5 秒后后台执行")
                threading.Timer(5.0, self.check_and_notify).start()
            else:
                logger.warning("MjjTrafficMonitor: 立即检查已跳过，插件未启用或未配置账号密码")

    def _save_config(self, run_once: bool = False):
        """回写当前配置（保持字段齐全，避免丢项）"""
        self.update_config({
            "enabled": self._enabled,
            "username": self._username,
            "password": self._password,
            "threshold_gb": self._threshold_gb,
            "cron": self._cron,
            "daily_report_enabled": self._daily_report_enabled,
            "daily_report_cron": self._daily_report_cron,
            "alert_every_check": self._alert_every_check,
            "proxy": self._proxy,
            "use_system_proxy": self._use_system_proxy,
            "notify_on_error": self._notify_on_error,
            "run_once": run_once,
        })

    def get_state(self) -> bool:
        return self._enabled and bool(self._username and self._password)

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        """本插件不注册远程指令"""
        return []

    def get_service(self) -> List[dict]:
        """注册定时任务：周期监控 + 每日早报"""
        if not self.get_state():
            return []
        services: List[dict] = []

        def add_service(service_id: str, name: str, cron: str, func):
            trigger = self._build_trigger(cron, name)
            if trigger:
                services.append({
                    "id": service_id,
                    "name": name,
                    "trigger": trigger,
                    "func": func,
                    "kwargs": {},
                })

        add_service(
            "MjjTrafficMonitor", "MJJ主机专用流量检查",
            self._cron, self.check_and_notify,
        )
        if self._daily_report_enabled:
            add_service(
                "MjjTrafficMonitorDaily", "MJJ流量每日早报",
                self._daily_report_cron, self.send_daily_report,
            )
        return services

    @staticmethod
    def _build_trigger(cron: str, name: str) -> Optional[CronTrigger]:
        """把 cron 表达式转成触发器，非法时记日志并跳过该任务"""
        cron = (cron or "").strip()
        if not cron:
            return None
        try:
            return CronTrigger.from_crontab(cron)
        except Exception as e:
            logger.error(f"MjjTrafficMonitor: {name} cron 表达式不正确({cron}): {e}")
            return None

    def get_api(self) -> List[Dict[str, Any]]:
        return [
            {
                "path": "/check",
                "endpoint": self.api_check,
                "methods": ["GET"],
                "summary": "立即检查主机专用流量",
            },
            {
                "path": "/report",
                "endpoint": self.api_report,
                "methods": ["GET"],
                "summary": "立即发送一次流量早报",
            },
        ]

    def api_check(self, **kwargs) -> Dict[str, Any]:
        """API：立即检查（详情页按钮）"""
        result = self.check_and_notify()
        return {
            "code": 0 if result.get("success") else 1,
            "msg": result.get("message") or "检查完成",
            "data": result,
        }

    def api_report(self, **kwargs) -> Dict[str, Any]:
        """API：立即发送早报（详情页按钮）"""
        result = self.send_daily_report()
        return {
            "code": 0 if result.get("success") else 1,
            "msg": result.get("message") or "早报已发送",
            "data": result,
        }

    def check_and_notify(self) -> Dict[str, Any]:
        """周期监控：低于阈值时提醒充值，恢复时提醒"""
        return self._run(daily=False)

    def send_daily_report(self) -> Dict[str, Any]:
        """每日早报：无论流量是否充足都推送一次概况"""
        return self._run(daily=True)

    def _run(self, daily: bool = False) -> Dict[str, Any]:
        """执行一次检查（加锁，手动与定时互斥）"""
        if not self.get_state():
            return {"success": False, "message": "插件未启用或未配置账号密码"}
        if not self._lock.acquire(blocking=False):
            logger.info("MjjTrafficMonitor: 上一次检查尚未结束，跳过本次")
            return {"success": False, "message": "上一次检查仍在进行中"}
        try:
            return self._do_check(daily=daily)
        finally:
            self._lock.release()

    def _do_check(self, daily: bool = False) -> Dict[str, Any]:
        """登录 -> 抓取用户信息页 -> 解析流量 -> 判断并通知"""
        now = datetime.now(CN_TZ)
        action = "每日早报" if daily else "检查"
        logger.info(f"MjjTrafficMonitor: 开始{action}主机专用流量")
        try:
            data = self._fetch_userinfo()
            dedicated_gb = data.get("dedicated_gb")
            if dedicated_gb is None:
                self._dump_page(data)
                extra = "；".join(data.get("traffic_context") or []) or "页面上没有任何容量文本"
                raise RuntimeError(
                    "未能从用户信息页解析出「主机专用流量」，站点结构可能已调整"
                    f"（{data.get('page_brief') or '无页面摘要'}）"
                    f"；页面容量文本：{extra}"
                )

            below = dedicated_gb < self._threshold_gb
            state = self.get_data("alert_state") or {}
            was_below = bool(state.get("below"))
            last_alert_at = state.get("last_alert_at") or ""
            last_report_at = state.get("last_report_at") or ""

            notified_low = False
            if daily:
                # 早报无论是否低于阈值都推送；低于阈值时顺带刷新低流量提醒时间
                self._notify_daily(data, dedicated_gb, below)
                last_report_at = now.strftime(DATE_FMT)
                notified_low = below
            elif below:
                # 早报刚发过就不再重复提醒（早报里已包含「不足」提示）
                recent_report = self._within_minutes(
                    now, last_report_at, DAILY_REPORT_GRACE_MINUTES
                )
                if not recent_report and (self._alert_every_check or not was_below):
                    self._notify_low(data)
                    notified_low = True
            elif was_below:
                self._notify_recovered(data)

            if notified_low:
                last_alert_at = now.strftime(DATE_FMT)

            self.save_data("alert_state", {
                "below": below,
                "updated_at": now.strftime(DATE_FMT),
                "last_alert_at": last_alert_at,
                "last_report_at": last_report_at,
            })
            # 检查成功则清除历史错误，便于下次出现新错误时再次提醒
            self.save_data("last_error", "")

            result = {
                "success": True,
                "daily": daily,
                "time": now.strftime(DATE_FMT),
                "message": "早报已发送" if daily else "检查完成",
                "below": below,
                "threshold_gb": self._threshold_gb,
                "dedicated_gb": round(dedicated_gb, 3),
                "magic": data.get("magic") or "",
                "magic_value": data.get("magic_value"),
                "fields": data.get("fields") or {},
                "service_status": data.get("service_status") or "",
                "last_used": data.get("last_used") or "",
            }
            self._last_result = result
            self.save_data("last_result", result)
            logger.info(
                f"MjjTrafficMonitor: {action}完成，主机专用流量 "
                f"{data.get('fields', {}).get('主机专用流量', '未知')}"
                f"（{dedicated_gb:.2f}GB），阈值 {self._threshold_gb:g}GB，"
                f"{'低于阈值' if below else '正常'}"
            )
            return result
        except Exception as e:
            message = str(e) or e.__class__.__name__
            logger.error(f"MjjTrafficMonitor: {action}失败 - {message}")
            self._notify_error(message)
            result = {
                "success": False,
                "daily": daily,
                "time": now.strftime(DATE_FMT),
                "message": message,
                "threshold_gb": self._threshold_gb,
                "fields": {},
            }
            self._last_result = result
            self.save_data("last_result", result)
            return result

    @staticmethod
    def _within_minutes(now: datetime, timestamp: str, minutes: int) -> bool:
        """判断时间戳是否落在最近 minutes 分钟内"""
        if not timestamp:
            return False
        try:
            last = datetime.strptime(timestamp, DATE_FMT).replace(tzinfo=CN_TZ)
        except (TypeError, ValueError):
            return False
        return now - last < timedelta(minutes=minutes)

    # ---------- 登录与会话 ----------

    def _fetch_userinfo(self) -> Dict[str, Any]:
        """获取已登录会话并解析用户信息页"""
        _, html = self._get_session()
        return self._parse_userinfo(html)

    def _get_session(self) -> Tuple[requests.Session, str]:
        """获取已登录会话，返回 (session, 用户信息页 HTML)"""
        session = requests.Session()
        session.headers.update({
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9",
        })
        if self._proxy:
            proxy = self._normalize_proxy(self._proxy)
            session.proxies = {"http": proxy, "https": proxy}
        else:
            proxies = self._system_proxies()
            if proxies:
                session.proxies = proxies
        # 恢复上次保存的 Cookie（sessionid 等），但 csrftoken 必须丢弃：
        # 它和登录页表单里的 csrfmiddlewaretoken 是一次性配对的，旧值会让
        # POST /mjj6/ 的 CSRF 校验失败，站点不报错、直接跳回首页，
        # 在插件里就表现为「账号密码正确却一直登录失败」。
        saved = self.get_data("cookies") or {}
        if isinstance(saved, dict):
            for name, value in saved.items():
                if not name or not value or name in SESSION_COOKIE_SKIP:
                    continue
                session.cookies.set(name, value, domain="share.cjy.me", path="/")

        html = self._request(session, "GET", USERINFO_URL).text
        if not self._is_logged_in(html):
            logger.info("MjjTrafficMonitor: 会话已失效，重新登录")
            html = self._login(session)
            if not self._is_logged_in(html):
                raise RuntimeError(
                    "登录后仍无法进入用户信息页，站点未返回流量字段"
                    f"（{self._page_brief(html)}）"
                )
        self._save_cookies(session)
        return session, html

    def _login(self, session: requests.Session) -> str:
        """账号密码登录，返回登录后的用户信息页 HTML"""
        # 登录前清空 Cookie：上一次失败留下的 sessionid / csrftoken 会让
        # 表单 token 与 Cookie 里的 secret 对不上，Django 判 CSRF 失败后
        # 静默 302 回首页，插件只能看到一个「没有登录表单也没登录」的页面。
        session.cookies.clear()
        page = self._request(session, "GET", USERINFO_URL)
        token = self._extract_csrf(page.text)
        if not token:
            raise RuntimeError(
                f"登录页未找到 CSRF Token（{self._page_brief(page.text)}）"
            )
        # 站点若只渲染表单、没下发 csrftoken Cookie（或被代理改写），
        # 用表单 token 补一个，保证 Cookie 与表单成对；已有真值时不覆盖。
        if not session.cookies.get("csrftoken"):
            session.cookies.set("csrftoken", token, domain="share.cjy.me", path="/")
        resp = self._request(
            session, "POST", LOGIN_POST_URL,
            data={
                "csrfmiddlewaretoken": token,
                "username": self._username,
                "password": self._password,
                "next": "/users/userinfo/",
            },
            headers={"Referer": USERINFO_URL, "Origin": BASE_URL},
        )
        if self._is_logged_in(resp.text):
            return resp.text
        # POST 未直接返回用户信息页时，再访问一次确认登录态
        html = self._request(session, "GET", USERINFO_URL).text
        if self._is_logged_in(html):
            return html
        # 把站点自己给出的原因带进错误消息（如「没有这个用户！」「密码错误」）
        reason = self._extract_flash(resp.text) or self._extract_flash(html)
        if reason:
            raise RuntimeError(f"登录失败：{reason}")
        if not self._session_cookie_names(session):
            raise RuntimeError(
                "登录失败：站点没有下发登录 Cookie，"
                "POST /mjj6/ 的 CSRF 校验未通过或被站点拦截"
                f"（{self._page_brief(resp.text)}）"
            )
        raise RuntimeError(
            "登录失败：账号已登录，但用户信息页没有流量字段，"
            f"站点页面结构可能已调整（{self._page_brief(html)}）"
        )

    def _system_proxies(self) -> Optional[Dict[str, str]]:
        """按开关读取 MP 系统代理（设置 → 网络 → 代理 IP:PORT）"""
        if not self._use_system_proxy:
            return None
        proxy = (getattr(settings, "PROXY_HOST", None) or "").strip()
        if not proxy:
            logger.info("MjjTrafficMonitor: 已开启使用 MP 系统代理，但 MP 未配置代理，改走直连")
            return None
        proxy = self._normalize_proxy(proxy)
        logger.info(f"MjjTrafficMonitor: 使用 MP 系统代理 {self._mask_proxy(proxy)}")
        return {"http": proxy, "https": proxy}

    @staticmethod
    def _normalize_proxy(proxy: str) -> str:
        """补全代理协议，MP 系统代理常见格式为 IP:PORT"""
        proxy = (proxy or "").strip()
        if proxy and not re.match(r"^https?://", proxy, re.I):
            proxy = "http://" + proxy
        return proxy

    @staticmethod
    def _mask_proxy(proxy: str) -> str:
        """隐藏代理地址中的账号密码"""
        return re.sub(r"//[^/@]+@", "//***@", proxy)

    def _save_cookies(self, session: requests.Session):
        """持久化站点 Cookie，避免每次检查都重新登录"""
        cookies = {
            c.name: c.value
            for c in session.cookies
            if "cjy.me" in (c.domain or "") and c.name and c.value
        }
        if cookies:
            self.save_data("cookies", cookies)

    @staticmethod
    def _session_cookie_names(session: requests.Session) -> List[str]:
        """返回会话里的登录类 Cookie 名（不写死 sessionid）"""
        names: List[str] = []
        try:
            for cookie in session.cookies:
                name = getattr(cookie, "name", "") or ""
                if name and any(hint in name.lower() for hint in SESSION_COOKIE_HINTS):
                    names.append(name)
        except TypeError:
            return names
        return names

    @staticmethod
    def _is_logged_in(html: str) -> bool:
        """判定是否已登录：没有登录表单，且能看到登录后的内容"""
        if not html:
            return False
        if any(marker in html for marker in LOGIN_FORM_MARKERS):
            return False
        if "没有这个用户" in html:
            return False
        if "主机专用流量" in html:
            return True
        # 新版用户中心页把流量放进卡片，标题区可能不再出现字段名，
        # 改看只有登录后才渲染的导航与版式特征。
        if any(marker in html for marker in LOGGED_IN_MARKERS):
            return True
        return sum(1 for name in SIZE_FIELDS if name in html) >= 2

    @staticmethod
    def _extract_csrf(html: str) -> Optional[str]:
        """提取表单里的 csrfmiddlewaretoken（不依赖属性顺序，单双引号都认）"""
        for tag in re.findall(r"<input[^>]*>", html or "", re.I):
            if "csrfmiddlewaretoken" not in tag:
                continue
            m = re.search(r"""(?:value)\s*=\s*["']([^"']+)["']""", tag, re.I)
            if m:
                return m.group(1)
        return None

    @staticmethod
    def _request(session: requests.Session, method: str, url: str, **kwargs) -> requests.Response:
        kwargs.setdefault("timeout", 30)
        resp = session.request(method, url, **kwargs)
        if resp.status_code >= 400:
            hint = "（可能被 Cloudflare 拦截）" if resp.status_code in (403, 503) else ""
            raise RuntimeError(f"请求 {url} 失败：HTTP {resp.status_code}{hint}")
        return resp

    # ---------- 页面解析 ----------

    def _parse_userinfo(self, html: str) -> Dict[str, Any]:
        """解析用户信息页中的流量字段"""
        values: Dict[str, str] = {}
        for name, _, labels in TRAFFIC_FIELDS:
            values[name] = self._extract_by_labels(html, labels) or ""
        dedicated = values.get("主机专用流量") or self._extract_dedicated(html) or ""
        if dedicated:
            values["主机专用流量"] = dedicated
        magic = self._extract_magic(html) or ""
        return {
            "fields": {
                display: (values.get(name) or "未获取")
                for name, display, _ in TRAFFIC_FIELDS
            },
            "service_status": self._extract_field(html, "服务状态") or "",
            "last_used": self._extract_field(html, "上次使用时间") or "",
            "dedicated_gb": self._to_gb(dedicated),
            "magic": magic,
            "magic_value": self._to_number(magic),
            "page_brief": self._page_brief(html),
            "traffic_context": self._traffic_context(html),
        }

    @staticmethod
    def _extract_code(html: str, label: str) -> Optional[str]:
        """提取 ``<li>标签: <code>值</code>`` 中的值（站点旧版版式）"""
        pattern = re.escape(label) + r"\s*[:：]?\s*<code[^>]*>\s*([^<]*?)\s*</code>"
        m = re.search(pattern, html, re.S)
        return m.group(1).strip() if m else None

    @staticmethod
    def _extract_metric(html: str, label: str, size_only: bool = False) -> Optional[str]:
        """新版 workspace 卡片版式兜底：取标签之后最近的一段文本

        站点 2024 起把用户页换成 KPI 卡片（ws-metrics / ws-metric-note），
        值不再包在 <code> 里，只能按「标签 + 最近文本」容错取值；
        取到下一个字段标签为止，避免串到相邻字段的值。
        """
        if not html:
            return None
        labels = [name for name in BOUNDARY_LABELS if name != label]
        for m in re.finditer(re.escape(label), html):
            tail = html[m.end(): m.end() + 800]
            stops = [tail.find(other) for other in labels]
            stops = [pos for pos in stops if pos >= 0]
            if stops:
                tail = tail[:min(stops)]
            text = re.sub(r"<[^>]+>", " ", tail)
            text = re.sub(r"\s+", " ", text).strip().lstrip(":：")
            if not text:
                continue
            if size_only:
                found = re.search(r"([0-9]+(?:\.[0-9]+)?\s*[KMGTP]?B)\b", text)
                if found:
                    return re.sub(r"\s+", "", found.group(1))
            elif len(text) <= 40:
                return text
        return None

    @classmethod
    def _extract_field(cls, html: str, label: str, size_only: bool = False) -> Optional[str]:
        """先按旧版 <code> 结构取值，取不到再按新版卡片版式兜底"""
        value = cls._extract_code(html, label)
        if value:
            return value
        return cls._extract_metric(html, label, size_only=size_only)

    @classmethod
    def _extract_by_labels(cls, html: str, labels: List[str]) -> Optional[str]:
        """按「精确标签优先」的顺序依次尝试多个标签写法"""
        for label in labels:
            value = cls._extract_field(html, label, size_only=True)
            if value and re.fullmatch(SIZE_PATTERN, value):
                return value
        return None

    @classmethod
    def _extract_magic(cls, html: str) -> Optional[str]:
        """提取「魔力余额」（站点通行券，用来兑换流量）

        旧版页面把值包在 code 标签里，新版卡片只写「魔力余额 202.09」；
        取到的文本里再抽纯数字，避免把后面的「魔力记录」等文字串进来。
        """
        if not html:
            return None
        for label in MAGIC_FIELDS[0][2]:
            value = cls._extract_field(html, label)
            if not value:
                continue
            found = re.search(MAGIC_PATTERN, value)
            if found:
                return found.group(0)
        return None

    @classmethod
    def _extract_dedicated(cls, html: str) -> Optional[str]:
        """兜底取「主机专用流量」：兼容新版页面的多种字段写法

        依次尝试「主机专用流量」「主机流量」「专用流量」「剩余流量」；
        其中「专用流量」会同时命中「隧道专用流量」，取到容量后还要排除
        隧道字段（两者单位不同，值不会相同，仅作兜底顺序保证）。
        """
        if not html:
            return None
        for label in DEDICATED_LABELS:
            value = cls._extract_field(html, label, size_only=True)
            if value and re.fullmatch(SIZE_PATTERN, value):
                if label == "专用流量":
                    idx = html.find(label)
                    if idx > 0 and "隧道" in html[max(0, idx - 6):idx]:
                        continue
                return value
        return None

    @staticmethod
    def _traffic_context(html: str, limit: int = 6) -> List[str]:
        """抓取页面里所有容量文本及其上下文，用于解析失败时定位真实结构"""
        if not html:
            return []
        text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html, flags=re.S | re.I)
        text = re.sub(r"<[^>]+>", " ", text)
        text = re.sub(r"\s+", " ", text).strip()
        snippets: List[str] = []
        for m in re.finditer(SIZE_PATTERN, text):
            start = max(0, m.start() - 40)
            end = min(len(text), m.end() + 20)
            snippet = text[start:end].strip()
            if snippet and snippet not in snippets:
                snippets.append(snippet)
            if len(snippets) >= limit:
                break
        return snippets

    @staticmethod
    def _extract_flash(html: str) -> Optional[str]:
        """提取站点提示条文字（Django messages），用于还原登录失败的真实原因"""
        if not html:
            return None
        patterns = (
            r'<ul[^>]*class="[^"]*ws-messages[^"]*"[^>]*>(.*?)</ul>',
            r'<div[^>]*class="[^"]*message-body[^"]*"[^>]*>(.*?)</div>',
            r'<div[^>]*class="[^"]*notification[^"]*"[^>]*>(.*?)</div>',
        )
        for pattern in patterns:
            for block in re.findall(pattern, html, re.S | re.I):
                text = re.sub(r"<[^>]+>", " ", block)
                text = re.sub(r"\s+", " ", text).strip()
                if text:
                    return text[:200]
        return None

    def _dump_page(self, data: Dict[str, Any]):
        """把解析失败的页面摘要写进插件数据，方便用户在详情页/日志里回传"""
        try:
            self.save_data("last_page_debug", {
                "time": datetime.now(CN_TZ).strftime(DATE_FMT),
                "brief": data.get("page_brief") or "",
                "traffic_context": data.get("traffic_context") or [],
                "fields": data.get("fields") or {},
            })
        except Exception as e:  # 诊断信息写入失败不影响主流程
            logger.error(f"MjjTrafficMonitor: 保存页面诊断信息失败 - {e}")

    @staticmethod
    def _page_brief(html: str) -> str:
        """页面摘要（标题 + 正文前 80 字），用于错误提示与日志定位"""
        if not html:
            return "响应为空"
        title = re.search(r"<title[^>]*>(.*?)</title>", html, re.S | re.I)
        text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html, flags=re.S | re.I)
        text = re.sub(r"<[^>]+>", " ", text)
        text = re.sub(r"\s+", " ", text).strip()
        name = re.sub(r"\s+", " ", title.group(1)).strip() if title else ""
        if name:
            return f"标题「{name}」，正文「{text[:80]}」"
        return f"正文「{text[:80]}」"

    @staticmethod
    def _to_number(value: str) -> Optional[float]:
        """把 "202.09" 这类纯数字文本转成数值"""
        if not value:
            return None
        m = re.match(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*$", value)
        return float(m.group(1)) if m else None

    @staticmethod
    def _to_gb(value: str) -> Optional[float]:
        """把 "10.0GB" / "0B" 等换算为 GB 数值"""
        if not value:
            return None
        m = re.match(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*([KMGTP]?B)\s*$", value, re.I)
        if not m:
            return None
        return float(m.group(1)) * SIZE_UNITS.get(m.group(2).upper(), 0.0)

    # ---------- 通知 ----------

    def _notify_low(self, data: Dict[str, Any]):
        fields = data.get("fields") or {}
        text = (
            f"主机专用流量：{fields.get('主机专用流量', '未知')}"
            f"（提醒阈值 {self._threshold_gb:g}GB）\n"
            f"隧道专用流量：{fields.get('隧道专用流量', '未知')}\n"
            f"通用流量：{fields.get('通用流量', '未知')}\n"
            f"检查时间：{datetime.now(CN_TZ):%Y-%m-%d %H:%M:%S}\n\n"
            f"专用流量已低于阈值，请及时充值。\n{USERINFO_URL}"
        )
        self._send("MJJ 主机专用流量不足", text)

    def _notify_recovered(self, data: Dict[str, Any]):
        fields = data.get("fields") or {}
        text = (
            f"主机专用流量：{fields.get('主机专用流量', '未知')}"
            f"（提醒阈值 {self._threshold_gb:g}GB）\n"
            f"检查时间：{datetime.now(CN_TZ):%Y-%m-%d %H:%M:%S}\n\n"
            f"专用流量已回到阈值以上，无需充值。\n{USERINFO_URL}"
        )
        self._send("MJJ 主机专用流量已恢复", text)

    def _notify_daily(self, data: Dict[str, Any], dedicated_gb: float, below: bool):
        """每日早报：完整流量概况 + 当前是否低于阈值"""
        fields = data.get("fields") or {}
        lines = [
            f"主机专用流量：{fields.get('主机专用流量', '未知')}"
            f"（剩余 {dedicated_gb:.2f}GB / 阈值 {self._threshold_gb:g}GB）",
            f"隧道专用流量：{fields.get('隧道专用流量', '未知')}",
            f"通用流量：{fields.get('通用流量', '未知')}",
            f"已评测流量：{fields.get('已评测流量', '未知')}",
            f"被评测流量：{fields.get('被评测流量', '未知')}",
            f"魔力余额：{data.get('magic') or '未获取'}（通行券，可用于兑换流量）",
        ]
        if data.get("service_status"):
            lines.append(f"服务状态：{data['service_status']}")
        if data.get("last_used"):
            lines.append(f"上次使用时间：{data['last_used']}")
        lines.append(f"检查时间：{datetime.now(CN_TZ):%Y-%m-%d %H:%M:%S}")
        lines.append("")
        if below:
            lines.append("⚠️ 主机专用流量已低于阈值，请及时充值。")
        else:
            lines.append("✅ 主机专用流量正常，暂无需充值。")
        lines.append(USERINFO_URL)
        title = "MJJ 每日流量早报" + ("（流量不足）" if below else "")
        self._send(title, "\n".join(lines))

    def _notify_error(self, message: str):
        """检查失败通知：相同错误只提醒一次，避免周期性刷屏"""
        if not self._notify_on_error:
            return
        if str(self.get_data("last_error") or "") == message:
            return
        self.save_data("last_error", message)
        text = (
            f"检查失败：{message}\n"
            f"时间：{datetime.now(CN_TZ):%Y-%m-%d %H:%M:%S}\n"
            f"请检查账号密码、网络或站点状态。\n{USERINFO_URL}"
        )
        self._send("MJJ 流量监控检查失败", text)

    def _send(self, title: str, text: str):
        try:
            self.post_message(title=title, text=text)
            logger.info(f"MjjTrafficMonitor: 通知已发送 -> {title}")
        except Exception as e:
            logger.error(f"MjjTrafficMonitor: 发送通知失败: {e}")

    # ---------- 界面 ----------

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        return [
            {
                "component": "VForm",
                "content": [
                    {"component": "VRow", "content": [
                        {"component": "VCol", "props": {"cols": 12, "md": 6}, "content": [
                            {"component": "VSwitch", "props": {"model": "enabled", "label": "启用插件"}}
                        ]},
                        {"component": "VCol", "props": {"cols": 12, "md": 6}, "content": [
                            {"component": "VSwitch", "props": {
                                "model": "notify_on_error",
                                "label": "检查失败时通知（相同错误只提醒一次）"
                            }}
                        ]},
                    ]},
                    {"component": "VRow", "content": [
                        {"component": "VCol", "props": {"cols": 12, "md": 6}, "content": [
                            {"component": "VTextField", "props": {"model": "username", "label": "用户名"}}
                        ]},
                        {"component": "VCol", "props": {"cols": 12, "md": 6}, "content": [
                            {"component": "VTextField", "props": {
                                "model": "password", "label": "密码", "type": "password"
                            }}
                        ]},
                    ]},
                    {"component": "VRow", "content": [
                        {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [
                            {"component": "VTextField", "props": {
                                "model": "threshold_gb", "label": "剩余流量阈值（GB）",
                                "type": "number", "placeholder": "低于该值提醒，默认 2"
                            }}
                        ]},
                        {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [
                            {"component": "VTextField", "props": {
                                "model": "cron", "label": "监控检查周期（Cron）",
                                "placeholder": "默认每小时：0 * * * *"
                            }}
                        ]},
                        {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [
                            {"component": "VTextField", "props": {
                                "model": "proxy", "label": "代理地址（可选，优先于系统代理）",
                                "placeholder": "http://127.0.0.1:7890"
                            }}
                        ]},
                    ]},
                    {"component": "VRow", "content": [
                        {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [
                            {"component": "VSwitch", "props": {
                                "model": "daily_report_enabled",
                                "label": "发送每日流量早报"
                            }}
                        ]},
                        {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [
                            {"component": "VTextField", "props": {
                                "model": "daily_report_cron", "label": "每日早报时间（Cron）",
                                "placeholder": "默认每天早上 9 点：0 9 * * *"
                            }}
                        ]},
                        {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [
                            {"component": "VSwitch", "props": {
                                "model": "alert_every_check",
                                "label": "低于阈值时每次检查都提醒",
                                "placeholder": "关闭后仅在刚跌破阈值时提醒一次（早报仍会每天提示）"
                            }}
                        ]},
                    ]},
                    {"component": "VRow", "content": [
                        {"component": "VCol", "props": {"cols": 12}, "content": [
                            {"component": "VSwitch", "props": {
                                "model": "use_system_proxy",
                                "label": "使用 MP 系统代理",
                                "placeholder": "走 MoviePilot 设置 → 网络 → 代理（IP:PORT），上方代理地址留空时生效"
                            }}
                        ]},
                    ]},
                    {"component": "VRow", "content": [
                        {"component": "VCol", "props": {"cols": 12}, "content": [
                            {"component": "VSwitch", "props": {
                                "model": "run_once", "label": "立即执行一次",
                                "placeholder": "开启并保存后立即检查一次（执行完自动关闭，用于验证配置）"
                            }}
                        ]},
                    ]},
                    {"component": "VAlert", "props": {
                        "type": "info",
                        "variant": "tonal",
                        "text": "登录 share.cjy.me 后解析账号的「主机专用流量」余额：每天按早报时间推送一次流量概况；"
                                "监控周期内低于阈值时提醒充值（默认每次检查都提醒，可关闭为仅在跌破阈值时提醒一次），"
                                "余额回到阈值以上时发送一次恢复通知。默认每小时检查、每天早上 9 点发送早报、剩余低于 2GB 提醒。"
                                "站点每周一会将专用流量按比例转换为通用流量，周一余额下降属于正常现象。"
                                "代理优先级：上方代理地址 > MP 系统代理（开关开启时）> 直连。"
                    }},
                ],
            }
        ], {
            "enabled": False,
            "username": "",
            "password": "",
            "threshold_gb": 2,
            "cron": "0 * * * *",
            "daily_report_enabled": True,
            "daily_report_cron": "0 9 * * *",
            "alert_every_check": True,
            "proxy": "",
            "use_system_proxy": True,
            "notify_on_error": True,
            "run_once": False,
        }

    def get_page(self) -> List[dict]:
        if not self.get_state():
            return [{
                "component": "VAlert",
                "props": {
                    "type": "warning",
                    "variant": "tonal",
                    "text": "插件未启用或未配置账号密码，请先完成配置并保存。",
                },
            }]

        r = self._last_result or self.get_data("last_result") or {}
        state = self.get_data("alert_state") or {}
        fields = r.get("fields") or {}
        content: List[dict] = [
            {"component": "VRow", "content": [
                {"component": "VCol", "props": {"cols": 6, "md": 3}, "content": [
                    {"component": "VStat", "props": {
                        "name": "主机专用流量",
                        "value": fields.get("主机专用流量", "未获取"),
                    }}
                ]},
                {"component": "VCol", "props": {"cols": 6, "md": 3}, "content": [
                    {"component": "VStat", "props": {
                        "name": "提醒阈值",
                        "value": f"{self._threshold_gb:g}GB",
                    }}
                ]},
                {"component": "VCol", "props": {"cols": 6, "md": 3}, "content": [
                    {"component": "VStat", "props": {"name": "上次检查", "value": r.get("time") or "未执行"}}
                ]},
                {"component": "VCol", "props": {"cols": 6, "md": 3}, "content": [
                    {"component": "VStat", "props": {"name": "监控周期", "value": self._cron}}
                ]},
            ]},
        ]

        detail_names = ["隧道专用流量", "通用流量", "已评测流量", "被评测流量", "魔力余额"]
        detail_cols = []
        for name in detail_names:
            detail_cols.append({
                "component": "VCol", "props": {"cols": 6, "md": 3},
                "content": [{"component": "VStat", "props": {
                    "name": name,
                    "value": (r.get("magic") or "未获取") if name == "魔力余额"
                    else fields.get(name, "未获取"),
                }}],
            })
        if detail_cols:
            content.append({"component": "VRow", "content": detail_cols})

        content.append({"component": "VRow", "content": [
            {"component": "VCol", "props": {"cols": 6, "md": 3}, "content": [
                {"component": "VStat", "props": {
                    "name": "每日早报",
                    "value": self._daily_report_cron if self._daily_report_enabled else "已关闭",
                }}
            ]},
            {"component": "VCol", "props": {"cols": 6, "md": 3}, "content": [
                {"component": "VStat", "props": {
                    "name": "上次早报", "value": state.get("last_report_at") or "未执行",
                }}
            ]},
            {"component": "VCol", "props": {"cols": 6, "md": 3}, "content": [
                {"component": "VStat", "props": {
                    "name": "服务状态", "value": r.get("service_status") or "未获取",
                }}
            ]},
            {"component": "VCol", "props": {"cols": 6, "md": 3}, "content": [
                {"component": "VStat", "props": {
                    "name": "上次使用时间", "value": r.get("last_used") or "未获取",
                }}
            ]},
        ]})

        if r.get("success") is False:
            content.append({"component": "VAlert", "props": {
                "type": "error", "variant": "tonal",
                "text": str(r.get("message") or "检查失败")[:500],
            }})
        elif r.get("below"):
            content.append({"component": "VAlert", "props": {
                "type": "warning", "variant": "tonal",
                "text": f"当前主机专用流量低于阈值 {self._threshold_gb:g}GB，请及时充值。",
            }})
        elif r:
            content.append({"component": "VAlert", "props": {
                "type": "success", "variant": "tonal", "text": "专用流量正常。",
            }})

        content.append({"component": "VRow", "content": [
            {"component": "VCol", "props": {"cols": 12, "md": 6}, "content": [
                {"component": "VBtn", "props": {"color": "primary", "block": True, "text": "立即检查"},
                 "events": {"click": {"api": "plugin/MjjTrafficMonitor/check", "method": "get"}}}
            ]},
            {"component": "VCol", "props": {"cols": 12, "md": 6}, "content": [
                {"component": "VBtn", "props": {"color": "secondary", "block": True, "text": "立即发送早报"},
                 "events": {"click": {"api": "plugin/MjjTrafficMonitor/report", "method": "get"}}}
            ]},
        ]})

        return [{"component": "VCard", "props": {"title": "MJJ 主机专用流量"}, "content": content}]

    def stop_service(self):
        pass
