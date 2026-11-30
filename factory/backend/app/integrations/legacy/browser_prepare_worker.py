"""Explicit browser preparation through the preserved legacy profile; no collection."""
import argparse
import json
import logging
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from app.integrations.legacy.browser_client import native_browser_class


def preparation_failure(exc, phase):
    # Only known error codes are surfaced; exception strings can contain credentials.
    reasons = {
        "EXISTING_LOCAL_CDP_REQUIRED": "Chrome 调试地址必须使用本机 http://127.0.0.1 和明确端口。请检查原 config.yaml 的 cdp_endpoint。",
        "EXISTING_CHROME_PROFILE_REQUIRED": "原 chrome-profile 目录不存在或配置指向其他目录；请恢复原登录目录，不创建替代 Profile。",
        "CHROME_EXECUTABLE_MISSING": "未找到 Google Chrome；请安装 Chrome 后再次恢复。",
        "TIKTOK_NAVIGATION_ABORTED": "Chrome 中止了 TikTok 页面导航；请检查保留的原 Profile 页面后重试，勿删除登录数据。",
        "CHROME_CDP_UNAVAILABLE": "原 Chrome 未开放本机调试端口；请正常退出使用该 Profile 的 Chrome 窗口后重试，不要删除 Profile 或锁文件。",
    }
    code = str(exc).split(":", 1)[0]
    if "net::ERR_ABORTED" in str(exc):
        code = "TIKTOK_NAVIGATION_ABORTED"
    if code not in reasons:
        code = next((value for value in ("ERR_CONNECTION_CLOSED", "ERR_CONNECTION_RESET", "ERR_CONNECTION_REFUSED", "ERR_NAME_NOT_RESOLVED", "ERR_TIMED_OUT", "ERR_PROXY_CONNECTION_FAILED", "ERR_TUNNEL_CONNECTION_FAILED") if value in str(exc)), "")
        message = "TikTok 页面网络连接失败；请检查本机网络或代理后重试。" if code else "原 Chrome Profile 准备失败；错误类型=" + type(exc).__name__
        code = "TIKTOK_NETWORK_" + code if code else "BROWSER_PREPARE_" + type(exc).__name__.upper()
    else:
        message = reasons[code]
    return {"status": "FAILED", "error_code": code, "message": message, "phase": phase,
            "recovery_hint": "修复上述原因后可直接重试；未执行搜索、下载或付费分析。"}


def inspect_tiktok_page(page):
    url = urlsplit(page.url)
    host = (url.hostname or "").casefold()
    title = page.title()
    body = page.locator("body").inner_text(timeout=5000).strip()
    navigation = page.evaluate("""() => {
        const routes = new Set();
        for (const anchor of document.querySelectorAll('a[href]')) {
            if (!anchor.getClientRects().length) continue;
            const url = new URL(anchor.href, location.href);
            if (url.hostname === location.hostname && ['/foryou', '/following', '/explore', '/live'].includes(url.pathname)) routes.add(url.pathname);
        }
        return {navigation_routes: [...routes], visible_video: [...document.querySelectorAll('video')].some(video => video.getClientRects().length && video.readyState > 0)};
    }""")
    diagnostic = {"page_url": url._replace(query="", fragment="", netloc=host).geturl(), "page_host": host,
        "page_title": " ".join(title.split())[:160], "readable_character_count": len(body),
        "navigation_routes": navigation.get("navigation_routes", []), "visible_video": bool(navigation.get("visible_video"))}
    valid_host = url.scheme == "https" and (host == "tiktok.com" or host.endswith(".tiktok.com"))
    error = any(marker in body.casefold() for marker in ("this site can’t be reached", "this site can't be reached", "err_", "access denied", "无法访问此网站", "site is unavailable"))
    positive = valid_host and "tiktok" in title.casefold() and len(body) >= 40 and not error and (
        len(diagnostic["navigation_routes"]) >= 2 or diagnostic["visible_video"])
    return {**diagnostic, "positive_tiktok_page": positive, "login_page": valid_host and url.path.startswith("/login")}


def prepare(root):
    root = Path(root).resolve()
    sys.path.insert(0, str(root))
    from src.config import load_config
    from src.browser import BrowserClient, LoginRequired, VerificationRequired
    BrowserClient = native_browser_class(BrowserClient)

    config = load_config(root / "config.yaml")
    endpoint = urlsplit(str(config["cdp_endpoint"]))
    profile = (root / Path(config["profile_path"])).resolve()
    if (endpoint.scheme != "http" or endpoint.hostname != "127.0.0.1" or not endpoint.port
            or endpoint.username or endpoint.password or endpoint.query or endpoint.fragment):
        raise ValueError("EXISTING_LOCAL_CDP_REQUIRED")
    if profile != (root / "chrome-profile").resolve() or not profile.is_dir():
        raise ValueError("EXISTING_CHROME_PROFILE_REQUIRED")
    config = {**config, "profile_path": str(profile), "keep_chrome_running": True}
    browser = BrowserClient(config, root, logging.getLogger("factory.browser.prepare"))
    result = {"action": "prepare_tiktok", "profile_path": str(profile), "search_executed": False, "paid_requests": 0}
    page = None
    phase = "chrome_connect"
    try:
        browser.connect()
        phase = "tiktok_navigation"
        page = browser.open("https://www.tiktok.com/")
        result["navigation_retry_count"] = int(getattr(page, "navigation_retry_count", 0))
        phase = "tiktok_page_check"
        diagnostic = inspect_tiktok_page(page)
        hydration_deadline = time.monotonic() + 15
        while (diagnostic["page_host"] in {"tiktok.com", "www.tiktok.com"} and "tiktok" in diagnostic["page_title"].casefold()
                and diagnostic["readable_character_count"] < 40 and not diagnostic["login_page"]
                and not browser._needs_tiktok_login(page) and time.monotonic() < hydration_deadline):
            browser.check_for_verification(page)
            time.sleep(.5)
            diagnostic = inspect_tiktok_page(page)
        browser.check_for_verification(page)
        # TikTok mounts its login overlay after the first readable feed/video DOM.
        # A playable public feed alone is not proof that this profile is logged in.
        if diagnostic["positive_tiktok_page"]:
            for _ in range(4):
                if browser._needs_tiktok_login(page):
                    break
                page.wait_for_timeout(1500)
                browser.check_for_verification(page)
                diagnostic = inspect_tiktok_page(page)
        result.update(diagnostic)
        if diagnostic["login_page"] or browser._needs_tiktok_login(page):
            page.goto("https://www.tiktok.com/login", wait_until="domcontentloaded", timeout=int(config.get("search_timeout_ms", 60000)))
            page.wait_for_timeout(int(config.get("page_wait_ms", 7000)))
            browser.preserve_manual_page(page)
            browser.check_for_verification(page)
            result.update(inspect_tiktok_page(page))
            result.update(status="WAITING_MANUAL", error_code="LOGIN_REQUIRED",
                          message="请在原 Chrome Profile 的 TikTok 登录页完成登录；该页面已保留，未搜索或提交下载")
        elif diagnostic["positive_tiktok_page"]:
            result.update(status="READY", message="TikTok 原 Profile 的真实页面与登录检查通过；主页已保留，未启动采集"
                + ("；首次导航中断已自动恢复" if result.get("navigation_retry_count") else ""))
        else:
            browser.preserve_manual_page(page)
            result.update(status="WAITING_MANUAL", error_code="TIKTOK_PAGE_NOT_CONFIRMED",
                          message="未确认真实 TikTok 可用页面；请检查原 Profile 中保留的页面，未启动采集")
    except VerificationRequired:
        result.update(status="WAITING_MANUAL", error_code="CAPTCHA_REQUIRED",
                      message="请在原 Chrome Profile 的 TikTok 页面手动完成验证码；现有页面已保留，不绕过验证")
    except LoginRequired:
        result.update(status="WAITING_MANUAL", error_code="LOGIN_REQUIRED",
                      message="请在保留的 TikTok 页面手动登录，未启动采集")
    except Exception as exc:
        result.update(preparation_failure(exc, phase))
    finally:
        browser.close()
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--legacy-root", type=Path, required=True)
    parser.add_argument("--result", type=Path, required=True)
    args = parser.parse_args()
    try:
        result = prepare(args.legacy_root)
    except Exception as exc:
        result = {"action": "prepare_tiktok", **preparation_failure(exc, "configuration"),
                  "search_executed": False, "paid_requests": 0}
    temporary = args.result.with_suffix(".part")
    temporary.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    temporary.replace(args.result)
    print(json.dumps({key: result[key] for key in ("action", "status", "search_executed", "paid_requests")}, ensure_ascii=False), flush=True)
    return 0 if result["status"] in {"READY", "WAITING_MANUAL"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
