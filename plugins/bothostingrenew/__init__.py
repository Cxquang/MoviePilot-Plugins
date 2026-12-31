# -*- coding: utf-8 -*-
"""Bot-Hosting.net 自动续期插件

移植自 eooce/Auto-Renew-Bothosting（GitHub Actions + SeleniumBase 方案），
改为 MoviePilot 内运行的浏览器自动化实现：
1. 登录优先 session_token（免登录页 Turnstile），失效/缺失时账号密码登录兜底（处理登录页 Turnstile），无密码时可走 Discord OAuth 换新
2. 每天定时检查账单页，距到期不足 24 小时才执行续期
3. 用 Playwright 启动 Chromium 模拟真人点击续期，在弹窗中处理 Cloudflare Turnstile
4. 浏览器失败时触发 GitHub Actions（workflow_dispatch）兜底，触发成功后插件立即结束，结果由 Action 仓库自行推送
5. 成功/失败结果通过 MP 消息渠道推送（可到企业微信）

参考与致谢：https://github.com/eooce/Auto-Renew-Bothosting
"""
import os
import re
import sys
import time
import random
import shutil
import threading
import traceback
import subprocess
from datetime import datetime, timezone, timedelta
from typing import Any, List, Dict, Tuple, Optional
from urllib.parse import urlparse

import requests

from apscheduler.triggers.cron import CronTrigger
from app.core.event import eventmanager, Event
from app.log import logger
from app.plugins import _PluginBase
from app.schemas.types import EventType, NotificationType

# 站点常量（来自前端逆向：PUBLIC_API_URL / PUBLIC_DISCORD_CLIENT_ID）
BASE_URL = "https://bot-hosting.net"
BILLINGS_URL = f"{BASE_URL}/dash/billings"
DISCORD_LOGIN_URL = f"{BASE_URL}/login/discord"
DISCORD_CLIENT_ID = "884382422530158623"
DISCORD_AUTHORIZE_API = "https://discord.com/api/v9/oauth2/authorize"
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36")
CN_TZ = timezone(timedelta(hours=8))

# 站点 DOM（真机确认）
DIALOG_SELECTOR = "#renew-dialog"
DIALOG_CONFIRM_SELECTOR = "#renew-dialog button.btn-primary"
TURNSTILE_FRAME_SELECTOR = 'iframe[src*="challenges.cloudflare.com"]'
TURNSTILE_API = "https://challenges.cloudflare.com/turnstile/v0/api.js"

# 浏览器参数
BROWSERS_PATH = "/config/.playwright"   # 持久化到 config 卷，重建容器不用重复下载
STORAGE_STATE_PATH = "/config/bothosting_state.json"  # 登录态持久化（cookie/localStorage），减少重复登录
TURNSTILE_WAIT = 120                    # 等待 Turnstile token 上限（秒）
BROWSER_TOTAL_TIMEOUT = 420             # 整个浏览器流程上限（秒），含弹窗就绪等待
XVFB_DISPLAY = ":99"                    # 容器内有头模式使用的虚拟显示

# 反自动化检测脚本：Cloudflare Turnstile 会检查 webdriver/headless 指纹
STEALTH_JS = r"""
// === 最小化隐身脚本 ===
// 原则：只掩盖自动化标记，不再伪造任何"与真实环境矛盾"的属性。
// 之前伪造 plugins(整数数组)/platform(Win32 vs Linux UA)/connection/outerWidth，
// 会让 Cloudflare 挑战判定指纹自相矛盾，直接 401 且永远不发 token。
(function() {
    // 只对主文档生效：Turnstile 的 cross-origin iframe 里不能改动环境
    if (window.top !== window.self) return;
    // 1. navigator.webdriver — 唯一必要的自动化标记掩盖
    try {
        delete navigator.webdriver;
    } catch(e) {}
    try {
        Object.defineProperty(navigator, 'webdriver', {
            get: () => undefined,
            configurable: true,
        });
    } catch(e) {}
    // 2. Playwright 注入的全局变量
    try {
        delete window.__playwright_evaluation_script__;
    } catch(e) {}
    try {
        delete window.__playwright__binding__;
    } catch(e) {}
    // 3. Document 上的 CDP 痕迹
    try {
        if (window.document && !window.document.$cdp) {
            Object.defineProperty(window.document, '$cdp', {
                get: () => undefined,
                configurable: true,
            });
        }
    } catch(e) {}
})();
"""

# 定位 Turnstile 实际可点击坐标（移植自 eooce/Auto-Renew-Bothosting 的 TS_COORDS_JS）
# 返回值 {cx, cy} 为视口坐标，可直接用于 page.mouse.click 或换算为屏幕坐标后 xdotool 点击
TURNSTILE_COORDS_JS = """
() => {
    function findWidget(root) {
        var els = root.querySelectorAll(
            'iframe[src*="challenges.cloudflare.com"], .cf-turnstile, [id*="cf-chl"], [class*="turnstile"]');
        for (var i = 0; i < els.length; i++) {
            var r = els[i].getBoundingClientRect();
            if (r.width > 50 && r.height > 20) return els[i];
        }
        var all = root.querySelectorAll('*');
        for (var j = 0; j < all.length; j++) {
            if (all[j].shadowRoot) {
                var f = findWidget(all[j].shadowRoot);
                if (f) return f;
            }
        }
        return null;
    }
    function boxFromTokenInput() {
        var el = document.querySelector('input[name="cf-turnstile-response"]');
        var cur = el ? el.parentElement : null;
        for (var k = 0; k < 8 && cur; k++) {
            var r = cur.getBoundingClientRect();
            if (r.width > 100 && r.width < 600 && r.height > 30 && r.height < 160) return cur;
            cur = cur.parentElement;
        }
        return null;
    }
    var hit = findWidget(document) || boxFromTokenInput();
    if (!hit) return null;
    var hr = hit.getBoundingClientRect();
    return {cx: Math.round(hr.x + 30), cy: Math.round(hr.y + hr.height / 2)};
}
"""

# ---------------------- 以下逻辑对齐 eooce/Auto-Renew-Bothosting 最新实现 ----------------------
# 拦截广告/统计域名：减少外链连接占用，避免拖慢 Turnstile 等关键资源
TRACKER_URL_RE = re.compile(
    r"(analytics\.google\.com|google-analytics\.com|googletagmanager\.com|"
    r"googlesyndication\.com|googleadservices\.com|doubleclick\.net|adservice\.google\.com)"
)

# 通用弹窗查找（登录页无弹窗时返回 null；续期弹窗按文本/样式识别）
DIALOG_HELPERS_JS = """
function __shown(el) {
    if (!el) return false;
    var r = el.getBoundingClientRect();
    if (r.width < 8 && r.height < 8) return false;
    var st = window.getComputedStyle(el);
    if (!st) return false;
    return st.display !== 'none' && st.visibility !== 'hidden' && st.opacity !== '0';
}
function __findDialog() {
    var list = document.querySelectorAll('[role="dialog"], dialog[open], .modal.show, .modal.in');
    var first = null;
    for (var i = 0; i < list.length; i++) {
        if (!__shown(list[i])) continue;
        if (/renew/i.test(list[i].innerText || '')) return list[i];
        if (!first) first = list[i];
    }
    if (first) return first;
    var all = document.querySelectorAll('div');
    var best = null;
    for (var j = 0; j < all.length; j++) {
        var st = window.getComputedStyle(all[j]);
        if (!st) continue;
        if (st.position !== 'fixed' || parseInt(st.zIndex || '0', 10) <= 100) continue;
        var r = all[j].getBoundingClientRect();
        if (r.width < 250 || r.height < 150 || !__shown(all[j])) continue;
        if (/renew/i.test(all[j].innerText || '')) return all[j];
        if (!best) best = all[j];
    }
    return best;
}
"""

# Turnstile token：优先读取当前可见弹窗内的隐藏域
TURNSTILE_TOKEN_BODY_JS = DIALOG_HELPERS_JS + """
function __bestToken() {
    var best = '';
    var els = document.querySelectorAll('input[name="cf-turnstile-response"]');
    for (var i = 0; i < els.length; i++) {
        var v = els[i].value || '';
        if (v.length > best.length) best = v;
    }
    return best;
}
var tok = __bestToken();
if (tok) return tok;
try {
    if (window.turnstile && window.turnstile.getResponse) {
        var t = window.turnstile.getResponse();
        if (t) return t;
    }
} catch (e) {}
var dlg = __findDialog();
var el = dlg ? dlg.querySelector('input[name="cf-turnstile-response"]') : null;
if (el && el.value) return el.value;
return '';
"""

TURNSTILE_EXISTS_BODY_JS = DIALOG_HELPERS_JS + """
function __hasTs(root) {
    if (!root) return false;
    return root.querySelector(
        'input[name="cf-turnstile-response"], iframe[src*="challenges.cloudflare.com"], .cf-turnstile'
    ) !== null;
}
var dlg = __findDialog();
if (dlg && __hasTs(dlg)) return true;
return __hasTs(document);
"""

# 定位 Turnstile 复选框（带滚动入视口 + 弹窗作用域），返回视口坐标
TS_COORDS_DIALOG_JS = DIALOG_HELPERS_JS + """
function findWidget(root) {
    if (!root) return null;
    var els = root.querySelectorAll(
        'iframe[src*="challenges.cloudflare.com"], .cf-turnstile, [id*="cf-chl"]');
    for (var i = 0; i < els.length; i++) {
        var r = els[i].getBoundingClientRect();
        if (r.width > 50 && r.height > 20) return els[i];
    }
    var all = root.querySelectorAll('*');
    for (var j = 0; j < all.length; j++) {
        if (all[j].shadowRoot) {
            var f = findWidget(all[j].shadowRoot);
            if (f) return f;
        }
    }
    return null;
}
function boxFromTokenInput(root) {
    if (!root) return null;
    var el = root.querySelector('input[name="cf-turnstile-response"]');
    var cur = el ? el.parentElement : null;
    for (var k = 0; k < 6 && cur; k++) {
        var r = cur.getBoundingClientRect();
        if (r.width > 100 && r.width < 600 && r.height > 30 && r.height < 140) return cur;
        cur = cur.parentElement;
    }
    return null;
}
var dlg = __findDialog();
var hit = findWidget(dlg) || boxFromTokenInput(dlg);
if (!hit) hit = findWidget(document) || boxFromTokenInput(document);
if (!hit) return null;
var hr = hit.getBoundingClientRect();
if (hr.y < 0 || hr.y + hr.height > window.innerHeight) {
    try { hit.scrollIntoView({block: "center"}); } catch (e) {}
    hr = hit.getBoundingClientRect();
}
return {cx: Math.round(hr.x + 30), cy: Math.round(hr.y + hr.height / 2)};
"""

# 现场状态快照（对齐参考项目 TURNSTILE_STATE_JS）
TURNSTILE_STATE_JS = """
() => {
    function findWidget(root) {
        var els = root.querySelectorAll(
            'iframe[src*="challenges.cloudflare.com"], .cf-turnstile, [id*="cf-chl"]');
        for (var i = 0; i < els.length; i++) {
            var r = els[i].getBoundingClientRect();
            if (r.width > 50 && r.height > 20) return els[i];
        }
        var all = root.querySelectorAll('*');
        for (var j = 0; j < all.length; j++) {
            if (all[j].shadowRoot) {
                var f = findWidget(all[j].shadowRoot);
                if (f) return f;
            }
        }
        return null;
    }
    var w = findWidget(document);
    var ifr = null;
    if (w && w.tagName === 'IFRAME') {
        var wr = w.getBoundingClientRect();
        ifr = {x: Math.round(wr.x), y: Math.round(wr.y), w: Math.round(wr.width), h: Math.round(wr.height)};
    }
    var inp = document.querySelector('input[name="cf-turnstile-response"]');
    var tok = '';
    try { if (window.turnstile && window.turnstile.getResponse) tok = window.turnstile.getResponse() || ''; } catch (e) {}
    if (!tok && inp) tok = inp.value || '';
    var wrapRect = null;
    if (inp && inp.parentElement) {
        var rr = inp.parentElement.getBoundingClientRect();
        wrapRect = {x: Math.round(rr.x), y: Math.round(rr.y), w: Math.round(rr.width), h: Math.round(rr.height)};
    }
    var env = {};
    try {
        env.tz = Intl.DateTimeFormat().resolvedOptions().timeZone;
        env.wd = navigator.webdriver;
        env.lang = navigator.language;
        env.focus = document.hasFocus();
        env.vis = document.visibilityState;
        env.plat = navigator.platform;
        env.uad = (navigator.userAgentData && navigator.userAgentData.platform) || '';
        env.ua = (navigator.userAgent || '').slice(0, 110);
        env.brands = navigator.userAgentData && navigator.userAgentData.brands
            ? navigator.userAgentData.brands.map(function (b) { return b.brand; }).join('|') : '';
    } catch (e) {}
    var inps = [];
    var allInputs = document.querySelectorAll('input[name="cf-turnstile-response"]');
    for (var k = 0; k < allInputs.length; k++) inps.push((allInputs[k].value || '').length);
    var widgetCount = document.querySelectorAll('.cf-turnstile, [data-sitekey]').length;
    return {iframe: ifr, present: !!inp, wrapRect: wrapRect,
            token: tok.length, ts: typeof window.turnstile, env: env,
            inps: inps, widgets: widgetCount,
            win: [window.screenX, window.screenY, window.outerHeight, window.innerHeight]};
}
"""

# 广告插页检测/关闭（google_vignette）
AD_VIGNETTE_FIND_JS = """
function findCloseBtn() {
    var best = null, bestArea = 1e12;
    var els = document.querySelectorAll('div, span, button, a, [role="button"]');
    for (var i = 0; i < els.length; i++) {
        var e = els[i];
        if ((e.textContent || '').trim() === 'Close') {
            var r = e.getBoundingClientRect();
            if (r.width > 0 && r.height > 0 && r.top < 120) {
                var area = r.width * r.height;
                if (area < bestArea) { bestArea = area; best = e; }
            }
        }
    }
    return best;
}
"""
AD_VIGNETTE_DETECT_BODY_JS = AD_VIGNETTE_FIND_JS + """
var href = location.href || '';
if (href.indexOf('google_vignette') >= 0) return true;
return findCloseBtn() !== null;
"""
AD_VIGNETTE_CLOSE_BODY_JS = AD_VIGNETTE_FIND_JS + """
var btn = findCloseBtn();
if (btn) { btn.click(); return true; }
return false;
"""

# 预下载的 Turnstile api.js 缓存
_TS_API_CACHE = ""

# GitHub Actions 备用方案
GITHUB_API = "https://api.github.com"
RENEW_WINDOW_HOURS = 24                 # 到期前多久内允许续期

# 续期方式
RENEW_MODE_BOTH = "plugin_then_action"  # 先插件浏览器续期，失败再转 Action
RENEW_MODE_ACTION = "action_only"       # 直接触发 GitHub Action，不走插件浏览器
RENEW_MODE_PLUGIN = "plugin_only"       # 仅插件浏览器续期，失败不转 Action

# 通知策略
NOTIFY_ALWAYS = "always"     # 每次执行都通知
NOTIFY_FAILURE = "failure"   # 仅失败/异常时通知
NOTIFY_OFF = "off"           # 关闭通知

# 登录方式优先级
LOGIN_PRIORITY_PASSWORD = "password"  # 账号密码优先（默认）
LOGIN_PRIORITY_DISCORD = "discord"    # Discord Token 优先
# 手动续期提醒默认值
DEFAULT_REMIND_CRON = "0 */6 * * *"   # 每 6 小时检查一次
DEFAULT_REMIND_HOURS = 24             # 到期前多少小时内开始提醒


class BotHostingRenew(_PluginBase):
    # 插件名称
    plugin_name = "Bot-Hosting自动续期"
    # 插件描述
    plugin_desc = "Bot-Hosting.net 免费套餐自动续期（4天一期）：可选先插件浏览器续期、失败转 Action / 直接走 Action / 仅插件续期；对齐 eooce 原项目模拟登录与 Turnstile 处理（预注入 api.js、CDP 穿透定位、xdotool 真实点击、25~30 秒点击节奏、广告插页处理）；登录方式优先级可选账号密码 / Discord Token；新增手动续期定时提醒：到期前可配置小时数内或已过期时按独立周期推送通知"
    # 插件图标
    plugin_icon = "https://bot-hosting.net/favicon.ico"
    # 插件版本
    plugin_version = "1.7.0"
    # 插件作者
    plugin_author = "Cxquang"
    # 作者主页
    author_url = "https://github.com/Cxquang"
    # 插件配置项ID前缀
    plugin_config_prefix = "bothostingrenew_"
    # 加载顺序
    plugin_order = 30
    # 可使用的用户级别
    auth_level = 1

    # 私有属性
    _enabled = False
    _session_token = ""
    _discord_token = ""
    _email = ""
    _cron = "0 8 * * *"
    _notify = NOTIFY_ALWAYS
    _renew_attempt = True
    _proxy = ""
    _password = ""
    _renew_mode = RENEW_MODE_BOTH
    _gh_token = ""
    _gh_repo = "Cxquang/Auto-Renew-Bothosting"
    _gh_workflow = "renew.yml"
    _gh_ref = "main"
    _onlyonce = False
    _use_seleniumbase = False
    _login_priority = LOGIN_PRIORITY_PASSWORD
    _browser_proxy = ""
    _manual_remind = True
    _manual_remind_cron = DEFAULT_REMIND_CRON
    _manual_remind_hours = DEFAULT_REMIND_HOURS
    _last_remind = None
    # 运行状态
    _last_result = None
    _xvfb_active = False

    def init_plugin(self, config: dict = None):
        if config:
            self._enabled = config.get("enabled") or False
            self._session_token = (config.get("session_token") or "").strip()
            self._discord_token = (config.get("discord_token") or "").strip()
            self._email = (config.get("email") or "").strip()
            self._cron = (config.get("cron") or "0 8 * * *").strip()
            self._notify = config.get("notify") or NOTIFY_ALWAYS
            self._renew_attempt = config.get("renew_attempt", True)
            self._proxy = (config.get("proxy") or "").strip()
            self._browser_proxy = (config.get("browser_proxy") or "").strip()
            self._password = (config.get("password") or "").strip()
            self._renew_mode = config.get("renew_mode") or RENEW_MODE_BOTH
            self._gh_token = (config.get("gh_token") or "").strip()
            self._gh_repo = (config.get("gh_repo") or "Cxquang/Auto-Renew-Bothosting").strip()
            self._gh_workflow = (config.get("gh_workflow") or "renew.yml").strip()
            self._gh_ref = (config.get("gh_ref") or "main").strip()
            self._onlyonce = config.get("onlyonce") or False
            self._use_seleniumbase = config.get("use_seleniumbase") or False
            self._login_priority = config.get("login_priority") or LOGIN_PRIORITY_PASSWORD
            self._manual_remind = config.get("manual_remind", True)
            self._manual_remind_cron = (config.get("manual_remind_cron") or DEFAULT_REMIND_CRON).strip()
            try:
                self._manual_remind_hours = max(1, int(float(config.get("manual_remind_hours", DEFAULT_REMIND_HOURS))))
            except (TypeError, ValueError):
                self._manual_remind_hours = DEFAULT_REMIND_HOURS
            # 立即执行一次：开启并保存后触发，执行完自动关闭
            if self._onlyonce:
                self._onlyonce = False
                self.__save_config(onlyonce=False)
                if self.get_state():
                    logger.info("Bot-Hosting 立即执行一次已触发，5 秒后台执行")
                    threading.Timer(5.0, self.run_once).start()
                else:
                    logger.warn("Bot-Hosting 立即执行一次：插件未启用或未配置 Token，跳过")

    def __save_config(self, onlyonce: bool = False):
        """回写当前配置（保持字段齐全，避免丢项）"""
        self.update_config({
            "enabled": self._enabled,
            "session_token": self._session_token,
            "discord_token": self._discord_token,
            "email": self._email,
            "cron": self._cron,
            "notify": self._notify,
            "renew_attempt": self._renew_attempt,
            "proxy": self._proxy,
            "browser_proxy": self._browser_proxy,
            "password": self._password,
            "renew_mode": self._renew_mode,
            "gh_token": self._gh_token,
            "gh_repo": self._gh_repo,
            "gh_workflow": self._gh_workflow,
            "gh_ref": self._gh_ref,
            "onlyonce": onlyonce,
            "use_seleniumbase": self._use_seleniumbase,
            "login_priority": self._login_priority,
            "manual_remind": self._manual_remind,
            "manual_remind_cron": self._manual_remind_cron,
            "manual_remind_hours": self._manual_remind_hours,
        })

    def get_state(self) -> bool:
        return self._enabled and bool((self._email and self._password)
                                      or self._session_token or self._discord_token)

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        return [{
            "cmd": "/bh_renew",
            "event": EventType.PluginAction,
            "desc": "Bot-Hosting 立即续期",
            "category": "",
            "data": {"action": "bothostingrenew"}
        }]

    def get_api(self) -> List[Dict[str, Any]]:
        return [{
            "path": "/run",
            "endpoint": self.api_run,
            "methods": ["GET", "POST"],
            "summary": "立即执行 Bot-Hosting 续期",
        }, {
            "path": "/status",
            "endpoint": self.api_status,
            "methods": ["GET"],
            "summary": "查询 Bot-Hosting 续期状态",
        }, {
            "path": "/remind",
            "endpoint": self.api_remind,
            "methods": ["GET", "POST"],
            "summary": "立即检查并推送 Bot-Hosting 手动续期提醒",
        }]

    def api_run(self, **kwargs) -> Dict[str, Any]:
        """API：立即执行"""
        self.run_once()
        return {"code": 0, "msg": "执行完成，详见消息通知或插件详情页"}

    def api_remind(self, **kwargs) -> Dict[str, Any]:
        """API：立即执行一次手动续期提醒检查"""
        result = self.run_manual_reminder()
        return {"code": 0, "msg": "已检查手动续期提醒", "data": result or {}}

    def api_status(self, **kwargs) -> Dict[str, Any]:
        """API：查询状态"""
        return {"code": 0, "msg": "ok", "data": self._last_result or {}}

    def get_service(self) -> List[dict]:
        """定时任务：自动续期 + 手动续期提醒（各自独立调度，互不影响）"""
        if not self._enabled:
            return []
        services: List[dict] = []
        if self._cron:
            try:
                trigger = CronTrigger.from_crontab(self._cron)
            except Exception as e:
                logger.error(f"Bot-Hosting cron 表达式错误: {self._cron} - {e}")
            else:
                services.append({
                    "id": "BotHostingRenew",
                    "name": "Bot-Hosting 自动续期",
                    "trigger": trigger,
                    "func": self.run_once,
                    "kwargs": {},
                })
        if self._manual_remind:
            try:
                remind_trigger = CronTrigger.from_crontab(self._manual_remind_cron)
            except Exception as e:
                logger.error(f"Bot-Hosting 提醒 cron 表达式错误: {self._manual_remind_cron} - {e}")
            else:
                services.append({
                    "id": "BotHostingRenewManualReminder",
                    "name": "Bot-Hosting 手动续期提醒",
                    "trigger": remind_trigger,
                    "func": self.run_manual_reminder,
                    "kwargs": {},
                })
        return services

    @eventmanager.register(EventType.PluginAction)
    def handle_command(self, event: Event):
        """远程命令触发"""
        if not event or not event.event_data:
            return
        if event.event_data.get("action") != "bothostingrenew":
            return
        if not self.get_state():
            self._notify_message("Bot-Hosting续期未执行", "插件未启用或未配置 Token", failure=True)
            return
        self.run_once()

    # ------------------------------------------------------------------
    # 核心流程
    # ------------------------------------------------------------------

    def run_once(self):
        """执行一次：查状态 -> 按需续期 -> 通知"""
        if not self.get_state():
            return
        logger.info("Bot-Hosting 自动续期开始执行")
        try:
            result = self.__do_renew_flow()
            self._last_result = result
            self.save_data("last_result", result)
            self.__notify_result(result)
        except Exception as e:
            logger.error(f"Bot-Hosting 续期执行异常: {e}\n{traceback.format_exc()}")
            result = {
                "success": False,
                "title": "执行异常",
                "detail": str(e),
                "time": self.__now_str(),
            }
            self._last_result = result
            self.save_data("last_result", result)
            self.__notify_result(result)
        logger.info("Bot-Hosting 自动续期执行完毕")

    # ------------------------------------------------------------------
    # 手动续期提醒
    # ------------------------------------------------------------------

    def run_manual_reminder(self) -> Optional[dict]:
        """定时检查到期时间，临期 / 已过期 / 无法查询时推送手动续期提醒

        独立于自动续期任务与「通知策略」，只受「手动续期定时提醒」开关控制。
        每次检查（按提醒 Cron）在提醒窗口内都会推送一条，续期成功后到期时间延后会自动停止。
        """
        if not self._enabled or not self._manual_remind or not self.get_state():
            return None
        try:
            status, login_note = self.__reminder_query_status()
            now = datetime.now(CN_TZ)
            expiry_raw = status.get("expiry")
            exp_dt = self.__parse_time(expiry_raw) if expiry_raw else None
            result = {
                "state": "",
                "notified": False,
                "title": "",
                "detail": "",
                "expiry": expiry_raw or "",
                "time": self.__now_str(),
                "login_note": login_note,
            }
            if status.get("need_relogin") or (status.get("error") and not exp_dt):
                result["state"] = "error"
                result["title"] = "无法确认到期时间，请手动查看账单页"
                result["detail"] = status.get("error") or "登录状态已失效，账单页需要重新登录"
            elif not exp_dt:
                result["state"] = "error"
                result["title"] = "无法确认到期时间，请手动查看账单页"
                result["detail"] = "账单页没有返回可识别的到期时间"

            if result["state"] == "error":
                # 查询异常（网络/登录失效）时每天最多提醒一次，避免每轮检查都刷屏
                previous = self.get_data("last_remind") or {}
                same_day_error = (previous.get("state") == "error"
                                  and previous.get("notified")
                                  and str(previous.get("time") or "")[:10] == result["time"][:10])
                if not same_day_error:
                    result["notified"] = True
                    self.__send_manual_reminder(result["title"], result["detail"], None, login_note)
            else:
                remain_hours = (exp_dt - now).total_seconds() / 3600
                if remain_hours > self._manual_remind_hours:
                    result["state"] = "waiting"
                    result["title"] = "尚未到提醒时间"
                    result["detail"] = (f"距离到期还剩 {self.__fmt_remain(remain_hours)}，"
                                        f"到期前 {self._manual_remind_hours} 小时内开始提醒")
                else:
                    if remain_hours > 0:
                        result["state"] = "expiring"
                        result["title"] = "即将到期，请手动续期"
                        result["detail"] = f"距离到期还剩 {self.__fmt_remain(remain_hours)}"
                    else:
                        result["state"] = "expired"
                        result["title"] = "订阅已过期，请尽快手动续期"
                        result["detail"] = f"已过期 {self.__fmt_remain(-remain_hours)}"
                    result["notified"] = True
                    self.__send_manual_reminder(result["title"], result["detail"], exp_dt, login_note)
            self._last_remind = result
            self.save_data("last_remind", result)
            logger.info(f"Bot-Hosting 手动续期提醒检查: {result['title']}；{result['detail']}；"
                        f"已推送={result['notified']}")
            return result
        except Exception as e:
            logger.error(f"Bot-Hosting 手动续期提醒检查异常: {e}\n{traceback.format_exc()}")
            return None

    def __reminder_query_status(self) -> Tuple[dict, str]:
        """提醒检查用：只读查询账单页状态；session_token 失效时尝试 Discord OAuth 换新"""
        login_note = ""
        if self._session_token:
            status = self.__query_status(self._session_token)
        else:
            status = {"need_relogin": True, "expiry": None, "opens_at": None,
                      "tier": None, "status": None,
                      "error": "未配置 session_token，无法查询账单页到期时间"}
        if status.get("need_relogin") and self._discord_token:
            logger.info("Bot-Hosting 提醒检查：session_token 失效，尝试 Discord OAuth 换新")
            new_token = self.__discord_login()
            if new_token:
                self._session_token = new_token
                self.__save_config()
                status = self.__query_status(new_token)
                login_note = "已通过 Discord 自动刷新登录状态"
            else:
                login_note = "Discord 自动登录也未成功，请更新 session_token 或 Discord Token"
        return status, login_note

    def __send_manual_reminder(self, title: str, detail: str = "",
                               exp_dt: Optional[datetime] = None,
                               login_note: str = ""):
        """推送手动续期提醒（独立文案，不受自动续期「通知策略」限制）"""
        lines = ["⚠️ Bot-Hosting 手动续期提醒", "", title]
        if self._email:
            lines.append(f"👤 账户: {self.__mask_email(self._email)}")
        if exp_dt is not None:
            lines.append(f"📅 到期时间: {self.__fmt_dt(exp_dt)}（北京时间）")
        if detail:
            lines.append("")
            lines.append(detail)
        lines.append("")
        lines.append(f"👉 请打开账单页手动续期：{BILLINGS_URL}")
        lines.append(f"🔔 检查周期: {self._manual_remind_cron}；到期前 {self._manual_remind_hours} 小时内"
                     "每次检查都会提醒，续期成功后自动停止。")
        if login_note:
            lines.append(login_note)
        lines.append(f"⏱️ 检查时间: {self.__now_str()}")
        self.post_message(
            mtype=NotificationType.Plugin,
            title="Bot-Hosting 手动续期提醒",
            text="\n".join(lines),
        )

    @staticmethod
    def __fmt_remain(hours: float) -> str:
        """把剩余小时数格式化为「X 天 X 小时 X 分钟」"""
        total_minutes = max(0, int(round(hours * 60)))
        days, total_minutes = divmod(total_minutes, 1440)
        h, m = divmod(total_minutes, 60)
        parts = []
        if days:
            parts.append(f"{days} 天")
        if h:
            parts.append(f"{h} 小时")
        if m or not parts:
            parts.append(f"{m} 分钟")
        return " ".join(parts)

    def __do_renew_flow(self) -> dict:
        """完整续期流程，返回结果 dict"""
        session_token = self._session_token
        use_password = bool(self._email and self._password)
        if use_password and session_token:
            login_method = "Session Token → 账号密码"
        elif use_password:
            login_method = "账号密码"
        else:
            login_method = "Session Token"

        # 1. 查询账单页状态（没有 session_token 时跳过，直接走浏览器登录）
        if session_token:
            status = self.__query_status(session_token)
        else:
            status = {"need_relogin": False, "expiry": None, "opens_at": None,
                      "tier": None, "status": None}
        if status.get("need_relogin"):
            order = ([LOGIN_PRIORITY_DISCORD, LOGIN_PRIORITY_PASSWORD]
                     if self._login_priority == LOGIN_PRIORITY_DISCORD
                     else [LOGIN_PRIORITY_PASSWORD, LOGIN_PRIORITY_DISCORD])
            methods = []
            for m in order:
                if m == LOGIN_PRIORITY_PASSWORD and self._email and self._password:
                    methods.append(m)
                if m == LOGIN_PRIORITY_DISCORD and self._discord_token:
                    methods.append(m)
            if not methods:
                return {
                    "success": False,
                    "title": "登录失败",
                    "detail": "session_token 已失效，且未配置账号密码或 Discord Token，无法自动恢复。\n"
                              "请重新从浏览器提取 session_token 并更新插件配置。",
                    "expiry": status.get("expiry") or "",
                    "time": self.__now_str(),
                }
            resolved = False
            last_err = ""
            for m in methods:
                if m == LOGIN_PRIORITY_PASSWORD:
                    # 账号密码交给浏览器重新登录（走参考项目同款登录流程）
                    logger.info("session_token 失效，改用账号密码登录")
                    status = {"need_relogin": False, "expiry": None, "opens_at": None,
                              "tier": None, "status": None}
                    login_method = "Session Token → 账号密码" if session_token else "账号密码"
                    resolved = True
                    break
                # Discord OAuth 纯 HTTP 换新（不经过登录页 Turnstile）
                logger.info("session_token 失效，尝试 Discord OAuth 登录换新")
                new_token = self.__discord_login()
                if not new_token:
                    last_err = ("Discord OAuth 自动登录失败，请检查 Discord Token 是否有效"
                                "（客户端退出登录会使令牌失效）")
                    continue
                self._session_token = new_token
                self.__save_config()
                # 清掉旧持久化登录态，避免其中的旧 session_token 覆盖刚换到的新 token
                try:
                    if os.path.exists(STORAGE_STATE_PATH):
                        os.remove(STORAGE_STATE_PATH)
                except Exception:
                    pass
                logger.info("Discord OAuth 登录成功，session_token 已自动更新")
                login_method = "Discord Token"
                status = self.__query_status(new_token)
                if status.get("need_relogin"):
                    last_err = "Discord OAuth 登录后仍无法访问账单页，账号可能被风控或封禁。"
                    continue
                resolved = True
                break
            if not resolved:
                return {
                    "success": False,
                    "title": "登录失败",
                    "detail": last_err or "所有登录方式均失败。",
                    "expiry": status.get("expiry") or "",
                    "time": self.__now_str(),
                }

        expiry = status.get("expiry") or "（未获取到）"
        opens_at = status.get("opens_at")

        # 网络/接口异常且未解析到任何页面数据时，直接报错，避免无意义地启动浏览器
        if status.get("error") and not status.get("expiry"):
            err = str(status.get("error"))
            if err.startswith("HTTP"):
                hint = "账单页返回异常状态码（多为站点路由改版或 Cloudflare 拦截），并非网络不通"
            else:
                hint = "容器无法访问 bot-hosting.net，请检查容器网络/DNS"
            return {
                "success": False,
                "title": "状态查询失败",
                "detail": f"{err}\n{hint}。\n账单页地址: {BILLINGS_URL}",
                "time": self.__now_str(),
            }

        # 2. 判断是否到了可续期时间：opens_at 优先，缺失时按「到期前 24 小时」判断
        now = datetime.now(CN_TZ)
        if opens_at:
            opens_dt = self.__parse_time(opens_at)
            if opens_dt and opens_dt > now:
                hours = (opens_dt - now).total_seconds() / 3600
                return {
                    "success": True,
                    "title": "无需续期（冷却中）",
                    "detail": f"距下次可续期还有 {hours:.1f} 小时（{self.__fmt_dt(opens_dt)}）",
                    "expiry": expiry,
                    "login_method": login_method,
                    "time": self.__now_str(),
                }
        else:
            exp_dt = self.__parse_time(status.get("expiry"))
            if exp_dt:
                remain_hours = (exp_dt - now).total_seconds() / 3600
                if remain_hours > RENEW_WINDOW_HOURS:
                    return {
                        "success": True,
                        "title": "无需续期（未到窗口）",
                        "detail": f"距到期还有 {remain_hours:.1f} 小时（{self.__fmt_dt(exp_dt)}），"
                                  f"到期前 {RENEW_WINDOW_HOURS} 小时内才会执行续期",
                        "expiry": expiry,
                        "login_method": login_method,
                        "time": self.__now_str(),
                    }

        # 3. 仅监控模式
        if not self._renew_attempt:
            return {
                "success": True,
                "title": "已到可续期时间（未开启自动续期）",
                "detail": "已开启仅监控模式，请手动续期或在插件配置中开启「自动续期」",
                "expiry": expiry,
                "login_method": login_method,
                "time": self.__now_str(),
            }

        old_expiry = status.get("expiry")

        # 4. 直接走 GitHub Actions（跳过插件浏览器续期）
        if self._renew_mode == RENEW_MODE_ACTION:
            if not (self._gh_token and self._gh_repo and self._gh_workflow):
                return {
                    "success": False,
                    "title": "GitHub Actions 未配置",
                    "detail": "续期方式已设为「直接走 GitHub Actions」，但未填写 Token / 仓库 / 工作流文件名。",
                    "expiry": expiry,
                    "login_method": login_method,
                    "time": self.__now_str(),
                }
            logger.info("续期方式为直接走 GitHub Actions，尝试触发")
            ok, gh_err = self.__dispatch_github_action()
            if ok:
                # 只触发不通知：结果统一由 Action 仓库推送，避免插件与 Action 各发一条
                return {
                    "success": True,
                    "silent": True,
                    "title": "已触发 GitHub Actions 续期",
                    "detail": "续期方式：直接走 GitHub Actions，结果由 Action 仓库推送通知。",
                    "expiry": expiry,
                    "login_method": login_method,
                    "time": self.__now_str(),
                }
            return {
                "success": False,
                "title": "GitHub Actions 触发失败",
                "detail": f"续期方式为直接走 Action，但触发失败：{gh_err}",
                "expiry": expiry,
                "login_method": login_method,
                "time": self.__now_str(),
            }

        # 5. 浏览器模拟续期（使用最新刷新后的 session_token）
        renew_res = self.__do_renew(self._session_token or session_token)
        if renew_res.get("ok"):
            browser_name = "SeleniumBase uc 模式" if self._use_seleniumbase else "Playwright"
            msg = renew_res.get("detail") or ""
            new_expiry = renew_res.get("expiry") or old_expiry

            if renew_res.get("confirmed") is None:
                # Playwright 流程未自带确认结果，交给统一核对
                ok, verify_msg, verified_expiry = self.__verify_renewal(old_expiry)
                msg = verify_msg
                new_expiry = verified_expiry or new_expiry
                confirmed = ok
            else:
                confirmed = bool(renew_res.get("confirmed"))

            # 未确认时补一次快速 HTTP 核对（不启动浏览器，避免又等几分钟）
            if not confirmed and self._session_token:
                try:
                    http_exp = self.__query_status(self._session_token).get("expiry")
                except Exception:
                    http_exp = None
                if http_exp:
                    old_dt = self.__parse_time(old_expiry) if old_expiry else None
                    new_dt = self.__parse_time(http_exp)
                    if old_dt and new_dt and new_dt > old_dt:
                        confirmed = True
                        new_expiry = http_exp
                        msg += f"\nHTTP 核对：到期时间已延后至 {http_exp}"
                    elif not old_dt and new_dt:
                        confirmed = True
                        new_expiry = http_exp
                        msg += f"\nHTTP 核对：当前到期时间 {http_exp}"
                    else:
                        new_expiry = new_expiry or http_exp

            if confirmed:
                return {
                    "success": True,
                    "title": "续期成功 +4 天",
                    "detail": f"续期方式：浏览器模拟点击（{browser_name}，{login_method}）\n{msg}",
                    "expiry": new_expiry or expiry,
                    "login_method": login_method,
                    "time": self.__now_str(),
                }

            # 已点击确认但读不到结果：转 GitHub Actions 复核，最终结果由 Action 通知
            return self.__pending_to_action(msg, new_expiry or expiry, login_method, browser_name)

        err = renew_res.get("error") or "未知错误"
        # 浏览器已明确告知「按钮不可用/冷却中」，属于正常状态，不触发 Action
        if "不可用" in err or "冷却" in err or "未找到可用的续期按钮" in err:
            return {
                "success": True,
                "title": "无需续期（冷却中）",
                "detail": err,
                "expiry": expiry,
                "login_method": login_method,
                "time": self.__now_str(),
            }

        diag = renew_res.get("diagnostics")
        diag_text = ""
        if isinstance(diag, dict):
            diag_text = ("\n现场诊断："
                         f"token长度={diag.get('tokenLen')}，"
                         f"响应输入框={diag.get('hasInput')}，"
                         f"Turnstile组件={diag.get('hasWidget')}，"
                         f"api.js可用={diag.get('hasApi')}，"
                         f"确认按钮禁用={diag.get('confirmDisabled')}，"
                         f"iframe={diag.get('iframes')}")
        logs_text = ""
        if renew_res.get("logs"):
            logs_text = "\n执行日志：" + "；".join(renew_res.get("logs")[-6:])

        # 6. 浏览器失败后转 GitHub Actions（仅「先插件后 Action」方式且有 Token）
        if self._renew_mode == RENEW_MODE_BOTH and self._gh_token:
            logger.info("浏览器续期失败，尝试触发 GitHub Actions（先插件后 Action 方式）")
            ok, gh_err = self.__dispatch_github_action()
            if ok:
                # 触发成功即结束：Action 仓库自身会推送续期结果通知，插件静默，
                # 保证用户只收到 Action 发出的那一条成功/失败结论
                return {
                    "success": True,
                    "silent": True,
                    "title": "已转 GitHub Actions 续期",
                    "detail": f"浏览器续期失败：{err}\n"
                              "已触发 GitHub Actions 执行续期，结果由 Action 仓库推送通知。",
                    "expiry": expiry,
                    "login_method": login_method,
                    "time": self.__now_str(),
                }
            err += f"\nGitHub Actions 触发失败：{gh_err}"

        return {
            "success": False,
            "title": "自动续期失败",
            "detail": f"失败原因：{err}{diag_text}{logs_text}\n"
                      "排查建议：\n"
                      "1. 确认容器可直连 bot-hosting.net 与 challenges.cloudflare.com（Turnstile 依赖后者，浏览器不走代理）\n"
                      "2. 容器内安装 xvfb 与 xdotool 后可启用有头模式点击，过验证更稳\n"
                      "3. 续期方式选择「先插件后续 Action」或「直接走 Action」并填写 Token，浏览器失败时由 Action 兜底（Action 调用走代理）\n"
                      "4. 仍失败时请手动登录续期一次。",
            "expiry": expiry,
            "login_method": login_method,
            "time": self.__now_str(),
        }

    def __pending_to_action(self, detail: str, expiry: str, login_method: str,
                            browser_name: str) -> dict:
        """浏览器已点击续期但无法确认结果

        统一交给 GitHub Actions 跑一次脚本复核：插件只发一条「续期已提交」提示后静默结束，
        最终成功/失败由 Action 自己推送，保证用户只会收到一个最终结论。
        """
        if self._renew_mode == RENEW_MODE_BOTH and self._gh_token:
            logger.info("浏览器已提交续期但未确认到账，转 GitHub Actions 复核")
            ok, gh_err = self.__dispatch_github_action()
            if ok:
                # 插件不推送任何中间态通知，最终成功/失败只由 Action 发一条
                return {
                    "success": True,
                    "silent": True,
                    "title": "已转 GitHub Actions 复核",
                    "detail": "浏览器已点击续期确认，结果由 Action 推送通知。",
                    "expiry": expiry,
                    "login_method": login_method,
                    "time": self.__now_str(),
                }
            return {
                "success": False,
                "title": "续期未确认，GitHub Actions 触发失败",
                "detail": (f"{detail}\n"
                           f"尝试转 GitHub Actions 复核失败：{gh_err}\n"
                           f"请打开账单页手动确认是否到账：{BILLINGS_URL}"),
                "expiry": expiry,
                "login_method": login_method,
                "time": self.__now_str(),
            }

        return {
            "success": False,
            "title": "自动续期失败（已提交但无法确认）",
            "detail": (f"续期方式：浏览器模拟点击（{browser_name}，{login_method}）\n"
                       f"{detail}\n"
                       "已点击确认按钮，但账单页未刷新出新的到期时间，无法确认到账。\n"
                       f"请手动核对：{BILLINGS_URL}\n"
                       "提示：把续期方式改为「先插件后续 Action」可由 Action 自动复核并推送最终结果。"),
            "expiry": expiry,
            "login_method": login_method,
            "time": self.__now_str(),
        }

    def __query_status(self, session_token: str) -> dict:
        """访问账单页解析订阅状态

        SSR 页面数据以序列化 JSON 嵌在 HTML 中，提取 freeRenewalDueAt / freeRenewalOpensAt
        等字段；同时回退到页面文本正则（Expires YYYY/MM/DD）。
        """
        result = {"need_relogin": False, "expiry": None, "opens_at": None, "tier": None, "status": None}
        if not session_token:
            result["need_relogin"] = True
            return result
        try:
            res = requests.get(
                BILLINGS_URL,
                headers={"User-Agent": USER_AGENT, "Accept": "text/html"},
                cookies={"session_token": session_token, "login": "true", "theme": "system"},
                timeout=30, allow_redirects=True,
            )
        except Exception as e:
            logger.error(f"Bot-Hosting 账单页访问失败: {e}")
            result["error"] = f"网络异常: {e}"
            return result

        final_url = res.url or BILLINGS_URL
        final_path = urlparse(final_url).path or ""
        # 站点路由会 308 跳转（/a/billings -> /dash/billings），未登录再 302 到 /login
        if final_url != BILLINGS_URL:
            logger.info(f"Bot-Hosting 账单页跳转: {BILLINGS_URL} -> {final_url}")
        if "/login" in final_path:
            # 未登录会跳转到 /login
            result["need_relogin"] = True
            return result
        if res.status_code != 200:
            result["error"] = f"HTTP {res.status_code}（最终地址 {final_url}）"
            return result

        html = res.text
        # SvelteKit 序列化数据字段（hydration JSON）
        result["expiry"] = self.__extract_json_str(html, "freeRenewalDueAt")
        result["opens_at"] = self.__extract_json_str(html, "freeRenewalOpensAt")
        result["tier"] = self.__extract_json_str(html, "accountTier")
        result["status"] = self.__extract_json_str(html, "status")
        # 回退：页面文本日期（多格式），仍失败则输出诊断片段
        if not result["expiry"]:
            result["expiry"] = self.__parse_expiry_fallback(html)
            if not result["expiry"]:
                logger.warn("[BotHosting] 账单页未解析到到期时间，输出诊断片段：")
                self.__log_expiry_diag(html)
        logger.info(f"Bot-Hosting 状态: tier={result['tier']} status={result['status']} "
                    f"到期={result['expiry']} 可续期={result['opens_at']}")
        return result

    @staticmethod
    def __extract_json_str(html: str, field: str) -> Optional[str]:
        """从 SSR HTML 的序列化数据中提取字符串/数字字段值

        页面序列化的键名可能不带引号（freeRenewalDueAt:"2026-10-28T00:07:50.507Z"），
        也可能带引号（"freeRenewalDueAt":"..."），这里兼容两种写法。
        """
        f = re.escape(field)
        m = re.search(rf'(?<![\w"\'])(["\']?){f}\1\s*:\s*["\']([^"\']+)["\']', html)
        if m:
            return m.group(2)
        # 时间戳形式（毫秒/秒）→ UTC+8 的 YYYY/MM/DD
        m = re.search(rf'(?<![\w"\'])(["\']?){f}\1\s*:\s*(\d{{10,13}})', html)
        if m:
            ts = int(m.group(2))
            if ts > 10_000_000_000:
                ts = int(ts / 1000)
            try:
                return time.strftime("%Y/%m/%d", time.gmtime(ts + 8 * 3600))
            except Exception:
                return None
        return None

    @staticmethod
    def __parse_expiry_fallback(html: str) -> Optional[str]:
        """JSON 字段缺失时，从页面文本回退解析到期时间（多种日期格式）"""
        m = re.search(r"Expires?\s*[:\-]?\s*(\d{4}[/-]\d{1,2}[/-]\d{1,2})", html, re.I)
        if m:
            return m.group(1).replace("-", "/")
        # 美式 MM/DD/YYYY（页面文本：Expires 10/28/2026）
        m = re.search(r"Expires?\s*[:\-]?\s*(\d{1,2}/\d{1,2}/\d{4})", html, re.I)
        if m:
            try:
                return datetime.strptime(m.group(1), "%m/%d/%Y").strftime("%Y/%m/%d")
            except ValueError:
                return None
        m = re.search(
            r"Expires?\s*[:\-]?\s*(\d{1,2}\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+\d{4})",
            html, re.I)
        if m:
            try:
                return time.strftime("%Y/%m/%d", time.strptime(m.group(1), "%d %b %Y"))
            except ValueError:
                return None
        return None

    @staticmethod
    def __log_expiry_diag(html: str):
        """到期时间解析失败时，记录页面候选片段用于定位结构变化"""
        try:
            for kw in ("freeRenewalDueAt", "freeRenewalOpensAt", "Expires", "Renew", "renew"):
                for m in list(re.finditer(re.escape(kw), html))[:3]:
                    s = max(0, m.start() - 100)
                    seg = html[s:m.end() + 160].replace("\n", " ").replace("\r", " ")
                    logger.info(f"[BotHosting][诊断] 关键词[{kw}]: ...{seg}...")
                    break
        except Exception:
            pass

    def __do_renew(self, session_token: str) -> dict:
        """浏览器续期入口

        MoviePilot 的 /run 接口运行在 asyncio 事件循环线程里，而浏览器
        同步 API 禁止在事件循环线程中使用，因此单独开线程执行再等结果。
        若开启 SeleniumBase 且已安装，优先使用其对 Cloudflare 更强的绕过能力。
        """
        outcome: Dict[str, Any] = {}

        def _worker():
            try:
                if self._use_seleniumbase:
                    sb_res = self.__sb_renew(session_token)
                    if sb_res.get("fallback"):
                        logger.info(f"[BotHosting] SeleniumBase 不可用/异常（{sb_res.get('error')}），回退到 Playwright")
                    else:
                        outcome.update(sb_res)
                        return
                outcome.update(self.__browser_renew(session_token))
            except Exception as e:
                logger.error(f"[BotHosting] 浏览器续期异常: {e}\n{traceback.format_exc()}")
                outcome.update({"ok": False, "error": f"浏览器续期异常: {e}"})

        t = threading.Thread(target=_worker, name="BotHostingRenew", daemon=True)
        t.start()
        t.join(timeout=BROWSER_TOTAL_TIMEOUT)
        if t.is_alive():
            return {"ok": False,
                    "error": f"浏览器续期超时（{BROWSER_TOTAL_TIMEOUT}s），"
                             "多半是容器网络无法访问 challenges.cloudflare.com，或被 Cloudflare 风控"}
        return outcome or {"ok": False, "error": "浏览器续期未返回结果"}

    # ---------------------- SeleniumBase 模式（对齐 eooce 参考实现） ----------------------

    @staticmethod
    def __shm_too_small() -> bool:
        """容器 /dev/shm 过小时（如默认 64MB），SeleniumBase 易卡死或崩溃"""
        try:
            st = os.statvfs("/dev/shm")
            return st.f_frsize * st.f_blocks < 128 * 1024 * 1024
        except Exception:
            return False

    def __sb_renew(self, session_token: str) -> dict:
        """使用 SeleniumBase (uc=True) 执行续期，对 Cloudflare 绕过能力更强。

        需要容器内提前安装：pip install seleniumbase，并执行 seleniumbase install chromedriver
        未安装时返回特定错误，外层自动回退到 Playwright。
        """
        try:
            from seleniumbase import SB
        except ImportError:
            return {"ok": False, "fallback": True,
                    "error": "未安装 seleniumbase（pip install seleniumbase）"}

        logs: List[str] = []

        def log(msg: str):
            logger.info(f"[BotHosting][SB] {msg}")
            logs.append(msg)

        if not (self._email and self._password):
            # 只有 session_token 时无法走账密登录，交给 Playwright 注入 Cookie
            return {"ok": False, "fallback": True,
                    "error": "SeleniumBase 模式需要邮箱+密码，当前未填写"}

        ts_token_js = """
        try { if (window.turnstile && window.turnstile.getResponse) {
                var t = window.turnstile.getResponse(); if (t) return t; } } catch (e) {}
        var el = document.querySelector('input[name="cf-turnstile-response"]');
        return el ? (el.value || '') : '';
        """
        ts_exists_js = """
        return document.querySelector(
            'input[name="cf-turnstile-response"], iframe[src*="challenges.cloudflare.com"], .cf-turnstile'
        ) !== null;
        """
        ts_coords_js = """
        function findWidget(root) {
            var els = root.querySelectorAll('iframe[src*="challenges.cloudflare.com"], .cf-turnstile, [id*="cf-chl"], [class*="turnstile"]');
            for (var i = 0; i < els.length; i++) {
                var r = els[i].getBoundingClientRect();
                if (r.width > 50 && r.height > 20) return els[i];
            }
            var all = root.querySelectorAll('*');
            for (var j = 0; j < all.length; j++) {
                if (all[j].shadowRoot) {
                    var f = findWidget(all[j].shadowRoot);
                    if (f) return f;
                }
            }
            return null;
        }
        function boxFromTokenInput() {
            var el = document.querySelector('input[name="cf-turnstile-response"]');
            var cur = el ? el.parentElement : null;
            for (var k = 0; k < 8 && cur; k++) {
                var r = cur.getBoundingClientRect();
                if (r.width > 100 && r.width < 600 && r.height > 30 && r.height < 160) return cur;
                cur = cur.parentElement;
            }
            return null;
        }
        var hit = findWidget(document) || boxFromTokenInput();
        if (!hit) return null;
        var hr = hit.getBoundingClientRect();
        return {cx: Math.round(hr.x + 30), cy: Math.round(hr.y + hr.height / 2)};
        """

        def sb_js(sb, script, default=None):
            try:
                r = sb.execute_script(script)
                return default if r is None else r
            except Exception:
                return default

        def sb_token(sb):
            r = sb_js(sb, ts_token_js, "")
            return r if isinstance(r, str) else ""

        def sb_click_turnstile(sb):
            # 1) xdotool 底层点击（需要对 Xvfb 上的窗口发真实 X11 事件）
            coords = sb_js(sb, ts_coords_js, None)
            if coords and shutil.which("xdotool"):
                try:
                    cx, cy = int(coords["cx"]), int(coords["cy"])
                    win = sb_js(
                        sb,
                        "return '' + (window.screenX || 0) + '|' + (window.screenY || 0)"
                        " + '|' + window.outerHeight + '|' + window.innerHeight;",
                        "",
                    )
                    parts = str(win).split("|")
                    sx = int(parts[0] or 0) if len(parts) > 0 else 0
                    sy = int(parts[1] or 0) if len(parts) > 1 else 0
                    oh = int(parts[2] or 900) if len(parts) > 2 else 900
                    ih = int(parts[3] or 900) if len(parts) > 3 else 900
                    ax, ay = cx + sx, cy + sy + (oh - ih)
                    env = {**os.environ, "DISPLAY": XVFB_DISPLAY}
                    for _cls in ("chrome", "chromium", "Chromium", "Chrome", "google-chrome"):
                        try:
                            r = subprocess.run(
                                ["xdotool", "search", "--onlyvisible", "--class", _cls],
                                env=env, capture_output=True, text=True, timeout=3)
                            wids = [w for w in (r.stdout or "").split() if w.strip()]
                            if wids:
                                subprocess.run(["xdotool", "windowactivate", "--sync", wids[0]],
                                               env=env, capture_output=True, timeout=3)
                                time.sleep(0.2)
                                break
                        except Exception:
                            continue
                    subprocess.run(["xdotool", "mousemove", "--sync", str(ax), str(ay)],
                                   env=env, capture_output=True, timeout=3)
                    time.sleep(0.15)
                    subprocess.run(["xdotool", "click", "1"], env=env, capture_output=True, timeout=3)
                    log(f"底层点击 Turnstile ({ax}, {ay})")
                    return True
                except Exception as e:
                    log(f"底层点击失败: {e}")
            # 2) SeleniumBase 自带 CAPTCHA 点击兜底
            try:
                sb.uc_gui_click_captcha()
                log("调用 sb.uc_gui_click_captcha 兜底")
                return True
            except Exception:
                pass
            try:
                if hasattr(sb, "cdp") and hasattr(sb.cdp, "solve_captcha"):
                    sb.cdp.solve_captcha()
                    log("调用 sb.cdp.solve_captcha 兜底")
                    return True
            except Exception as e:
                log(f"solve_captcha 失败: {e}")
            try:
                if hasattr(sb, "cdp") and hasattr(sb.cdp, "click_captcha"):
                    sb.cdp.click_captcha()
                    log("调用 sb.cdp.click_captcha 兜底")
                    return True
            except Exception as e:
                log(f"click_captcha 失败: {e}")
            return False

        def sb_wait_turnstile(sb, timeout: int = 120, first_wait: int = 8) -> bool:
            deadline = time.time() + timeout
            next_click = time.time() + first_wait
            clicks = 0
            while time.time() < deadline:
                if sb_token(sb):
                    return True
                if time.time() >= next_click:
                    clicks += 1
                    log(f"第 {clicks} 次点击 Turnstile...")
                    sb_click_turnstile(sb)
                    # 对齐参考项目：25 秒基础间隔 + 0~5 秒抖动，避免连点打断验证
                    next_click = time.time() + 25 + random.uniform(0, 5)
                time.sleep(2)
            return bool(sb_token(sb))

        def _norm_expiry(d: str) -> str:
            """把 2026/10/29 或 10/29/2026 统一成 2026/10/29"""
            parts = d.split("/")
            if len(parts) == 3 and len(parts[2]) == 4:
                return f"{parts[2]}/{int(parts[0]):02d}/{int(parts[1]):02d}"
            return d

        def sb_extract_expiry(text: str):
            m = re.search(r"[Ee]xpires\s*[:\-]?\s*(\d{4}/\d{1,2}/\d{1,2}|\d{1,2}/\d{1,2}/\d{4})", text)
            if m:
                return _norm_expiry(m.group(1))
            m = re.search(r"(?:freeRenewalDueAt|expiry|expires)\D{0,20}(\d{4}-\d{2}-\d{2}T[\d:.]+Z)", text, re.I)
            if m:
                return m.group(1)
            return None

        def sb_save_session(sb):
            """把登录后拿到的 session_token 写回配置，后续 HTTP 查询可直接复用"""
            try:
                for c in sb.get_cookies():
                    if (c.get("name") or "") == "session_token" and c.get("value"):
                        if c["value"] != self._session_token:
                            self._session_token = c["value"]
                            self.__save_config()
                            log("session_token 已自动更新（后续 HTTP 查询可直接使用）")
                        return
            except Exception as e:
                logger.debug(f"[BotHosting][SB] 读取 cookie 失败: {e}")

        def sb_confirm_renew(sb, old_expiry_value: Optional[str]) -> tuple:
            """点击确认后反复刷新账单页，确认到期时间延后或出现续期冷却倒计时"""
            deadline = time.time() + 50
            last_expiry = None
            last_cooldown = ""
            cd_pattern = re.compile(
                r"(?:Renew in|Renewal cooldown|Available in|Next renew in)\s*([0-9][0-9dhms:\s]{0,24})",
                re.I)
            while time.time() < deadline:
                sb.sleep(4)
                try:
                    sb.refresh()
                    sb.wait_for_ready_state_complete()
                    sb.sleep(2)
                except Exception:
                    pass
                try:
                    text = sb.get_page_source() or ""
                except Exception:
                    text = ""
                if not text:
                    continue
                parsed = sb_extract_expiry(text)
                if parsed:
                    last_expiry = parsed
                cd = cd_pattern.search(text)
                if cd:
                    last_cooldown = cd.group(1).strip()
                # 冷却倒计时出现 = 续期已生效（账单页会显示下次可续期时间）
                if last_cooldown:
                    return True, last_expiry, last_cooldown
                old_dt = self.__parse_time(old_expiry_value)
                new_dt = self.__parse_time(last_expiry)
                if old_dt and new_dt and new_dt > old_dt:
                    return True, last_expiry, last_cooldown
                if old_expiry_value and last_expiry and last_expiry != old_expiry_value:
                    return True, last_expiry, last_cooldown
            return False, last_expiry, last_cooldown

        xvfb_proc = None
        try:
            env_note = ""
            if os.name != "nt" and shutil.which("Xvfb"):
                xvfb_proc, display_env = self.__start_xvfb(log)
                if display_env:
                    os.environ["DISPLAY"] = display_env["DISPLAY"]
                    self._xvfb_active = True
                    env_note = f"（Xvfb {XVFB_DISPLAY}）"
                else:
                    log("Xvfb 不可用，SeleniumBase 将走无头模式")

            headless = not self._xvfb_active
            log(f"启动 SeleniumBase uc 模式{env_note}（headless={headless}）...")
            # --disable-dev-shm-usage：容器 /dev/shm 常仅 64MB，不加此参数 Chrome 渲染进程会卡死
            with SB(uc=True, headless=headless, locale_code="en-US",
                    chromium_arg="--disable-dev-shm-usage") as sb:
                # 对齐参考项目：升级到 CDP Mode，反检测更强
                try:
                    sb.activate_cdp_mode()
                    log("已激活 CDP Mode")
                except Exception as e:
                    log(f"CDP Mode 激活失败（继续 UC Mode）: {e}")
                try:
                    sb.driver.execute_cdp_cmd("Network.enable", {})
                    sb.driver.execute_cdp_cmd("Network.setBlockedURLs", {
                        "urls": ["*analytics.google.com*", "*google-analytics.com*",
                                 "*googletagmanager.com*", "*googlesyndication.com*",
                                 "*googleadservices.com*", "*doubleclick.net*",
                                 "*adservice.google.com*"]})
                    log("已拦截广告/统计域名")
                except Exception:
                    pass
                log(f"访问 {BASE_URL}/login")
                sb.open(f"{BASE_URL}/login")
                sb.wait_for_ready_state_complete()
                sb.sleep(5)
                try:
                    sb.click('button[type="submit"]')
                except Exception:
                    pass
                try:
                    sb.wait_for_element('input[type="email"]', timeout=35)
                except Exception:
                    log("35 秒内未出现邮箱输入框，继续尝试填写")
                sb.sleep(3)

                try:
                    if self._email:
                        sb.input('input[type="email"]', self._email)
                        sb.sleep(3)
                    if self._password:
                        sb.input('input[type="password"]', self._password)
                        sb.sleep(6)
                except Exception as e:
                    return {"ok": False, "error": f"SeleniumBase 填写登录表单失败: {e}", "logs": logs[-10:]}

                if sb_js(sb, ts_exists_js, False):
                    if not sb_wait_turnstile(sb):
                        log("登录页 Turnstile 未通过，本轮不提交")
                        return {"ok": False, "error": "登录页 Turnstile 未通过", "logs": logs[-10:]}
                else:
                    log("登录页未检测到 Turnstile 组件，直接提交")
                sb.sleep(random.uniform(1.0, 2.0))
                try:
                    sb.click('button[type="submit"]')
                except Exception:
                    pass
                log("提交登录")
                for _ in range(25):
                    sb.sleep(1)
                    try:
                        cur_url = sb.get_current_url() or ""
                    except Exception:
                        cur_url = ""
                    if "/login" not in cur_url or "error=" in cur_url:
                        break
                sb.sleep(1)

                cur_url = sb.get_current_url()
                log(f"登录后 URL: {cur_url}")
                if "/login" in cur_url:
                    return {"ok": False, "error": "SeleniumBase 登录后仍停留在登录页", "logs": logs[-10:]}

                sb.open(BILLINGS_URL)
                sb.wait_for_ready_state_complete()
                sb.sleep(3)

                try:
                    page_text = sb.get_page_source()
                except Exception:
                    page_text = ""
                current_expiry = sb_extract_expiry(page_text)
                if current_expiry:
                    log(f"当前到期日期: {current_expiry}")

                outer_selector = None
                countdown_text = None
                for selector in ('button:contains("Renew free plan")', 'button:contains("Renew")',
                                 'a:contains("Renew")', '[class*="renew"]', '[class*="Renew"]'):
                    try:
                        if sb.is_element_visible(selector):
                            text = sb.get_text(selector)
                            m = re.search(r"(?:Renew in|Renewal cooldown)\s+(\d{1,2}:\d{2}:\d{2})", text, re.I)
                            if m:
                                countdown_text = m.group(1)
                                log(f"续期冷却中: {text}")
                                break
                            elif "Renew" in text:
                                outer_selector = selector
                                log(f"续期按钮可用: {text}")
                                break
                    except Exception:
                        continue

                if countdown_text:
                    return {"ok": False, "expiry": current_expiry,
                            "error": f"无需续期（冷却中），倒计时: {countdown_text}", "logs": logs[-10:]}
                if not outer_selector:
                    return {"ok": False, "expiry": current_expiry,
                            "error": "未找到可用的续期按钮", "logs": logs[-10:]}

                sb.sleep(2)
                sb.click(outer_selector)
                log("点击外部续期按钮，等待弹窗...")
                sb.sleep(15)

                turnstile_passed = True
                if sb_js(sb, ts_exists_js, False):
                    turnstile_passed = sb_wait_turnstile(sb)
                    if not turnstile_passed:
                        sb_click_turnstile(sb)
                        sb.sleep(4)
                        turnstile_passed = sb_token(sb) != ""

                if not turnstile_passed:
                    return {"ok": False, "expiry": current_expiry,
                            "error": "弹窗 Turnstile 验证未通过（cf-turnstile-response 一直为空）",
                            "logs": logs[-10:]}

                sb.sleep(5)
                try:
                    sb.click('div[role="dialog"] button.btn-primary', timeout=8)
                    log("已点击弹窗确认按钮")
                except Exception:
                    try:
                        sb.click('#renew-dialog button.btn-primary', timeout=8)
                        log("已点击弹窗确认按钮（#renew-dialog）")
                    except Exception as e:
                        return {"ok": False, "expiry": current_expiry,
                                "error": f"点击弹窗确认按钮失败: {e}", "logs": logs[-10:]}

                sb.sleep(4)
                sb_save_session(sb)

                confirmed, final_expiry, cooldown = sb_confirm_renew(sb, current_expiry)
                if confirmed:
                    if final_expiry and current_expiry and final_expiry != current_expiry:
                        detail = f"到期时间：{current_expiry} → {final_expiry}"
                    else:
                        detail = f"当前到期时间：{final_expiry or current_expiry}"
                    if cooldown:
                        detail += f"\n续期冷却倒计时：{cooldown}"
                    log(f"续期已确认（{detail.replace(chr(10), '；')}）")
                    return {"ok": True, "confirmed": True,
                            "expiry": final_expiry or current_expiry,
                            "cooldown": cooldown, "detail": detail,
                            "logs": logs[-10:]}

                log("已点击确认按钮，但账单页刷新后仍未读到新的到期时间")
                return {"ok": True, "confirmed": False,
                        "expiry": final_expiry or current_expiry,
                        "cooldown": cooldown,
                        "detail": "已在浏览器中点击弹窗「续期」确认按钮并提交，但账单页刷新后仍未读到新的到期时间。",
                        "logs": logs[-10:]}

        except Exception as e:
            logger.error(f"[BotHosting][SB] 续期异常: {e}\n{traceback.format_exc()}")
            return {"ok": False, "fallback": True, "error": f"SeleniumBase 续期异常: {e}", "logs": logs[-10:]}
        finally:
            self._xvfb_active = False
            self.__stop_xvfb(xvfb_proc)


    def __browser_renew(self, session_token: str) -> dict:
        """Playwright 模拟真人：打开账单页 -> 点续期 -> 过 Turnstile -> 点确认"""
        self.__prepare_browser_env()
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            return {"ok": False,
                    "error": "未安装 playwright 库，请在容器内执行：pip install playwright"}

        logs: List[str] = []

        def log(msg: str):
            logger.info(f"[BotHosting] {msg}")
            logs.append(msg)

        if self._proxy:
            log("浏览器直连访问 bot-hosting（家用网络干净时不走代理），代理仅用于 GitHub API")

        browser = None
        xvfb_proc = None
        try:
            with sync_playwright() as p:
                browser, xvfb_proc = self.__launch_chromium(p, "", log)

                # 使用浏览器原生 UA/客户端提示，不做跨平台伪造：
                # 之前把 Linux Chromium 的 UA 改成 Windows Chrome，而 navigator.userAgentData
                # 仍然是 Linux，Cloudflare 挑战会因指纹自相矛盾直接返回 401（/pat/ 接口），
                # 表现为"复选框勾上了但永远不发 token"。
                chromium_ver = browser.version  # 形如 "128.0.0.0"
                log(f"Chromium 版本: {chromium_ver}（使用浏览器原生 UA/CH，不做跨平台伪造）")

                ctx_kwargs: Dict[str, Any] = {
                    "locale": "en-US",
                    "timezone_id": "Asia/Shanghai",  # 与家宽出口地理位置一致，避免时区/IP 错配被风控
                    "viewport": {"width": 1366, "height": 768},
                    "screen": {"width": 1920, "height": 1080},
                    "ignore_https_errors": True,
                    "extra_http_headers": {
                        "Accept-Language": "en-US,en;q=0.9",
                    },
                    "permissions": ["notifications"],
                }
                # 浏览器代理：配了就把浏览器与 Turnstile 一起改出口（对齐参考项目）
                _bp_info = self.__parse_proxy(self._browser_proxy) if self._browser_proxy else None
                if _bp_info:
                    _pd: Dict[str, Any] = {"server": _bp_info["server"]}
                    if _bp_info["username"]:
                        _pd["username"] = _bp_info["username"]
                        _pd["password"] = _bp_info["password"]
                    ctx_kwargs["proxy"] = _pd
                    log(f"浏览器挂载代理: {self.__mask_proxy(_bp_info['url'])}"
                        f"（Turnstile 同走该出口）")
                    _geo = self.__detect_geo(_bp_info["url"], log)
                    if _geo.get("timezone"):
                        ctx_kwargs["timezone_id"] = _geo["timezone"]
                        log(f"浏览器时区对齐出口IP: {_geo['timezone']}"
                            f"（出口 IP {_geo.get('ip') or '未知'}，{_geo.get('country') or ''}）")
                elif self._browser_proxy:
                    log("浏览器代理格式无法识别，已忽略（支持 b2proxy 四种格式与 http://user:pass@host:port）")
                else:
                    log("浏览器直连（未配置浏览器代理）")
                context = None
                loaded_state = False
                if os.path.exists(STORAGE_STATE_PATH):
                    try:
                        context = browser.new_context(storage_state=STORAGE_STATE_PATH, **ctx_kwargs)
                        loaded_state = True
                        log(f"加载持久化登录态: {STORAGE_STATE_PATH}")
                    except Exception as e:
                        log(f"持久化登录态不可用（忽略）: {e}")
                        context = None
                if context is None:
                    context = browser.new_context(**ctx_kwargs)

                def save_state():
                    """把登录后的 Cookie/localStorage 落盘，下次优先复用，减少登录与风控触发"""
                    try:
                        context.storage_state(path=STORAGE_STATE_PATH)
                        log("已保存持久化登录态")
                    except Exception as e:
                        logger.debug(f"[BotHosting] 保存 storage_state 失败: {e}")

                # 去掉自动化特征（Cloudflare 会检测 webdriver/headless 指纹）
                context.add_init_script(STEALTH_JS)
                page = context.new_page()
                page.set_default_timeout(30000)
                # 记录 Cloudflare 挑战域名的失败请求，用于区分"网络被阻断"与"指纹被判定"
                self._ts_netfail: List[str] = []
                try:
                    def _on_reqfail(req):
                        u = req.url or ""
                        if "challenges.cloudflare.com" in u or "challenge-platform" in u:
                            self._ts_netfail.append(f"FAIL {req.failure} {u[:110]}")

                    def _on_resp(resp):
                        u = resp.url or ""
                        if (("challenges.cloudflare.com" in u or "challenge-platform" in u)
                                and resp.status >= 400):
                            self._ts_netfail.append(f"HTTP {resp.status} {u[:110]}")

                    page.on("requestfailed", _on_reqfail)
                    page.on("response", _on_resp)
                except Exception:
                    pass
                # 对齐参考项目：拦截广告/统计域名，减少外链占用、避免拖慢 Turnstile 资源
                try:
                    page.route(TRACKER_URL_RE, lambda route: route.abort())
                    log("已拦截广告/统计域名")
                except Exception as e:
                    logger.debug(f"[BotHosting] 注册拦截路由失败: {e}")
                log(f"Turnstile 资源连通性: {self.__check_turnstile_net()}")

                # 登录策略：session_token 优先（免登录页 Turnstile），被重定向到
                # /login 或没有 token 时才走账号密码登录（登录页也带 Turnstile）
                if session_token:
                    # 配置里的 token 是当前权威值（可能刚由 Discord OAuth/HTTP 刷新），优先生效
                    log("注入 session_token Cookie...")
                    context.add_cookies([
                        {"name": "session_token", "value": session_token, "url": f"{BASE_URL}/"},
                        {"name": "login", "value": "true", "url": f"{BASE_URL}/"},
                        {"name": "theme", "value": "system", "url": f"{BASE_URL}/"},
                    ])
                elif loaded_state:
                    # 配置无 token 时，从持久化登录态同步回配置供后续 HTTP 查询使用
                    try:
                        for c in context.cookies():
                            value = c.get("value")
                            if c.get("name") == "session_token" and value:
                                self._session_token = value
                                self.__save_config()
                                log("已从持久化登录态同步 session_token")
                                break
                    except Exception:
                        pass
                if not self.__goto_billings(page, log):
                    if self._email and self._password:
                        log("token 失效或缺失，改用账号密码登录...")
                        ok_login = False
                        for login_attempt in (1, 2):
                            try:
                                ok_login = self.__login_with_password(page, log)
                            except Exception as e:
                                log(f"账号密码登录异常（第 {login_attempt} 次）: {e}")
                            if ok_login:
                                break
                            if login_attempt == 1:
                                log("登录失败，重新打开登录页再试一次...")
                                page.wait_for_timeout(random.randint(3000, 5000))
                        if ok_login:
                            # 同步登录后最新的 session_token，供后续查询与核对使用
                            try:
                                for c in context.cookies():
                                    value = c.get("value")
                                    if c.get("name") == "session_token" and value \
                                            and value != self._session_token:
                                        self._session_token = value
                                        self.__save_config()
                                        log("已同步新的 session_token")
                                        break
                            except Exception:
                                pass
                            if not self.__goto_billings(page, log):
                                return {"ok": False, "need_relogin": True,
                                        "error": "账号密码登录后仍无法进入账单页"}
                            save_state()
                        else:
                            return {"ok": False, "need_relogin": True,
                                    "error": "账号密码登录失败（登录页 Turnstile 未通过或账号密码错误）",
                                    "logs": logs[-10:]}
                    else:
                        return {"ok": False, "need_relogin": True,
                                "error": "session_token 已失效，且未配置账号密码，无法登录",
                                "logs": logs[-10:]}

                renew_btn = self.__find_renew_button(page)
                if renew_btn is None:
                    return {"ok": False,
                            "error": "账单页未找到可用的续期按钮（可能尚未到可续期时间，或页面结构变化）"}
                try:
                    if not renew_btn.is_enabled():
                        cd = self.__read_button_cooldown(page)
                        msg = "续期按钮当前不可用（尚未到可续期时间/冷却中）"
                        if cd:
                            msg += f"，按钮提示：{cd}"
                            log(f"续期按钮冷却提示: {cd}")
                        return {"ok": False, "error": msg}
                except Exception:
                    pass
                log("找到续期按钮，点击打开弹窗...")
                renew_btn.click()
                try:
                    self.__handle_renew_prompts(page, log)
                except Exception as e:
                    log(f"处理续期弹窗前置提示异常（忽略）: {e}")

                try:
                    page.wait_for_selector(DIALOG_SELECTOR, state="visible", timeout=15000)
                except Exception:
                    return {"ok": False, "error": "点击续期后弹窗未出现",
                            "diagnostics": self.__turnstile_snapshot(page)}
                log("续期弹窗已出现，等待弹窗内容就绪（Turnstile 组件 / 按钮）...")

                def dialog_state() -> dict:
                    """弹窗内的 Turnstile 与确认按钮状态快照"""
                    try:
                        return page.evaluate("""() => {
                            const dlg = document.querySelector('#renew-dialog');
                            const btn = document.querySelector('#renew-dialog button.btn-primary');
                            const iframe = document.querySelector('iframe[src*="challenges.cloudflare.com"]');
                            const cf = document.querySelector('.cf-turnstile, [class*="cf-turnstile"], [data-sitekey]');
                            const resp = document.querySelector('input[name="cf-turnstile-response"]');
                            return {
                                hasDialog: !!dlg,
                                hasIframe: !!iframe,
                                hasCfEl: !!cf,
                                hasRespInput: !!resp,
                                btnFound: !!btn,
                                btnDisabled: btn ? !!btn.disabled : null,
                                api: !!window.turnstile,
                                htmlLen: dlg ? dlg.outerHTML.length : 0,
                            };
                        }""")
                    except Exception as e:
                        return {"err": str(e)}

                # 关键（对齐 eooce）：弹窗打开后先 sleep(15) 再处理。Svelte 弹窗里的
                # Turnstile 是异步渲染的，弹出瞬间查 DOM 一定什么都没有；之前直接在
                # T+0 判定"无 Turnstile"就跳过，随后点到的永远是还 disabled 的按钮。
                # 现在改成轮询：组件出现 → 走验证；按钮已 enabled → 无需验证直接提交。
                confirm = page.locator(DIALOG_CONFIRM_SELECTOR).first
                need_turnstile = False
                button_ready = False
                state: Dict[str, Any] = {}
                deadline = time.time() + 35
                while time.time() < deadline:
                    state = dialog_state()
                    if state.get("hasIframe") or state.get("hasCfEl") or state.get("hasRespInput"):
                        need_turnstile = True
                        break
                    try:
                        if confirm.is_enabled():
                            button_ready = True
                            break
                    except Exception:
                        pass
                    page.wait_for_timeout(500)
                log(f"弹窗就绪诊断: {state}")

                token = ""
                if need_turnstile:
                    log("检测到 Turnstile 组件，开始处理验证...")
                    token = self.__wait_turnstile(page, log)
                    if not token:
                        snap = self.__turnstile_snapshot(page)
                        return {"ok": False,
                                "error": "Turnstile 验证未通过（cf-turnstile-response 一直为空）",
                                "diagnostics": snap,
                                "logs": logs[-10:]}
                    log(f"Turnstile 已通过（token 长度 {len(token)}）")
                elif button_ready:
                    log("弹窗内无 Turnstile 组件，按钮已可用，直接提交")
                else:
                    log("35 秒内未出现 Turnstile 且按钮仍 disabled，尝试兜底点击")

                # eooce 在处理完 Turnstile 后会先 sleep(5)，让 SPA 内部状态同步完
                # 再点确认按钮；过早点击会落在尚未 enable 的按钮上。
                page.wait_for_timeout(5000)
                try:
                    log(f"点击前按钮状态: enabled={confirm.is_enabled()}")
                except Exception:
                    pass

                api_ok = True
                api_msg = ""

                # 诊断：按钮 disabled 状态 + 可能原因（前面还有多少个 disabled 按钮、表单是否不完整）
                try:
                    btn_diag = page.evaluate("""(sel) => {
                        const btn = document.querySelector(sel);
                        if (!btn) return { found: false };
                        // 弹窗里所有 input/select 的填写情况
                        const inputs = Array.from(document.querySelectorAll('#renew-dialog input, #renew-dialog select'));
                        const empty = inputs.filter(i => !i.value && i.required);
                        return {
                            found: true,
                            disabled: btn.disabled,
                            innerText: (btn.innerText || btn.textContent || '').slice(0, 50),
                            title: btn.title || '',
                            requiredInputs: inputs.map(i => ({name: i.name || i.id, required: i.required, value: !!i.value, type: i.type || i.tagName})),
                            emptyRequired: empty.map(i => i.name || i.id),
                        };
                    }""", DIALOG_CONFIRM_SELECTOR)
                    log(f"续期按钮诊断: {btn_diag}")
                except Exception as e:
                    log(f"按钮诊断失败: {e}")

                # 按钮 click 兜底：Playwright 的 click() 会自动等待 visible + enabled
                # （等价 eooce 的 sb.click(..., timeout=8)）。只有正常点击失败（按钮一直
                # disabled）才进入兜底：先塞 cf-turnstile-response 试 enable，再 JS 强点。
                def click_confirm():
                    try:
                        confirm.click(timeout=8000)
                        log("按钮正常点击成功")
                        return "normal"
                    except Exception as e:
                        log(f"正常点击失败（{type(e).__name__}），开始 disabled 兜底")

                    # 兜底 1：弹窗里没 Turnstile 时，SPA 很可能在等 cf-turnstile-response
                    # 隐藏域有值才能 enable。手动塞一个占位值，看看 SPA 会不会自己 enable
                    try:
                        patched = page.evaluate("""() => {
                            // 1. 尝试找已有的隐藏域
                            let input = document.querySelector('input[name="cf-turnstile-response"]');
                            if (!input) {
                                // 2. 没有就造一个（有些 SPA 只放了 Turnstile sitekey，widget 被 Cloudflare 没出来）
                                input = document.createElement('input');
                                input.type = 'hidden';
                                input.name = 'cf-turnstile-response';
                                document.querySelector('#renew-dialog form')?.appendChild(input)
                                    || document.querySelector('#renew-dialog')?.appendChild(input);
                            }
                            if (!input) return {patched: false, reason: 'no-input'};
                            if (input.value) return {patched: false, reason: 'already-has-value', value: input.value.slice(0,10)};
                            // 塞一个占位值（真实 token 很长，随便给一个能让 SPA 过"非空"检查即可）
                            input.value = 'skipped_turnstile_patch_for_headless_automation';
                            input.dispatchEvent(new Event('input', {bubbles: true}));
                            input.dispatchEvent(new Event('change', {bubbles: true}));
                            return {patched: true, hasValue: !!input.value};
                        }""")
                        log(f"cf-turnstile-response 补丁: {patched}")
                    except Exception as e:
                        log(f"塞 cf-turnstile-response 异常: {e}")

                    # 补丁后再尝试正常点击（带短暂等待）
                    try:
                        confirm.click(timeout=3000)
                        log("补丁后按钮点击成功")
                        return "patched"
                    except Exception:
                        log("补丁后仍无法点击，改用 JS 强点（移除 disabled 再 click）")

                    # 兜底 2：JS 移除 disabled 属性 + 原生 DOM click()
                    # 只调一次 btn.click()：它会派发冒泡的 click 事件，不能再额外
                    # dispatchEvent，否则 SPA 监听器会被触发两次（重复提交续期）
                    try:
                        clicked = page.evaluate("""(sel) => {
                            const btn = document.querySelector(sel);
                            if (!btn) return {clicked: false, reason: 'not-found'};
                            let removed = false;
                            if (btn.disabled) {
                                btn.removeAttribute('disabled');
                                removed = true;
                            }
                            btn.click();
                            return {clicked: true, removed};
                        }""", DIALOG_CONFIRM_SELECTOR)
                        log(f"JS 强点结果: {clicked}")
                        return "js" if clicked.get("clicked") else None
                    except Exception as e:
                        log(f"JS 强点异常: {e}")
                        return None

                captured = False
                try:
                    with page.expect_response(
                            lambda r: "/api/billing/renew-free" in r.url
                                      and r.request.method == "POST",
                            timeout=60000) as resp_info:
                        ok = click_confirm()
                        if not ok:
                            raise Exception("续期按钮点击失败（三种方式都没成功）")
                        log(f"点击方式: {ok}")
                    resp = resp_info.value
                    captured = True
                    log(f"续期接口返回: HTTP {resp.status}")
                    try:
                        data = resp.json()
                    except Exception:
                        data = {}
                    err = data.get("error") if isinstance(data, dict) else None
                    if resp.status >= 400 or err:
                        api_ok = False
                        api_msg = str(err or f"HTTP {resp.status}")
                except Exception as e:
                    # 没抓到接口响应时用页面结果兜底
                    log(f"未捕获续期接口响应: {e}")

                if not api_ok:
                    return {"ok": False, "error": f"续期接口返回失败: {api_msg}",
                            "diagnostics": self.__turnstile_snapshot(page)}

                log("续期请求已提交，刷新账单页确认新到期时间...")
                page.wait_for_timeout(1500)
                try:
                    page.reload(wait_until="commit", timeout=45000)
                    try:
                        page.wait_for_load_state("domcontentloaded", timeout=20000)
                    except Exception:
                        pass
                    page.wait_for_timeout(1500)
                except Exception as e:
                    log(f"刷新账单页失败（忽略）: {e}")
                new_expiry = self.__read_expiry_from_page(page)
                log(f"续期后到期时间: {new_expiry or '未解析到'}")
                if not captured:
                    # 没抓到接口响应 = SPA 的点击处理器大概率直接 return（按钮一直 disabled）
                    return {"ok": False,
                            "error": "点击续期按钮后未捕获到 /api/billing/renew-free 请求"
                                     "（按钮长期 disabled，请求没有真正发出）",
                            "diagnostics": self.__turnstile_snapshot(page),
                            "logs": logs[-10:]}
                save_state()
                return {"ok": True, "expiry": new_expiry, "logs": logs[-10:]}
        except Exception as e:
            logger.error(f"[BotHosting] 浏览器流程失败: {e}\n{traceback.format_exc()}")
            return {"ok": False, "error": f"浏览器流程失败: {e}", "logs": logs[-10:]}
        finally:
            self._xvfb_active = False
            if browser:
                try:
                    browser.close()
                except Exception:
                    pass
            if xvfb_proc:
                try:
                    xvfb_proc.kill()
                except Exception:
                    pass

    # ---------------------- 浏览器启动 / 登录辅助 ----------------------

    def __launch_chromium(self, p, proxy: str, log) -> tuple:
        """启动 Chromium：优先有头模式（Xvfb 虚拟显示，过 Cloudflare 更稳），
        无 Xvfb 或启动失败时回退无头。返回 (browser, xvfb_proc)

        启动参数对齐 SeleniumBase UC 模式的反检测配置：
        - --disable-blink-features=AutomationControlled  隐藏 webdriver 标记
        - --exclude-switches=enable-automation           移除 "Chrome is being controlled" 提示
        - --useAutomationExtension=false                 禁用自动化扩展
        - --disable-infobars                             禁用信息栏
        """
        args = [
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--disable-blink-features=AutomationControlled",
            "--exclude-switches=enable-automation",
            "--useAutomationExtension=false",
            "--disable-infobars",
            "--disable-gpu",
            "--no-first-run",
            "--no-default-browser-check",
            "--lang=en-US",
        ]
        launch_kwargs: Dict[str, Any] = {"args": args}
        if proxy:
            launch_kwargs["proxy"] = {"server": proxy}
        # 优先用系统真实 Chrome（容器里通常是 /usr/local/bin/google-chrome）。
        # Playwright 的 channel 只认少数固定路径，找不到 /usr/local/bin 下的，
        # 所以直接按可执行文件启动；自带 Chromium 的 UA-CH brands 没有 Google Chrome，
        # 与 UA 里的 Chrome/xxx 不一致，Cloudflare 挑战会拒发 token。
        for _name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
            _exe = shutil.which(_name)
            if not _exe:
                continue
            launch_kwargs["executable_path"] = _exe
            try:
                _ver = subprocess.run([_exe, "--version"], capture_output=True,
                                      text=True, timeout=10).stdout.strip()
            except Exception:
                _ver = ""
            log(f"使用系统真实浏览器: {_exe}（{_ver or '版本未知'}）")
            break
        else:
            for _ch in ("chrome", "msedge"):
                try:
                    p.chromium.launch(channel=_ch, headless=True, args=["--no-sandbox"]).close()
                    launch_kwargs["channel"] = _ch
                    log(f"使用 Playwright channel 浏览器: {_ch}")
                    break
                except Exception:
                    continue
            else:
                log("未找到系统 Chrome，回退 Playwright 自带 Chromium（挑战可能拒发 token）")

        xvfb_proc = None
        if os.name == "nt":
            # Windows（本地调试）：没有 Xvfb，直接用真实桌面有头模式，
            # 指纹和有头 Linux 基本一致，Turnstile 才会正常出 token
            launch_kwargs["headless"] = False
            self._xvfb_active = False
            log("Windows 环境：使用有头模式（本机桌面）")
            return self.__launch_retry(p, launch_kwargs, log), None
        if shutil.which("Xvfb"):
            # 有头模式：启动虚拟显示，浏览器窗口渲染在 Xvfb 里，
            # 指纹更接近真实用户，Cloudflare 更愿意出 token
            xvfb_proc, display_env = self.__start_xvfb(log)
            if display_env:
                try:
                    launch_kwargs["env"] = display_env
                    launch_kwargs["headless"] = False
                    browser = self.__launch_retry(p, launch_kwargs, log)
                    self._xvfb_active = True
                    log(f"有头模式启动成功（Xvfb {XVFB_DISPLAY}，socket 已就绪）")
                    return browser, xvfb_proc
                except Exception as e:
                    log(f"有头模式启动失败，回退无头: {e}")
                    self.__stop_xvfb(xvfb_proc)
                    xvfb_proc = None

        self._xvfb_active = False
        launch_kwargs["headless"] = True
        browser = self.__launch_retry(p, launch_kwargs, log)
        log("无头模式启动成功（Cloudflare 可能拒发 token，请尽量保证有头模式）")
        return browser, None

    def __start_xvfb(self, log) -> tuple:
        """启动 Xvfb 虚拟显示，返回 (xvfb_proc, env)；失败返回 (None, None)"""
        xvfb_proc = None
        try:
            # 1. 清理残留的 Xvfb lock/socket 文件（上次 run 异常退出会留）
            lock = f"/tmp/.X{XVFB_DISPLAY[1:]}-lock"
            socket_dir = "/tmp/.X11-unix"
            socket_path = f"{socket_dir}/X{XVFB_DISPLAY[1:]}"
            for stale in (lock, socket_path):
                if os.path.exists(stale):
                    try:
                        os.remove(stale)
                        log(f"清理残留 Xvfb 文件: {stale}")
                    except Exception:
                        pass

            # 2. 启动 Xvfb（stderr 保留，便于诊断）
            xvfb_proc = subprocess.Popen(
                ["Xvfb", XVFB_DISPLAY, "-screen", "0", "1920x1080x24",
                 "-nolisten", "tcp"],
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            )
            # 3. 等待并确认 Xvfb 真起来了（检查 socket 文件）
            display_ready = False
            for _ in range(15):
                time.sleep(0.3)
                if xvfb_proc.poll() is not None:
                    stderr_data = ""
                    try:
                        stderr_data = xvfb_proc.stderr.read().decode(errors="replace")
                    except Exception:
                        pass
                    log(f"Xvfb 启动后立即退出（exit={xvfb_proc.returncode}）: {stderr_data[:300]}")
                    xvfb_proc = None
                    break
                if os.path.exists(socket_path):
                    display_ready = True
                    break
            if not display_ready:
                log(f"Xvfb 启动超时（socket {socket_path} 未出现），回退无头")
                self.__stop_xvfb(xvfb_proc)
                return None, None
            return xvfb_proc, {**os.environ, "DISPLAY": XVFB_DISPLAY}
        except Exception as e:
            log(f"启动 Xvfb 失败: {e}")
            self.__stop_xvfb(xvfb_proc)
            return None, None

    @staticmethod
    def __stop_xvfb(xvfb_proc):
        if not xvfb_proc:
            return
        try:
            xvfb_proc.kill()
        except Exception:
            pass

    def __launch_retry(self, p, launch_kwargs: dict, log):
        """启动浏览器；系统 Chrome 不可用时回退自带 Chromium，未安装则自动下载"""
        try:
            return p.chromium.launch(**launch_kwargs)
        except Exception as e:
            msg = str(e)
            if launch_kwargs.get("executable_path"):
                log(f"系统 Chrome 启动失败（{msg.splitlines()[0][:120]}），回退自带 Chromium")
                launch_kwargs = {k: v for k, v in launch_kwargs.items() if k != "executable_path"}
                try:
                    return p.chromium.launch(**launch_kwargs)
                except Exception as e2:
                    msg = str(e2)
            if "Executable doesn't exist" in msg or "playwright install" in msg:
                log("Chromium 未安装，开始下载（首次约 150MB，存放在 "
                    f"{os.environ.get('PLAYWRIGHT_BROWSERS_PATH')}）...")
                self.__install_chromium()
                return p.chromium.launch(**launch_kwargs)
            raise

    def __goto_billings(self, page, log) -> bool:
        """打开账单页并确认登录态；连接被重置时重试一次"""
        for attempt in (1, 2):
            try:
                log(f"打开账单页: {BILLINGS_URL}（第 {attempt} 次）")
                # 先用 commit 拿到导航结果，再容忍性等 DOM 就绪，避免整页资源/挑战阻塞判定
                page.goto(BILLINGS_URL, wait_until="commit", timeout=45000)
                try:
                    page.wait_for_load_state("domcontentloaded", timeout=20000)
                except Exception:
                    log("domcontentloaded 20s 未完成（继续按当前页面判定）")
                page.wait_for_timeout(1500)
                log(f"当前地址: {page.url}")
            except Exception as e:
                log(f"打开账单页失败: {e}")
                if attempt == 1:
                    page.wait_for_timeout(4000)
                    continue
                return False
            if "/login" not in page.url:
                return True
            if attempt == 1:
                log("被重定向到登录页，稍候重试一次...")
                page.wait_for_timeout(3000)
        return False

    # ---------------------- 登录 / 结果校验 ----------------------

    def __login_with_password(self, page, log) -> bool:
        """账号密码登录（对齐 eooce/Auto-Renew-Bothosting 的 open_login_form + 登录 Turnstile 流程）"""
        log("使用账号密码登录...")
        try:
            page.goto(f"{BASE_URL}/login", wait_until="commit", timeout=45000)
            try:
                page.wait_for_load_state("domcontentloaded", timeout=20000)
            except Exception:
                log("登录页 domcontentloaded 20s 未完成（继续等待表单元素）")
        except Exception as e:
            log(f"登录页打开失败: {e}")
            return False
        page.wait_for_timeout(5000)
        # 提前注入 Turnstile api.js，避免组件挂载时脚本还没下载完
        try:
            self.__ensure_turnstile_api(page, log)
        except Exception as e:
            log(f"预注入 Turnstile api.js 失败（忽略）: {e}")
        # 点击 Continue with email
        try:
            page.locator('button[type="submit"]').first.click(timeout=10000)
        except Exception as e:
            log(f"未找到 Continue 按钮（可能已在邮箱表单）: {e}")
        # 等邮箱表单出现（最多 35 秒）
        try:
            page.wait_for_selector('input[type="email"]', timeout=35000)
        except Exception:
            log("登录页未出现邮箱输入框")
            return False
        page.wait_for_timeout(3000)
        log("填写邮箱/密码...")
        page.fill('input[type="email"]', self._email)
        page.wait_for_timeout(3000)
        # 兼容两步登录：填邮箱后若密码框未出现，点一次继续
        try:
            if not page.locator('input[type="password"]').first.is_visible():
                page.locator('button[type="submit"]').first.click()
                page.wait_for_selector('input[type="password"]', timeout=10000)
        except Exception:
            pass
        page.fill('input[type="password"]', self._password)
        page.wait_for_timeout(6000)
        # 登录页 Turnstile：等待组件渲染；长时间没出现则探测线路可加载 api.js 再等 20 秒
        if not self.__wait_turnstile_present(page, timeout=50):
            log("登录页 50 秒内未检测到 Turnstile 组件，输出 DOM 诊断")
            self.__diag_turnstile_dom(page, log)
            state = self.__probe_turnstile_script(page, log)
            if state == "ok" and self.__wait_turnstile_present(page, timeout=20):
                log("Turnstile 组件已出现，继续验证")
            else:
                log("登录页 Turnstile 不可用，跳过提交（前端会拦截登录）")
                return False
        if not self.__wait_turnstile(page, log):
            log("登录页 Turnstile 未拿到 token，本轮不提交")
            return False
        log("登录页 Turnstile 已通过，准备提交")
        page.wait_for_timeout(random.randint(1000, 2000))
        log("提交登录")
        try:
            page.locator('button[type="submit"]').first.click(timeout=10000)
        except Exception as e:
            log(f"提交登录按钮点击失败: {e}")
            return False
        # 等登录请求落地/跳转（最多 25 秒），避免固定 sleep 打断请求
        cur = page.url or ""
        for _ in range(25):
            page.wait_for_timeout(1000)
            cur = page.url or ""
            if "/login" not in cur or "error=" in cur:
                break
        if "/login" in cur:
            log(f"登录后仍停留在登录页: {cur}")
            return False
        log(f"账号密码登录成功，当前地址: {cur}")
        return True

    def __verify_renewal(self, old_expiry: Optional[str]) -> Tuple[bool, str, Optional[str]]:
        """续期后核对到期时间：先 HTTP 查询，读不到再用浏览器兜底（只查一次）"""
        old = old_expiry if old_expiry and not str(old_expiry).startswith("（") else None
        new_expiry = self.__query_status(self._session_token).get("expiry") if self._session_token else None
        if not new_expiry:
            logger.info("[BotHosting] HTTP 未读到到期时间，改用浏览器核对")
            new_expiry = self.__browser_expiry()
        if not new_expiry:
            return False, "无法读取账单页到期时间，请手动到 bot-hosting 检查", None
        if old:
            old_dt = self.__parse_time(old)
            new_dt = self.__parse_time(new_expiry)
            if old_dt and new_dt:
                if new_dt > old_dt:
                    return True, (f"到期时间已延后：{self.__fmt_dt(old_dt)} → "
                                  f"{self.__fmt_dt(new_dt)}"), new_expiry
                return False, f"到期时间未变化（{self.__fmt_dt(new_dt)}）", new_expiry
            if str(old) == str(new_expiry):
                return False, f"到期时间未变化（{new_expiry}）", new_expiry
        return True, f"当前到期时间：{new_expiry}", new_expiry

    def __browser_expiry(self) -> Optional[str]:
        """无头浏览器读取到期时间（HTTP 被 Cloudflare 拦截时兜底）"""
        box: Dict[str, Any] = {}

        def _worker():
            try:
                box["expiry"] = self.__browser_expiry_sync()
            except Exception as e:
                logger.warn(f"[BotHosting] 浏览器核对到期时间失败: {e}")

        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        # 核对只给 150 秒：浏览器核对失败不该拖住整轮任务（主流程最长 420 秒）
        t.join(timeout=min(BROWSER_TOTAL_TIMEOUT, 150))
        return box.get("expiry")

    def __browser_expiry_sync(self) -> Optional[str]:
        self.__prepare_browser_env()
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            return None
        launch_kwargs: Dict[str, Any] = {
            "headless": True,
            "args": ["--no-sandbox", "--disable-dev-shm-usage",
                     "--disable-blink-features=AutomationControlled", "--disable-gpu"],
        }
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch(**launch_kwargs)
            except Exception as e:
                if "Executable doesn't exist" in str(e) or "playwright install" in str(e):
                    self.__install_chromium()
                    browser = p.chromium.launch(**launch_kwargs)
                else:
                    raise
            try:
                # UA 与 Chromium 真实版本对齐
                chromium_ver = browser.version
                ua = (
                    f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    f"AppleWebKit/537.36 (KHTML, like Gecko) "
                    f"Chrome/{chromium_ver} Safari/537.36"
                )
                context = browser.new_context(user_agent=ua, locale="en-US",
                                              ignore_https_errors=True)
                context.add_init_script(
                    "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
                )
                page = context.new_page()
                logged_in = False
                if self._email and self._password:
                    try:
                        logged_in = self.__login_with_password(page, lambda m: None)
                    except Exception:
                        logged_in = False
                if not logged_in:
                    if not self._session_token:
                        return None
                    context.add_cookies([
                        {"name": "session_token", "value": self._session_token,
                         "url": f"{BASE_URL}/"},
                        {"name": "login", "value": "true", "url": f"{BASE_URL}/"},
                        {"name": "theme", "value": "system", "url": f"{BASE_URL}/"},
                    ])
                page.goto(BILLINGS_URL, wait_until="domcontentloaded", timeout=60000)
                page.wait_for_timeout(2000)
                return self.__read_expiry_from_page(page)
            finally:
                try:
                    browser.close()
                except Exception:
                    pass

    # ---------------------- GitHub Actions 兜底 ----------------------

    def __gh_api(self, method: str, path: str, payload: Optional[dict] = None) -> dict:
        """调用 GitHub REST API（直连 api.github.com，gh-proxy 不支持可靠的 POST）"""
        url = f"{GITHUB_API}{path}"
        try:
            res = requests.request(
                method, url,
                headers={
                    "Authorization": f"Bearer {self._gh_token}",
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
                json=payload, proxies=self.__req_proxies(), timeout=30,
            )
        except Exception as e:
            logger.error(f"[BotHosting] GitHub API 请求失败 {method} {path}: {e}")
            raise RuntimeError(f"无法连接 api.github.com：{e}") from e
        logger.info(f"[BotHosting] GitHub API {method} {path} -> HTTP {res.status_code}")
        if res.status_code >= 400:
            raise RuntimeError(f"HTTP {res.status_code}: {res.text[:200]}")
        return res.json() if res.text else {}

    def __dispatch_github_action(self) -> Tuple[bool, str]:
        """触发 workflow_dispatch，返回 (是否触发成功, 错误原因)"""
        if not (self._gh_token and self._gh_repo and self._gh_workflow):
            return False, "未配置 GitHub Token / 仓库 / 工作流文件名"

        # dispatch 偶发网络抖动，重试 2 次
        last_err = ""
        for attempt in (1, 2):
            try:
                self.__gh_api(
                    "POST",
                    f"/repos/{self._gh_repo}/actions/workflows/{self._gh_workflow}/dispatches",
                    {"ref": self._gh_ref or "main"})
                last_err = ""
                break
            except Exception as e:
                last_err = str(e)
                logger.error(f"[BotHosting] 触发 workflow_dispatch 失败（第 {attempt} 次）: {e}")
                if attempt == 1:
                    time.sleep(5)
        if last_err:
            return False, self.__map_gh_error(last_err)

        logger.info(f"[BotHosting] 已触发 GitHub Actions: {self._gh_repo}/{self._gh_workflow}")
        return True, ""

    @staticmethod
    def __map_gh_error(err: str) -> str:
        if "401" in err:
            return (f"GitHub 鉴权失败（{err}）：Token 无效或已过期，请重新生成 PAT，"
                    "细粒度需 Actions: Read and write")
        if "403" in err:
            return (f"GitHub 权限不足（{err}）：Token 缺 Actions 写权限，"
                    "或未授权该仓库（细粒度 Token 需选 Cxquang/Auto-Renew-Bothosting）")
        if "404" in err:
            return (f"GitHub 找不到工作流（{err}）：请核对仓库名和工作流文件名"
                    f"（当前 {self._gh_repo}/{self._gh_workflow}）")
        if "无法连接" in err:
            return (f"容器无法访问 api.github.com（{err}）：请检查代理配置，"
                    "容器内执行 curl -I https://api.github.com 验证")
        return f"GitHub API 调用失败：{err}"

    # ---------------------- 浏览器辅助方法 ----------------------

    @staticmethod
    def __prepare_browser_env() -> str:
        """设置浏览器持久化目录（/moviepilot 非卷，/config 是卷）"""
        path = os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or BROWSERS_PATH
        os.environ["PLAYWRIGHT_BROWSERS_PATH"] = path
        try:
            os.makedirs(path, exist_ok=True)
        except Exception:
            pass
        return path

    def __install_chromium(self):
        """运行时安装 Chromium（镜像未内置浏览器二进制）"""
        env = os.environ.copy()
        env["PLAYWRIGHT_BROWSERS_PATH"] = self.__prepare_browser_env()
        proc = subprocess.run(
            [sys.executable, "-m", "playwright", "install", "chromium"],
            env=env, capture_output=True, text=True, timeout=600,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "")[-500:]
            raise RuntimeError(f"Chromium 下载失败（code={proc.returncode}）：{detail}")
        logger.info(f"[BotHosting] Chromium 下载完成: {env['PLAYWRIGHT_BROWSERS_PATH']}")

    def __find_renew_button(self, page):
        """按文案定位外部续期按钮"""
        selectors = [
            'button:has-text("Renew free plan")',
            'button:has-text("续期免费")',
            'button:has-text("Renew")',
            'main button.btn-primary',
            'button.btn-primary',
        ]
        for sel in selectors:
            try:
                loc = page.locator(sel)
                count = loc.count()
            except Exception:
                continue
            for i in range(count):
                btn = loc.nth(i)
                try:
                    if not btn.is_visible():
                        continue
                    text = (btn.inner_text() or "").strip()
                except Exception:
                    continue
                low = text.lower()
                if "renew" in low or "续期" in text:
                    return btn
        return None

    def __wait_turnstile(self, page, log) -> str:
        """处理 Turnstile：点一次后耐心等 token，避免反复点击把验证重置

        截图确认的现象：点击后复选框立刻变成已勾选，但 token 迟迟不写入。
        此时若继续按 25 秒节奏点击，widget 会被重置（每轮 iframe src 都不同），
        于是永远等不到 token。改为：点击 → 长时间只轮询并打印 iframe 内部状态
        → 仍无 token 才换一种点击方式再等一轮 → 都失败由上层重开页面。
        """
        try:
            self.__ensure_turnstile_api(page, log)
        except Exception:
            pass
        token = self.__read_turnstile_token(page)
        if token:
            return token
        deadline = time.time() + TURNSTILE_WAIT
        if not self.__wait_turnstile_present(page, timeout=15):
            log("Turnstile 组件 15 秒内未渲染，仍尝试点击兜底")
        stages = [
            ("CDP 可信鼠标点击", 60, lambda: self.__click_turnstile(page, log, tier=1)),
            ("xdotool 系统级点击", 40, lambda: self.__click_turnstile(page, log, tier=0)),
            ("Playwright 鼠标点击", 25, lambda: self.__click_turnstile(page, log, tier=2)),
        ]
        for idx, (name, wait_sec, do_click) in enumerate(stages):
            if time.time() >= deadline:
                break
            try:
                do_click()
                log(f"已用[{name}]点击 Turnstile（第 {idx + 1} 次），等待 token 最多 {wait_sec} 秒")
            except Exception as e:
                log(f"[{name}]点击异常: {e}")
                continue
            self.__save_debug_shot(page, f"turnstile_click{idx + 1}", log)
            sub_deadline = min(deadline, time.time() + wait_sec)
            last_report = 0.0
            while time.time() < sub_deadline:
                token = self.__read_turnstile_token(page)
                if token:
                    log(f"Turnstile 已通过（token 长度 {len(token)}）")
                    return token
                if time.time() - last_report >= 20:
                    last_report = time.time()
                    st = self.__turnstile_state(page)
                    log(f"等待 token 中: present={st.get('present')} token={st.get('token')} "
                        f"inps={st.get('inps')} widgets={st.get('widgets')} ts={st.get('ts')} "
                        f"brands={st.get('env', {}).get('brands')}")
                    self.__turnstile_frame_report(page, log)
                page.wait_for_timeout(2000)
            log(f"{wait_sec} 秒内未拿到 token，换一种点击方式")
        token = self.__read_turnstile_token(page)
        if token:
            return token
        self.__ts_netfail_report(log)
        log("Turnstile 校验超时，未拿到 token")
        return ""

    def __turnstile_frame_report(self, page, log):
        """读取 challenges.cloudflare.com 子帧内部文本，区分“验证中”与“验证失败”"""
        frames = []
        try:
            frames = [f for f in page.frames if "challenge" in (f.url or "")]
        except Exception:
            pass
        if not frames:
            log("[ts] 未获取到 challenges.cloudflare.com 子帧（可能尚未附加）")
            return
        for i, fr in enumerate(frames[:2]):
            try:
                info = fr.evaluate("""() => {
                    var b = document.body;
                    var html = b ? (b.innerHTML || '') : '';
                    return {
                        ready: document.readyState,
                        text: (b ? (b.innerText || '') : '').slice(0, 160),
                        ninputs: document.querySelectorAll('input').length,
                        nbtn: document.querySelectorAll('button, a').length,
                        htmlLen: html.length,
                        html: html.slice(0, 260),
                    };
                }""")
            except Exception as e:
                info = {"err": str(e)[:80]}
            log(f"[ts] 帧{i} {fr.url[:90]} -> {info}")

    def __ts_netfail_report(self, log):
        items = getattr(self, "_ts_netfail", None) or []
        if not items:
            log("[ts-net] 未捕获到 challenges.cloudflare.com 的失败请求")
            return
        for it in items[-8:]:
            log(f"[ts-net] {it}")

    def __ensure_turnstile_api(self, page, log) -> bool:
        """确保 window.turnstile 可用；站点已在加载 api.js 时不重复注入（避免双运行时）"""
        global _TS_API_CACHE
        # 站点自己已经引了 api.js：等它加载完成，绝不再注入第二份
        try:
            has_tag = bool(page.evaluate(
                "() => !!document.querySelector('script[src*=\"challenges.cloudflare.com\"]')"))
        except Exception:
            has_tag = False
        if has_tag:
            for _ in range(30):
                try:
                    if page.evaluate("() => typeof window.turnstile !== 'undefined'"):
                        log("站点自带的 Turnstile api.js 已就绪（未重复注入）")
                        return True
                except Exception:
                    pass
                page.wait_for_timeout(500)
        try:
            if page.evaluate("() => typeof window.turnstile !== 'undefined'"):
                log("Turnstile API 已就绪")
                return True
        except Exception:
            pass
        if not _TS_API_CACHE:
            try:
                resp = requests.get(TURNSTILE_API, headers={"User-Agent": USER_AGENT}, timeout=30)
                resp.raise_for_status()
                if len(resp.text) < 1000:
                    raise RuntimeError(f"api.js 内容异常({len(resp.text)} bytes)")
                _TS_API_CACHE = resp.text
                log(f"已预下载 Turnstile api.js ({len(resp.text)} bytes)")
            except Exception as e:
                log(f"预下载 Turnstile api.js 失败: {type(e).__name__}: {e}")
                return False
        cdp = None
        try:
            cdp = page.context.new_cdp_session(page)
            cdp.send("Runtime.evaluate", {
                "expression": "(function(){\n" + _TS_API_CACHE + "\n})();"
            })
        except Exception as e:
            try:
                page.add_script_tag(content=_TS_API_CACHE)
            except Exception as e2:
                log(f"注入 Turnstile api.js 失败: {e} / {e2}")
        finally:
            if cdp:
                try:
                    cdp.detach()
                except Exception:
                    pass
        try:
            ready = bool(page.evaluate("() => typeof window.turnstile !== 'undefined'"))
        except Exception:
            ready = False
        log(f"Turnstile API 注入结果: window.turnstile={'defined' if ready else 'undefined'}")
        return ready

    @staticmethod
    def __wait_turnstile_present(page, timeout=12, interval=1.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                if page.evaluate("() => { " + TURNSTILE_EXISTS_BODY_JS + " }"):
                    return True
            except Exception:
                pass
            page.wait_for_timeout(int(interval * 1000))
        return False

    def __probe_turnstile_script(self, page, log, timeout=15) -> str:
        deadline = time.time() + timeout
        state = "pending"
        while time.time() < deadline:
            try:
                state = page.evaluate("""() => {
                    if (typeof window.turnstile !== 'undefined') return 'ok';
                    window.__tsProbe = window.__tsProbe || 'pending';
                    if (!document.getElementById('__tsProbe')) {
                        var s = document.createElement('script');
                        s.id = '__tsProbe';
                        s.src = 'https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit';
                        s.onload = function () { window.__tsProbe = 'ok'; };
                        s.onerror = function () { window.__tsProbe = 'error'; };
                        document.head.appendChild(s);
                    }
                    return window.__tsProbe;
                }""") or "pending"
            except Exception:
                state = "pending"
            if state in ("ok", "error"):
                break
            page.wait_for_timeout(1000)
        state = str(state or "pending")
        if state == "ok":
            log("浏览器内 Turnstile 脚本可加载(线路可访问 challenges.cloudflare.com)")
        elif state == "error":
            log("浏览器内 Turnstile 脚本加载失败: 当前线路无法访问 challenges.cloudflare.com")
        else:
            log(f"浏览器内 Turnstile 脚本 {timeout} 秒未加载完成(线路过慢或被拦截)")
        return state

    def __diag_turnstile_dom(self, page, log):
        try:
            snap = page.evaluate("""() => {
                var out = [];
                var ifr = document.querySelectorAll('iframe');
                out.push('top-doc iframes: ' + ifr.length);
                for (var i = 0; i < ifr.length; i++) {
                    var r = ifr[i].getBoundingClientRect();
                    out.push('iframe w=' + Math.round(r.width) + ' h=' + Math.round(r.height) +
                             ' src=' + (ifr[i].src || '').slice(0, 90));
                }
                var ts = document.querySelectorAll('[class*="turnstile"], [id*="turnstile"], input[name="cf-turnstile-response"]');
                out.push('turnstile-ish elements: ' + ts.length);
                for (var j = 0; j < ts.length; j++) {
                    var rr = ts[j].getBoundingClientRect();
                    var cls = (typeof ts[j].className === 'string') ? ts[j].className : (ts[j].getAttribute('class') || '');
                    out.push(' - ' + ts[j].tagName + ' class=' + cls + ' w=' + Math.round(rr.width) + ' h=' + Math.round(rr.height));
                }
                out.push('window.turnstile=' + (typeof window.turnstile) + ' readyState=' + document.readyState);
                return out.join('\\n');
            }""") or ""
        except Exception:
            snap = ""
        for line in str(snap).splitlines():
            log(f"[diag] {line}")

    def __cdp_turnstile_iframes(self, page):
        """用 CDP 穿透 closed shadow root 找 Turnstile iframe（JS 看不到 closed shadow）"""
        cdp = None
        try:
            cdp = page.context.new_cdp_session(page)
            doc = cdp.send("DOM.getDocument", {"depth": -1, "pierce": True})
        except Exception:
            if cdp:
                try:
                    cdp.detach()
                except Exception:
                    pass
            return None
        out = []

        def walk(n):
            if n.get("nodeName") == "IFRAME":
                attrs = n.get("attributes") or []
                src = ""
                for i in range(0, len(attrs) - 1, 2):
                    if attrs[i] == "src":
                        src = attrs[i + 1]
                if "cloudflare" in src or "challenge" in src:
                    box = None
                    try:
                        m = cdp.send("DOM.getBoxModel", {"nodeId": n.get("nodeId")})["model"]["border"]
                        box = [round(m[0]), round(m[1]), round(m[2] - m[0]), round(m[5] - m[1])]
                    except Exception:
                        pass
                    out.append({"src": src[:110], "box": box,
                                "hasDoc": bool(n.get("contentDocument"))})
            for c in (n.get("children") or []):
                walk(c)
            for c in (n.get("shadowRoots") or []):
                walk(c)

        walk(doc.get("root", {}))
        try:
            cdp.detach()
        except Exception:
            pass
        return out

    def __turnstile_state(self, page) -> dict:
        try:
            st = page.evaluate(TURNSTILE_STATE_JS)
            return st if isinstance(st, dict) else {}
        except Exception:
            return {}

    def __save_debug_shot(self, page, tag: str, log):
        try:
            d = "/config"
            path = f"{d}/bothosting_debug_{tag}.png"
            page.screenshot(path=path, timeout=10000)
            log(f"已保存现场截图: {path}")
        except Exception as e:
            logger.debug(f"[BotHosting] 保存截图失败: {e}")

    def __check_turnstile_net(self) -> str:
        """从容器直接探测 Turnstile 脚本是否可达（直连，与浏览器一致），便于定位网络问题"""
        try:
            r = requests.get(TURNSTILE_API,
                             headers={"User-Agent": USER_AGENT},
                             timeout=15)
            return f"HTTP {r.status_code}, {len(r.content)} bytes"
        except Exception as e:
            return f"失败: {e}"

    @staticmethod
    def __read_turnstile_token(page) -> str:
        # 对齐参考项目 TURNSTILE_TOKEN_JS：优先当前弹窗内的隐藏域，其次官方 getResponse()
        try:
            val = page.evaluate("() => { " + TURNSTILE_TOKEN_BODY_JS + " }") or ""
            if val:
                return val
        except Exception:
            pass
        # 兜底：有些实现把 input 放进 iframe 内部
        js = """() => {
            try {
                if (window.turnstile && window.turnstile.getResponse) {
                    const t = window.turnstile.getResponse();
                    if (t) return t;
                }
            } catch (e) {}
            const el = document.querySelector('input[name="cf-turnstile-response"]');
            return el ? (el.value || '') : '';
        }"""
        for frame in page.frames:
            if "challenges.cloudflare.com" in (frame.url or ""):
                try:
                    val = frame.evaluate(js) or ""
                    if val:
                        return val
                except Exception:
                    continue
        return ""

    @staticmethod
    def __get_turnstile_coords(page) -> Optional[Dict[str, int]]:
        """JS 定位 Turnstile 可点击坐标（弹窗作用域 + scrollIntoView + shadow DOM 兜底）"""
        try:
            coords = page.evaluate("() => { " + TS_COORDS_DIALOG_JS + " }")
            if coords and coords.get("cx") and coords.get("cy"):
                return coords
        except Exception:
            pass
        return None

    def __handle_renew_prompts(self, page, log):
        """点击续期入口后可能出现的广告插页 / Continue with the free plan 提示（对齐参考项目）"""
        page.wait_for_timeout(2000)
        for _ in range(12):
            try:
                if page.evaluate("() => { " + AD_VIGNETTE_DETECT_BODY_JS + " }"):
                    log("检测到广告插页，尝试关闭...")
                    closed = False
                    try:
                        closed = bool(page.evaluate("() => { " + AD_VIGNETTE_CLOSE_BODY_JS + " }"))
                    except Exception:
                        pass
                    if not closed:
                        for fr in page.frames:
                            if fr == page.main_frame:
                                continue
                            for sel in ('text=Close', 'text=Done', '[aria-label="Close"]'):
                                try:
                                    loc = fr.locator(sel)
                                    if loc.count():
                                        loc.first.click(timeout=2000)
                                        closed = True
                                        break
                                except Exception:
                                    continue
                            if closed:
                                break
                    page.wait_for_timeout(2000)
                    continue
            except Exception:
                pass
            try:
                btn = page.locator('button:has-text("Continue with the free plan")').first
                if btn.count() and btn.is_visible():
                    btn.click(timeout=3000)
                    log("已点击 'Continue with the free plan'")
                    page.wait_for_timeout(5000)
                    continue
            except Exception:
                pass
            try:
                exists = bool(page.evaluate("() => { " + TURNSTILE_EXISTS_BODY_JS + " }"))
                if page.locator(DIALOG_SELECTOR).count() or exists:
                    break
            except Exception:
                pass
            page.wait_for_timeout(1000)

    def __locate_turnstile_coords(self, page, log=None, locate_timeout: int = 10):
        """定位 Turnstile 复选框视口坐标：优先 CDP 穿透 iframe 盒子，其次 JS（对齐参考项目）"""
        emit = log or (lambda m: logger.info(f"[BotHosting] {m}"))
        deadline = time.time() + locate_timeout
        while time.time() < deadline:
            try:
                for item in (self.__cdp_turnstile_iframes(page) or []):
                    box = item.get("box")
                    if box and box[2] > 100 and box[3] > 20:
                        return {"cx": int(box[0] + 30), "cy": int(box[1] + box[3] / 2),
                                "src": "cdp"}
            except Exception:
                pass
            coords = self.__get_turnstile_coords(page)
            if coords:
                coords = dict(coords)
                coords["src"] = "js"
                return coords
            page.wait_for_timeout(1000)
        emit("无法定位 Turnstile 坐标，输出现场 DOM 诊断")
        self.__diag_turnstile_dom(page, emit)
        return None

    @staticmethod
    def __xdotool_human_move(x: int, y: int, env: dict):
        """分段移动鼠标，避免坐标瞬移（对齐参考项目 _human_mouse_move）"""
        start = None
        try:
            r = subprocess.run(["xdotool", "getmouselocation", "--shell"],
                               env=env, capture_output=True, text=True, timeout=3)
            vals = {}
            for line in (r.stdout or "").splitlines():
                if "=" in line:
                    k, v = line.split("=", 1)
                    vals[k] = v
            start = (int(vals.get("X", 0)), int(vals.get("Y", 0)))
        except Exception:
            start = None
        if not start:
            try:
                subprocess.run(["xdotool", "mousemove", "--sync", str(x), str(y)],
                               env=env, timeout=3, capture_output=True)
            except Exception:
                pass
            return
        sx, sy = start
        steps = random.randint(4, 7)
        for i in range(1, steps + 1):
            t = i / steps
            if i == steps:
                mx, my = int(x), int(y)
            else:
                mx = int(sx + (x - sx) * t + random.uniform(-8, 8))
                my = int(sy + (y - sy) * t + random.uniform(-8, 8))
            try:
                subprocess.run(["xdotool", "mousemove", str(mx), str(my)],
                               env=env, timeout=2, capture_output=True)
            except Exception:
                pass
            time.sleep(random.uniform(0.06, 0.18))

    def __cdp_click_turnstile(self, page, coords, emit) -> bool:
        if not coords:
            return False
        cdp_sess = None
        try:
            cx, cy = int(coords["cx"]), int(coords["cy"])
            cdp_sess = page.context.new_cdp_session(page)
            cdp_sess.send("Input.dispatchMouseEvent", {
                "type": "mouseMoved", "x": cx, "y": cy, "button": "none", "buttons": 0,
            })
            page.wait_for_timeout(random.randint(120, 260))
            cdp_sess.send("Input.dispatchMouseEvent", {
                "type": "mousePressed", "x": cx, "y": cy,
                "button": "left", "clickCount": 1, "buttons": 1,
            })
            page.wait_for_timeout(random.randint(60, 140))
            cdp_sess.send("Input.dispatchMouseEvent", {
                "type": "mouseReleased", "x": cx, "y": cy,
                "button": "left", "clickCount": 1, "buttons": 0,
            })
            emit(f"CDP 点击 Turnstile ({cx},{cy})")
            return True
        except Exception as e:
            emit(f"CDP 点击 Turnstile 失败: {e}")
            return False
        finally:
            if cdp_sess:
                try:
                    cdp_sess.detach()
                except Exception:
                    pass

    def __pw_click_turnstile(self, page, coords, emit) -> bool:
        if coords:
            try:
                cx, cy = int(coords["cx"]), int(coords["cy"])
                for _ in range(2):
                    page.mouse.move(cx + random.uniform(-20, 20),
                                    cy + random.uniform(-10, 10),
                                    steps=random.randint(6, 12))
                    page.wait_for_timeout(random.randint(80, 200))
                page.mouse.move(cx, cy, steps=random.randint(8, 16))
                page.wait_for_timeout(random.randint(150, 350))
                page.mouse.click(cx, cy)
                emit(f"Playwright 鼠标点击 Turnstile ({cx},{cy})")
                return True
            except Exception as e:
                emit(f"Playwright 坐标点击 Turnstile 失败: {e}")
        for _frame in page.frames:
            if "challenges.cloudflare.com" not in (_frame.url or ""):
                continue
            for sel in ('input[type="checkbox"]', "#checkbox", 'label[for="checkbox"]'):
                try:
                    loc = _frame.locator(sel)
                    if loc.count():
                        loc.first.click(timeout=3000)
                        emit("frame checkbox 点击 Turnstile")
                        return True
                except Exception:
                    continue
        try:
            el = page.query_selector(TURNSTILE_FRAME_SELECTOR)
            box = el.bounding_box() if el else None
            if box and box.get("width"):
                tx = box["x"] + box["width"] * 0.15
                ty = box["y"] + box["height"] * 0.5
                page.mouse.move(tx, ty, steps=random.randint(10, 20))
                page.wait_for_timeout(random.randint(200, 500))
                page.mouse.click(tx, ty)
                emit("iframe 边界兜底点击 Turnstile")
                return True
        except Exception:
            pass
        return False

    def __click_turnstile(self, page, log=None, tier: int = 0) -> bool:
        """按 tier 轮换点击 Turnstile 复选框（对齐参考项目 click_turnstile）：
        0: OS 级真实点击（Linux Xvfb 用 xdotool，含窗口激活与分段移动）
        1: CDP Input.dispatchMouseEvent 可信鼠标事件
        2: Playwright 鼠标轨迹点击 / iframe checkbox 兜底
        """
        emit = log or (lambda m: logger.info(f"[BotHosting] {m}"))
        coords = self.__locate_turnstile_coords(page, emit)
        if tier == 1:
            return self.__cdp_click_turnstile(page, coords, emit)
        if tier == 2:
            return self.__pw_click_turnstile(page, coords, emit)

        # 1. 有头模式：xdotool 真实鼠标点击（和 eooce 的「底层点击」一致）
        if self._xvfb_active and shutil.which("xdotool"):
            try:
                if not coords:
                    raise RuntimeError("未获取到 Turnstile 坐标")
                win = page.evaluate(
                    "() => ({sx: window.screenX || 0, sy: window.screenY || 0,"
                    " oh: window.outerHeight || 900, ih: window.innerHeight || 900})")
                bar = int(win.get("oh") or 900) - int(win.get("ih") or 900)
                ax = int(coords["cx"]) + int(win.get("sx") or 0)
                ay = int(coords["cy"]) + int(win.get("sy") or 0) + bar
                env = {**os.environ, "DISPLAY": XVFB_DISPLAY}
                # 先把 Chromium 窗口提为活动窗口（eooce 同款），
                # 否则 xdotool 的点击可能落在别的窗口上
                for _cls in ("chrom", "chrome", "google-chrome", "Chromium", "chromium"):
                    try:
                        r = subprocess.run(
                            ["xdotool", "search", "--onlyvisible", "--class", _cls],
                            env=env, capture_output=True, text=True, timeout=5)
                        wids = [w for w in (r.stdout or "").split() if w.strip()]
                        if wids:
                            subprocess.run(
                                ["xdotool", "windowactivate", "--sync", wids[0]],
                                env=env, capture_output=True, timeout=5)
                            time.sleep(0.2)
                            break
                    except Exception:
                        continue
                self.__xdotool_human_move(ax, ay, env)
                time.sleep(random.uniform(0.2, 0.6))
                subprocess.run(["xdotool", "click", "1"],
                               env=env, timeout=5, capture_output=True)
                emit(f"xdotool 底层点击 Turnstile ({ax},{ay})")
                return True
            except Exception as e:
                logger.debug(f"[BotHosting] xdotool 点击 Turnstile 失败: {e}")

        # 2. 有坐标时：CDP 真实输入事件（比 Playwright 合成事件更接近真人操作）
        if coords:
            cdp_sess = None
            try:
                cx, cy = int(coords["cx"]), int(coords["cy"])
                cdp_sess = page.context.new_cdp_session(page)
                cdp_sess.send("Input.dispatchMouseEvent", {
                    "type": "mouseMoved", "x": cx, "y": cy, "button": "none", "buttons": 0,
                })
                page.wait_for_timeout(random.randint(120, 260))
                cdp_sess.send("Input.dispatchMouseEvent", {
                    "type": "mousePressed", "x": cx, "y": cy,
                    "button": "left", "clickCount": 1, "buttons": 1,
                })
                page.wait_for_timeout(random.randint(60, 140))
                cdp_sess.send("Input.dispatchMouseEvent", {
                    "type": "mouseReleased", "x": cx, "y": cy,
                    "button": "left", "clickCount": 1, "buttons": 0,
                })
                return True
            except Exception as e:
                logger.debug(f"[BotHosting] CDP 点击 Turnstile 失败: {e}")
            finally:
                if cdp_sess:
                    try:
                        cdp_sess.detach()
                    except Exception:
                        pass

        # 3. 有坐标时：带随机轨迹的 Playwright 鼠标点击
        if coords:
            try:
                cx, cy = int(coords["cx"]), int(coords["cy"])
                for _ in range(2):
                    page.mouse.move(cx + random.uniform(-20, 20),
                                    cy + random.uniform(-10, 10),
                                    steps=random.randint(6, 12))
                    page.wait_for_timeout(random.randint(80, 200))
                page.mouse.move(cx, cy, steps=random.randint(8, 16))
                page.wait_for_timeout(random.randint(150, 350))
                page.mouse.click(cx, cy)
                return True
            except Exception as e:
                logger.debug(f"[BotHosting] Playwright 坐标点击 Turnstile 失败: {e}")

        # 4. iframe 内 checkbox 常规点击
        try:
            frame = page.frame_locator(TURNSTILE_FRAME_SELECTOR)
            for sel in ('input[type="checkbox"]', "#checkbox", 'label[for="checkbox"]'):
                try:
                    loc = frame.locator(sel)
                    if loc.count():
                        loc.first.click(timeout=3000)
                        return True
                except Exception:
                    continue
        except Exception:
            pass
        for frame in page.frames:
            if "challenges.cloudflare.com" not in (frame.url or ""):
                continue
            for sel in ('input[type="checkbox"]', "#checkbox", 'label[for="checkbox"]'):
                try:
                    loc = frame.locator(sel)
                    if loc.count():
                        loc.first.click(timeout=3000)
                        return True
                except Exception:
                    continue

        # 4. iframe 边界兜底：用 iframe bounding box 中心做最后的坐标点击
        try:
            el = page.query_selector(TURNSTILE_FRAME_SELECTOR)
            box = el.bounding_box() if el else None
            if box and box.get("width"):
                tx = box["x"] + box["width"] * 0.15
                ty = box["y"] + box["height"] * 0.5
                page.mouse.move(tx, ty, steps=random.randint(10, 20))
                page.wait_for_timeout(random.randint(200, 500))
                page.mouse.click(tx, ty)
                return True
        except Exception:
            pass
        return False

    @staticmethod
    def __turnstile_snapshot(page) -> dict:
        """失败现场诊断信息，写进通知方便排查"""
        js = """() => {
            const dlg = document.querySelector('#renew-dialog');
            const el = document.querySelector('input[name="cf-turnstile-response"]');
            const btn = document.querySelector('#renew-dialog button.btn-primary');
            const hit = (function(){
                function findWidget(root) {
                    var els = root.querySelectorAll('iframe[src*="challenges.cloudflare.com"], .cf-turnstile, [id*="cf-chl"], [class*="turnstile"]');
                    for (var i = 0; i < els.length; i++) {
                        var r = els[i].getBoundingClientRect();
                        if (r.width > 50 && r.height > 20) return els[i];
                    }
                    var all = root.querySelectorAll('*');
                    for (var j = 0; j < all.length; j++) {
                        if (all[j].shadowRoot) {
                            var f = findWidget(all[j].shadowRoot);
                            if (f) return f;
                        }
                    }
                    return null;
                }
                return findWidget(document);
            })();
            var rect = hit ? hit.getBoundingClientRect() : null;
            return {
                dialog: dlg ? (dlg.innerText || '').slice(0, 160) : '',
                hasInput: !!el,
                tokenLen: el ? (el.value || '').length : -1,
                confirmDisabled: btn ? !!btn.disabled : null,
                hasWidget: !!document.querySelector('.cf-turnstile, [data-sitekey], iframe[src*="challenges.cloudflare.com"]'),
                hasApi: !!window.turnstile,
                widgetRect: rect ? {x: rect.x, y: rect.y, w: rect.width, h: rect.height} : null,
                iframes: Array.from(document.querySelectorAll('iframe'))
                    .map(f => f.src).slice(0, 5),
                scripts: Array.from(document.querySelectorAll('script[src]'))
                    .map(s => s.src).filter(s => s.includes('turnstile')).slice(0, 5),
            };
        }"""
        try:
            return page.evaluate(js)
        except Exception as e:
            return {"snapshot_error": str(e)}

    def __read_expiry_from_page(self, page) -> Optional[str]:
        """从当前页面 HTML 中提取到期时间（SSR JSON → 多格式文本回退）"""
        try:
            html = page.content()
        except Exception:
            return None
        val = self.__extract_json_str(html, "freeRenewalDueAt")
        if val:
            return val
        return self.__parse_expiry_fallback(html)

    @staticmethod
    def __read_button_cooldown(page) -> Optional[str]:
        """读取续期按钮上的倒计时/剩余时间文字（按钮不可用时展示）"""
        try:
            txt = page.evaluate("""() => {
                const btns = [...document.querySelectorAll('button, a, [role="button"]')];
                const b = btns.find(x => /renew/i.test(x.textContent || ''));
                if (b && b.textContent && b.textContent.trim()) return b.textContent.trim();
                const m = document.body.innerText.match(/renew[^\\n]{0,100}/i);
                if (m) return m[0].replace(/\\s+/g, ' ').trim();
                return '';
            }""")
            if not txt:
                return None
            return txt[:100]
        except Exception:
            return None

    @staticmethod
    def __mask_proxy(proxy: str) -> str:
        """代理地址脱敏，避免日志泄露账号密码"""
        return re.sub(r"//([^:@/]+):([^@/]+)@", r"//\1:***@", proxy)

    @staticmethod
    def __parse_proxy(raw: str) -> Optional[dict]:
        """把各种代理粘贴格式归一化为 {server, username, password, url}

        兼容 b2proxy 的四种输出格式：
          hostname:port:username:password
          username:password:hostname:port
          username:password@hostname:port
          hostname:port@username:password
        以及常规 URL 形式：http://user:pass@host:port、socks5://host:port
        """
        s = (raw or "").strip().strip('"').strip("'").replace(" ", "")
        if not s:
            return None
        scheme = "http"
        if "://" in s:
            scheme, s = s.split("://", 1)
            scheme = (scheme or "http").lower()
        user = pwd = host = port = ""

        def looks_host(x: str) -> bool:
            if ":" not in x:
                return False
            h = x.rsplit(":", 1)[0]
            return ("." in h) or h.lower() == "localhost"

        if "@" in s:
            left, right = s.split("@", 1)
            if looks_host(left) and not looks_host(right):
                host, port = left.rsplit(":", 1)
                if ":" in right:
                    user, pwd = right.split(":", 1)
                else:
                    user = right
            else:
                if ":" in left:
                    user, pwd = left.split(":", 1)
                else:
                    user = left
                host, port = right.rsplit(":", 1)
        else:
            parts = s.split(":")
            if len(parts) == 2:
                host, port = parts
            elif len(parts) == 4:
                if looks_host(f"{parts[0]}:{parts[1]}") or "." in parts[0]:
                    host, port, user, pwd = parts[0], parts[1], parts[2], parts[3]
                elif looks_host(f"{parts[2]}:{parts[3]}") or "." in parts[2]:
                    user, pwd, host, port = parts[0], parts[1], parts[2], parts[3]
                elif parts[1].isdigit() and not parts[3].isdigit():
                    host, port, user, pwd = parts[0], parts[1], parts[2], parts[3]
                else:
                    user, pwd, host, port = parts[0], parts[1], parts[2], parts[3]
            else:
                return None
        host, port = host.strip(), port.strip()
        if not host or not port.isdigit():
            return None
        server = f"{scheme}://{host}:{port}"
        url = f"{scheme}://{user}:{pwd}@{host}:{port}" if user else server
        return {"server": server, "username": user, "password": pwd, "url": url}

    def __detect_geo(self, proxy: str, log=None) -> dict:
        """通过出口 IP 查时区/国家，用于浏览器时区对齐（走代理或直连均可）"""
        try:
            r = requests.get(
                "http://ip-api.com/json/?fields=status,countryCode,timezone,query",
                proxies={"http": proxy, "https": proxy} if proxy else None,
                timeout=15,
            )
            data = r.json() if r.status_code == 200 else {}
            if data.get("status") == "success":
                return {"timezone": data.get("timezone") or "",
                        "country": data.get("countryCode") or "",
                        "ip": data.get("query") or ""}
        except Exception as e:
            if log:
                log(f"出口 IP 探测失败（忽略）: {e}")
        return {}

    def __req_proxies(self) -> Optional[dict]:
        """仅 GitHub API 备用方案使用代理；浏览器与站点接口默认直连"""
        p = self.__parse_proxy(self._proxy) if self._proxy else None
        if not p:
            return None
        return {"http": p["url"], "https": p["url"]}

    def __discord_proxies(self) -> Optional[dict]:
        """Discord 接口在国内常被墙：优先用插件代理配置，其次容器 PROXY_HOST"""
        p = self.__parse_proxy(self._proxy or os.environ.get("PROXY_HOST") or "")
        if not p:
            return None
        return {"http": p["url"], "https": p["url"]}

    def __discord_login(self) -> Optional[str]:
        """Discord OAuth 纯 HTTP 登录，成功返回新 session_token

        流程与 eooce/Auto-Renew-Bothosting 的 discord_authorize 一致：
        1. GET /login/discord 从 302 Location 提取 state
        2. POST Discord OAuth authorize 拿回调 location
        3. GET 回调地址捕获 Set-Cookie session_token
        """
        try:
            # 1. 获取 state
            r1 = requests.get(DISCORD_LOGIN_URL, headers={"User-Agent": USER_AGENT},
                              timeout=30, allow_redirects=False)
            if r1.status_code not in (301, 302, 303, 307):
                logger.error(f"Bot-Hosting Discord 登录页异常: HTTP {r1.status_code}")
                return None
            location = r1.headers.get("Location", "")
            m = re.search(r"[?&]state=([^&]+)", location)
            if not m:
                logger.error(f"未能从跳转地址解析 state: {location}")
                return None
            state = m.group(1)

            # 2. Discord 侧授权
            import urllib.parse
            query = urllib.parse.urlencode({
                "client_id": DISCORD_CLIENT_ID,
                "response_type": "code",
                "redirect_uri": f"{BASE_URL}/login",
                "scope": "identify email guilds",
                "state": state,
            })
            r2 = requests.post(
                f"{DISCORD_AUTHORIZE_API}?{query}",
                headers={
                    "User-Agent": USER_AGENT,
                    "Authorization": self._discord_token,
                    "Content-Type": "application/json",
                    "Origin": "https://discord.com",
                    "Referer": f"{DISCORD_AUTHORIZE_API}?{query}",
                    "x-discord-locale": "zh-CN",
                },
                json={
                    "permissions": "0",
                    "authorize": True,
                    "integration_type": 0,
                    "location_context": {
                        "guild_id": "10000",
                        "channel_id": "10000",
                        "channel_type": 10000,
                    },
                },
                proxies=self.__discord_proxies(),
                timeout=30,
            )
            if r2.status_code != 200:
                logger.error(f"Discord OAuth 授权失败: HTTP {r2.status_code} - {r2.text[:200]}")
                return None
            callback = r2.json().get("location", "")
            if not callback:
                logger.error(f"Discord 授权响应缺少 location: {r2.text[:200]}")
                return None

            # 3. 回调捕获 session_token
            sess = requests.Session()
            sess.headers.update({"User-Agent": USER_AGENT})
            r3 = sess.get(callback, timeout=30)
            if "/error/banned" in r3.url:
                logger.error("Bot-Hosting 账号已被封禁")
                return None
            token = sess.cookies.get("session_token")
            if not token:
                logger.error(f"回调后未捕获 session_token，最终 URL: {r3.url}")
                return None
            return token
        except Exception as e:
            logger.error(f"Discord OAuth 登录异常: {e}")
            return None

    # ------------------------------------------------------------------
    # 通知
    # ------------------------------------------------------------------

    def __notify_result(self, result: dict):
        """按策略推送通知；silent 结果（已单独发过通知）直接跳过"""
        if result.get("silent"):
            return
        self._notify_message(result.get("title") or "执行完成",
                             result.get("detail") or "",
                             failure=not result.get("success"),
                             expiry=result.get("expiry"))

    def _notify_message(self, title: str, text: str, failure: bool = False,
                        expiry: str = ""):
        """拼接通知文案并推送（MP 消息渠道，含企业微信），并按通知策略过滤"""
        if self._notify == NOTIFY_OFF:
            return
        if self._notify == NOTIFY_FAILURE and not failure:
            return
        lines = ["Bot-Hosting 自动续期通知", ""]
        lines.append(("❌ " if failure else "✅ ") + title)
        if self._email:
            lines.append(f"👤 账户: {self.__mask_email(self._email)}")
        if expiry:
            lines.append(f"📅 到期时间: {expiry}")
        if text:
            lines.append("")
            lines.append(text)
        lines.append(f"⏱️ 执行时间: {self.__now_str()}")
        self.post_message(
            mtype=NotificationType.Plugin,
            title="Bot-Hosting 自动续期",
            text="\n".join(lines),
        )

    @staticmethod
    def __mask_email(email: str) -> str:
        """邮箱脱敏"""
        if "@" in email:
            name, domain = email.split("@", 1)
            if len(name) > 4:
                return f"{name[:2]}****{name[-2:]}@{domain}"
            return email
        return email[:2] + "****"

    # ------------------------------------------------------------------
    # 工具
    # ------------------------------------------------------------------

    @staticmethod
    def __now_str() -> str:
        return datetime.now(CN_TZ).strftime("%Y-%m-%d %H:%M:%S")

    @staticmethod
    def __parse_time(value: str) -> Optional[datetime]:
        """解析 ISO 时间或账单页日期（YYYY/MM/DD）"""
        if not value:
            return None
        v = value.strip()
        try:
            if v.endswith("Z"):
                v = v[:-1] + "+00:00"
            dt = datetime.fromisoformat(v)
            return dt if dt.tzinfo else dt.replace(tzinfo=CN_TZ)
        except ValueError:
            pass
        for fmt in ("%Y/%m/%d", "%m/%d/%Y", "%Y-%m-%d"):
            try:
                return datetime.strptime(v, fmt).replace(tzinfo=CN_TZ)
            except ValueError:
                continue
        return None

    @staticmethod
    def __fmt_dt(dt: datetime) -> str:
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(CN_TZ).strftime("%Y-%m-%d %H:%M")

    # ------------------------------------------------------------------
    # 页面
    # ------------------------------------------------------------------

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        """配置页面"""
        return [
            {
                "component": "VForm",
                "content": [
                    # 启用 / 自动续期
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [{
                                    "component": "VSwitch",
                                    "props": {"model": "enabled", "label": "启用插件"},
                                }]
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [{
                                    "component": "VSwitch",
                                    "props": {
                                        "model": "renew_attempt",
                                        "label": "自动续期（关闭则仅监控）",
                                    },
                                }]
                            },
                        ]
                    },
                    # session_token / discord_token
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "session_token",
                                        "label": "Session Token（可选，账号密码优先）",
                                        "placeholder": "浏览器 Cookie 中的 session_token",
                                    },
                                }]
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "discord_token",
                                        "label": "Discord Token（可选，失效自动换新）",
                                        "placeholder": "Discord 账户令牌，session 失效时备用登录",
                                    },
                                }]
                            },
                        ]
                    },
                    # 邮箱 / 密码
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "email",
                                        "label": "账户邮箱（账号密码登录必填）",
                                        "placeholder": "your@email.com",
                                    },
                                }]
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "password",
                                        "label": "账户密码（优先于 Session Token）",
                                        "placeholder": "登录密码，填入后每次自动登录",
                                        "type": "password",
                                    },
                                }]
                            },
                        ]
                    },
                    # 登录方式优先级
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [{
                                    "component": "VSelect",
                                    "props": {
                                        "model": "login_priority",
                                        "label": "登录方式优先级（session_token 失效时）",
                                        "items": [
                                            {"title": "账号密码优先（默认）", "value": LOGIN_PRIORITY_PASSWORD},
                                            {"title": "Discord Token 优先", "value": LOGIN_PRIORITY_DISCORD},
                                        ],
                                    },
                                }]
                            },
                        ]
                    },
                    # cron
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "cron",
                                        "label": "执行周期（cron）",
                                        "placeholder": "0 8 * * *（默认每天 8 点）",
                                    },
                                }]
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [{
                                    "component": "VSwitch",
                                    "props": {
                                        "model": "use_seleniumbase",
                                        "label": "使用 SeleniumBase（需 pip install seleniumbase）",
                                        "placeholder": "对齐原项目：CDP Mode + chromium_arg --disable-dev-shm-usage；异常时回退 Playwright",
                                    },
                                }]
                            },
                        ]
                    },
                    # 续期方式
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [{
                                    "component": "VSelect",
                                    "props": {
                                        "model": "renew_mode",
                                        "label": "续期方式",
                                        "items": [
                                            {"title": "先插件续期，失败转 Action", "value": RENEW_MODE_BOTH},
                                            {"title": "直接走 GitHub Action", "value": RENEW_MODE_ACTION},
                                            {"title": "仅插件浏览器续期", "value": RENEW_MODE_PLUGIN},
                                        ],
                                    },
                                }]
                            },
                        ]
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "gh_token",
                                        "label": "GitHub PAT（Actions 读写权限）",
                                        "placeholder": "github_pat_xxx 或 ghp_xxx",
                                        "type": "password",
                                    },
                                }]
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "gh_repo",
                                        "label": "GitHub 仓库",
                                        "placeholder": "owner/repo",
                                    },
                                }]
                            },
                        ]
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "gh_workflow",
                                        "label": "工作流文件名",
                                        "placeholder": "renew.yml",
                                    },
                                }]
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "gh_ref",
                                        "label": "分支",
                                        "placeholder": "main",
                                    },
                                }]
                            },
                        ]
                    },
                    # 代理（可选）
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "proxy",
                                        "label": "代理（可选，GitHub API 与 Discord 登录用）",
                                        "placeholder": "http://user:pass@host:port，留空时 Discord 登录使用容器 PROXY_HOST",
                                    },
                                }]
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "browser_proxy",
                                        "label": "浏览器代理（可选，过 Cloudflare 用）",
                                        "placeholder": "支持 b2proxy 四种格式粘贴：host:port:user:pass / user:pass:host:port / "
                                                       "user:pass@host:port / host:port@user:pass，也支持 http://user:pass@host:port；留空直连",
                                    },
                                }]
                            },
                        ]
                    },
                    # 通知策略
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [{
                                    "component": "VSelect",
                                    "props": {
                                        "model": "notify",
                                        "label": "通知策略",
                                        "items": [
                                            {"title": "每次执行都通知", "value": NOTIFY_ALWAYS},
                                            {"title": "仅失败时通知", "value": NOTIFY_FAILURE},
                                            {"title": "关闭通知", "value": NOTIFY_OFF},
                                        ],
                                    },
                                }]
                            },
                        ]
                    },
                    # 手动续期定时提醒
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [{
                                    "component": "VSwitch",
                                    "props": {
                                        "model": "manual_remind",
                                        "label": "手动续期定时提醒（独立开关）",
                                    },
                                }]
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "manual_remind_cron",
                                        "label": "提醒检查周期（Cron）",
                                        "placeholder": "0 */6 * * * （每 6 小时检查一次）",
                                    },
                                }]
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "manual_remind_hours",
                                        "label": "提前提醒（小时）",
                                        "placeholder": "24（到期前 24 小时内开始提醒，已过期也会提醒）",
                                    },
                                }]
                            },
                        ]
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [{
                                    "component": "VAlert",
                                    "props": {
                                        "type": "info",
                                        "variant": "tonal",
                                        "text": "手动续期提醒：独立于上方「通知策略」和自动续期任务（即使「通知策略」选了仅失败通知或关闭通知，提醒开关开启时仍会推送）。"
                                        "按检查周期查询账单页到期时间，进入提前提醒窗口或已过期时推送通知（附账单页链接）；"
                                        "续期成功后到期时间延后会自动停止提醒。到期时间查询失败（如登录失效、网络异常）时每天最多提醒一次，避免刷屏。",
                                    },
                                }]
                            },
                        ]
                    },
                    # 立即执行一次
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [{
                                    "component": "VSwitch",
                                    "props": {
                                        "model": "onlyonce",
                                        "label": "立即执行一次",
                                        "placeholder": "开启并保存后立即执行一次（执行完自动关闭，用于验证配置）",
                                    },
                                }]
                            },
                        ]
                    },
                    # 说明
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [{
                                    "component": "VAlert",
                                    "props": {
                                        "type": "info",
                                        "variant": "tonal",
                                        "text": "登录优先使用 Session Token（免登录页人机验证），token 失效/未填时才用账户邮箱+密码登录（登录页也过 Turnstile），无密码时可走 Discord OAuth 换新。"
                                        "每天定时检查：距到期不足 24 小时才执行续期，先用 Chromium 模拟点击「Renew free plan」（容器内有 Xvfb 时用有头模式 + xdotool 真实点击，"
                                        "需镜像支持 xvfb/xdotool，建议 apk add xvfb xdotool），通过 Turnstile 后点「Renew for 4 days」。"
                                        "续期方式可选：先插件续期、失败转 Action（默认）；直接走 GitHub Action（跳过插件浏览器）；仅插件浏览器续期（失败不转 Action）。"
                                        "转 Action 时通过 GitHub API 触发，触发成功后插件立即结束（不再轮询监听），Action 执行结果由 Action 仓库自行推送企业微信。"
                                        "浏览器与站点接口一律直连（家用网络干净，代理节点反而容易被 Cloudflare 风控）；代理只供 GitHub API 触发 Action 时使用，留空则直连。"
                                        "GitHub PAT 需 Actions 读写权限（细粒度：Actions Read and write；经典：repo + workflow）。"
                                        "首次运行会自动下载 Chromium（约 150MB），保存在 /config/.playwright。"
                                        "容器必须能访问 bot-hosting.net、challenges.cloudflare.com 和 api.github.com。"
                                        "若 Playwright 仍被 Cloudflare 拦截，可在容器内 pip install seleniumbase 并执行 "
                                        "seleniumbase install chromedriver，再开启「使用 SeleniumBase」，走 uc 模式（需填邮箱+密码）。"
                                        "修改配置后可开启「立即执行一次」验证，结果按通知策略推送。",
                                    },
                                }]
                            },
                        ]
                    },
                ]
            }
        ], {
            "enabled": False,
            "session_token": "",
            "discord_token": "",
            "email": "",
            "password": "",
            "cron": "0 8 * * *",
            "notify": NOTIFY_ALWAYS,
            "renew_attempt": True,
            "proxy": "",
            "browser_proxy": "",
            "renew_mode": RENEW_MODE_BOTH,
            "gh_token": "",
            "gh_repo": "Cxquang/Auto-Renew-Bothosting",
            "gh_workflow": "renew.yml",
            "gh_ref": "main",
            "onlyonce": False,
            "use_seleniumbase": False,
            "login_priority": LOGIN_PRIORITY_PASSWORD,
            "manual_remind": True,
            "manual_remind_cron": DEFAULT_REMIND_CRON,
            "manual_remind_hours": DEFAULT_REMIND_HOURS,
        }

    def get_page(self) -> List[dict]:
        """详情页：状态展示 + 立即执行按钮"""
        if not self.get_state():
            return [{
                "component": "VAlert",
                "props": {"type": "warning", "variant": "tonal",
                          "text": "插件未启用或未配置登录信息，请先在配置中填写账户邮箱+密码（推荐）或 session_token"}
            }]
        r = self._last_result or self.get_data("last_result") or {}
        # 状态字段
        attrs = [
            {"component": "VCol", "props": {"cols": 6, "md": 3}, "content": [
                {"component": "VStat", "props": {"name": "上次结果", "value": r.get("title") or "未执行"}}
            ]},
            {"component": "VCol", "props": {"cols": 6, "md": 3}, "content": [
                {"component": "VStat", "props": {"name": "到期时间", "value": r.get("expiry") or "—"}}
            ]},
            {"component": "VCol", "props": {"cols": 6, "md": 3}, "content": [
                {"component": "VStat", "props": {"name": "上次执行", "value": r.get("time") or "—"}}
            ]},
            {"component": "VCol", "props": {"cols": 6, "md": 3}, "content": [
                {"component": "VStat", "props": {"name": "执行周期", "value": self._cron or "—"}}
            ]},
        ]
        content = [
            {"component": "VRow", "content": attrs},
        ]
        remind = self._last_remind or self.get_data("last_remind") or {}
        if self._manual_remind:
            remind_text = (f"手动续期提醒：已开启（检查周期 {self._manual_remind_cron}，"
                           f"到期前 {self._manual_remind_hours} 小时内或已过期时推送）")
            if remind.get("time"):
                remind_text += f"\n最近检查：{remind.get('time')} · {remind.get('title') or '—'}"
                if remind.get("detail"):
                    remind_text += f"（{remind.get('detail')}）"
        else:
            remind_text = "手动续期提醒：未开启"
        content.append({
            "component": "VAlert",
            "props": {"type": "info", "variant": "tonal", "text": remind_text},
        })
        if r.get("detail"):
            content.append({
                "component": "VAlert",
                "props": {
                    "type": "error" if not r.get("success") else "success",
                    "variant": "tonal",
                    "text": str(r.get("detail"))[:500],
                }
            })
        content.append({
            "component": "VRow",
            "content": [{
                "component": "VCol",
                "props": {"cols": 12},
                "content": [{
                    "component": "VBtn",
                    "props": {
                        "color": "primary",
                        "block": True,
                        "text": "立即续期",
                    },
                    "events": {
                        "click": {
                            "api": "plugin/BotHostingRenew/run",
                            "method": "get",
                        }
                    },
                }],
            }],
        })
        return [{
            "component": "VCard",
            "props": {"title": "Bot-Hosting 续期状态"},
            "content": content,
        }]

    def stop_service(self):
        """退出插件"""
        pass
