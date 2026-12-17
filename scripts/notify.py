# -*- coding: utf-8 -*-
"""多通道推送：钉钉 / 飞书 / 企业微信机器人 / 企业微信应用 / 邮件

所有凭据均从环境变量读取（GitHub Actions 的 Secrets 或本地 .env），
代码内不含任何硬编码密钥。

已配置的通道都会被推送；未配置的自动跳过。
"""
import os
import sys
import json
import time
import hmac
import base64
import hashlib
import urllib.parse
import urllib.request
import urllib.error
import smtplib
import re
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.header import Header

CST = __import__("datetime").timezone(__import__("datetime").timedelta(hours=8))


def _env(k, d=""):
    return os.getenv(k, d).strip()


def _load_dotenv():
    """本地运行时自动读取 .env；已存在的环境变量优先（Actions Secrets 不受影响）。"""
    try:
        here = os.path.dirname(os.path.abspath(__file__))
    except NameError:          # 被 exec/内联执行时没有 __file__
        here = os.getcwd()
    for base in (here, os.path.dirname(here), os.path.dirname(os.path.dirname(here))):
        fp = os.path.join(base, ".env")
        if os.path.isfile(fp):
            try:
                with open(fp, encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line or line.startswith("#") or "=" not in line:
                            continue
                        if line.startswith("export "):
                            line = line[7:]
                        k, _, v = line.partition("=")
                        k, v = k.strip(), v.strip().strip('"').strip("'")
                        if k and k not in os.environ:
                            os.environ[k] = v
            except Exception:
                pass
            return


_load_dotenv()


def _post(url, payload, timeout=30):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=body,
        headers={"Content-Type": "application/json;charset=utf-8"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def _trunc_bytes(s, limit):
    """按字节截断（中文占 3 字节，不能按字符数截，否则仍会超限）。

    截断后丢掉末尾可能被切半个的 UTF-8 字符，避免乱码。
    """
    b = s.encode("utf-8")
    if len(b) <= limit:
        return s
    suffix = "\n\n…（内容过长已截断，完整数据请访问网站）"
    suffix_b = suffix.encode("utf-8")
    budget = max(0, limit - len(suffix_b))
    cut = b[:budget]
    # 回退到最近的完整字符边界
    for _ in range(4):
        try:
            return cut.decode("utf-8") + suffix
        except UnicodeDecodeError:
            cut = cut[:-1]
    return cut.decode("utf-8", "ignore") + suffix


def md_to_text(md):
    """markdown → 纯文本（邮件正文 / 飞书兜底用）"""
    t = re.sub(r"^#+\s*", "", md, flags=re.M)
    t = re.sub(r"\*\*(.+?)\*\*", r"\1", t)
    t = re.sub(r"\[(.+?)\]\((.+?)\)", r"\1 (\2)", t)
    t = re.sub(r"^\s*[-*]\s*", "· ", t, flags=re.M)
    return t.strip()


def md_to_html(md):
    """markdown → 简单 HTML（邮件正文）"""
    esc = md.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    lines = []
    for ln in esc.split("\n"):
        s = ln.rstrip()
        if s.startswith("### "):
            lines.append("<h3>%s</h3>" % s[4:])
        elif s.startswith("## "):
            lines.append("<h2>%s</h2>" % s[3:])
        elif s.startswith("# "):
            lines.append("<h1>%s</h1>" % s[2:])
        elif re.match(r"^\s*[-*]\s+", s):
            lines.append("<li>%s</li>" % re.sub(r"^\s*[-*]\s+", "", s))
        elif not s.strip():
            lines.append("")
        else:
            lines.append("<p>%s</p>" % s)
    html = "\n".join(lines)
    html = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", html)
    html = re.sub(r"\[(.+?)\]\((.+?)\)", r'<a href="\2">\1</a>', html)
    html = re.sub(r"`(.+?)`", r"<code>\1</code>", html)
    return ("<div style='font-family:-apple-system,BlinkMacSystemFont,"
            "\"PingFang SC\",\"Microsoft YaHei\",sans-serif;font-size:14px;"
            "line-height:1.7;color:#222'>%s</div>" % html)


# ───────────────────────── 钉钉 ─────────────────────────
def send_dingtalk(title, md):
    webhook = _env("DINGTALK_WEBHOOK")
    if not webhook:
        return None
    secret = _env("DINGTALK_SECRET")
    url = webhook
    if secret:
        ts = str(round(time.time() * 1000))
        sign = urllib.parse.quote_plus(base64.b64encode(
            hmac.new(secret.encode(), ("%s\n%s" % (ts, secret)).encode(),
                     hashlib.sha256).digest()))
        url = "%s&timestamp=%s&sign=%s" % (url, ts, sign)
    try:
        res = _post(url, {"msgtype": "markdown",
                          "markdown": {"title": title[:64], "text": md}})
        ok = res.get("errcode") == 0
        return ok, "errcode=%s %s" % (res.get("errcode"), res.get("errmsg"))
    except urllib.error.HTTPError as e:
        return False, "HTTP %s %s" % (e.code, e.read().decode("utf-8", "ignore")[:150])
    except Exception as e:
        return False, str(e)


# ───────────────────────── 飞书 ─────────────────────────
def _feishu_sign(secret):
    # 飞书：待签串 = timestamp + "\n" + secret，HMAC-SHA256 的 key 为空
    ts = str(int(time.time()))
    sign = base64.b64encode(hmac.new(
        ("%s\n%s" % (ts, secret)).encode("utf-8"),
        b"", hashlib.sha256).digest()).decode("utf-8")
    return ts, sign


def send_feishu(title, md):
    webhook = _env("FEISHU_WEBHOOK")
    if not webhook:
        return None
    payload = {
        "msg_type": "interactive",
        "card": {
            "header": {"title": {"tag": "plain_text", "content": title[:64]},
                       "template": "blue"},
            "elements": [{"tag": "div", "text": {"tag": "lark_md", "content": md}}],
        },
    }
    secret = _env("FEISHU_SECRET")
    if secret:
        ts, sign = _feishu_sign(secret)
        payload["timestamp"] = ts
        payload["sign"] = sign
    try:
        res = _post(webhook, payload)
        ok = res.get("code") == 0 or res.get("StatusCode") == 0
        return ok, "code=%s %s" % (res.get("code"), res.get("msg"))
    except urllib.error.HTTPError as e:
        return False, "HTTP %s %s" % (e.code, e.read().decode("utf-8", "ignore")[:150])
    except Exception as e:
        return False, str(e)


# ───────────────────── 企业微信机器人 ─────────────────────
def send_wecom(title, md):
    webhook = _env("WECOM_WEBHOOK")
    if not webhook:
        return None
    LIMIT = 3800                                  # 企微 markdown 上限 4096 字节，留余量
    content = md
    if len(content.encode("utf-8")) > LIMIT:
        content = _trunc_bytes(md_to_text(md), LIMIT)
    try:
        res = _post(webhook, {"msgtype": "markdown",
                              "markdown": {"content": content}})
        ok = res.get("errcode") == 0
        return ok, "errcode=%s %s" % (res.get("errcode"), res.get("errmsg"))
    except urllib.error.HTTPError as e:
        return False, "HTTP %s %s" % (e.code, e.read().decode("utf-8", "ignore")[:150])
    except Exception as e:
        return False, str(e)


# ─────────────────────── 企业微信应用 ───────────────────────
def send_qywx_app(title, md):
    """企业微信「应用」消息推送（区别于上面的群机器人 webhook）。

    凭据来自环境变量 QYWX_AM，五个值以英文逗号分隔：
        corpid,corpsecret,touser,agentid,素材库图片id
    其中 touser 填 @all 或成员 id（多个用 | 分隔）；
    素材库图片 id：
        0 → 图文消息（news，带封面图与跳转链接）
        1 → 纯文本消息（text）

    两步走：先用 corpid/corpsecret 换 access_token，再调用 message/send。
    参考文档：http://note.youdao.com/s/HMiudGkb
    """
    raw = _env("QYWX_AM")
    if not raw:
        return None

    parts = [p.strip() for p in raw.split(",")]
    if len(parts) < 4:
        return False, "QYWX_AM 格式错误，应至少为 corpid,corpsecret,touser,agentid[,图片id]"
    corpid, corpsecret, touser, agentid = parts[:4]
    # 第 5 个值缺省按「图文消息」处理（与社区通用约定一致）
    img_id = parts[4] if len(parts) >= 5 else "0"
    if not (corpid and corpsecret and touser and agentid):
        return False, "QYWX_AM 的 corpid/corpsecret/touser/agentid 不能为空"

    try:
        # 1) 换取 access_token（官方 GET 接口）
        token_url = ("https://qyapi.weixin.qq.com/cgi-bin/gettoken"
                     "?corpid=%s&corpsecret=%s"
                     % (urllib.parse.quote(corpid), urllib.parse.quote(corpsecret)))
        with urllib.request.urlopen(token_url, timeout=30) as r:
            token_res = json.load(r)
        access_token = token_res.get("access_token")
        if not access_token:
            return False, "获取 access_token 失败：errcode=%s %s" % (
                token_res.get("errcode"), token_res.get("errmsg"))

        # 2) 组装消息体：0=图文(news) / 1=纯文本(text)
        send_url = ("https://qyapi.weixin.qq.com/cgi-bin/message/send"
                    "?access_token=%s" % urllib.parse.quote(access_token))
        site = _env("SITE_URL") or "https://xiaoxiaoxiaodeseyixia.github.io/carrier-tariff-site/"
        base = "%s/" % site.rstrip("/")

        agent = int(agentid) if agentid.isdigit() else agentid
        _id = str(img_id).strip()

        if _id == "1":
            # 纯文本消息：content 上限 2048 字节，留余量
            payload = {
                "touser": touser,
                "msgtype": "text",
                "agentid": agent,
                "text": {"content": _trunc_bytes(md_to_text(md), 2000)},
                "safe": "0",
            }
        elif _id == "0":
            # 图文消息（news）：标题 ≤128 字节、描述 ≤512 字节
            # 封面用项目站点自带的 logo，点击跳转到资费站
            payload = {
                "touser": touser,
                "msgtype": "news",
                "agentid": agent,
                "news": {"articles": [{
                    "title": _trunc_bytes(title, 120),
                    "description": _trunc_bytes(md_to_text(md), 480),
                    "url": base,
                    "picurl": base + "logo.png",
                }]},
                "safe": "0",
            }
        else:
            # 填了真实素材库图片 media_id：发 mpnews（封面用素材库图片）
            payload = {
                "touser": touser,
                "msgtype": "mpnews",
                "agentid": agent,
                "mpnews": {"articles": [{
                    "title": _trunc_bytes(title, 120),
                    "thumb_media_id": _id,
                    "author": "资费监控",
                    "content_source_url": base,
                    "content": md_to_html(md),
                    "digest": _trunc_bytes(md_to_text(md), 100),
                }]},
                "safe": "0",
            }

        res = _post(send_url, payload)
        ok = res.get("errcode") == 0
        return ok, "errcode=%s %s" % (res.get("errcode"), res.get("errmsg"))
    except urllib.error.HTTPError as e:
        return False, "HTTP %s %s" % (e.code, e.read().decode("utf-8", "ignore")[:150])
    except Exception as e:
        return False, str(e)


# ───────────────────────── 邮件 ─────────────────────────
def send_email(title, md):
    host = _env("SMTP_HOST")
    user = _env("SMTP_USER")
    to = _env("MAIL_TO")
    if not (host and user and to):
        return None
    pwd = _env("SMTP_PASS")
    port = int(_env("SMTP_PORT", "465") or 465)
    sender = _env("MAIL_FROM") or user
    name = _env("MAIL_FROM_NAME", "资费监控")

    msg = MIMEMultipart("alternative")
    msg["Subject"] = Header(title, "utf-8")
    msg["From"] = Header("%s <%s>" % (name, sender), "utf-8")
    msg["To"] = to
    msg.attach(MIMEText(md_to_text(md), "plain", "utf-8"))
    msg.attach(MIMEText(md_to_html(md), "html", "utf-8"))

    addrs = [a.strip() for a in to.replace(";", ",").split(",") if a.strip()]
    try:
        if port == 465:
            s = smtplib.SMTP_SSL(host, port, timeout=30)
        else:
            s = smtplib.SMTP(host, port, timeout=30)
            s.starttls()
        s.login(user, pwd)
        s.sendmail(sender, addrs, msg.as_string())
        s.quit()
        return True, "已发送给 %d 个收件人" % len(addrs)
    except Exception as e:
        return False, str(e)


CHANNELS = [
    ("钉钉", "DINGTALK_WEBHOOK", send_dingtalk),
    ("飞书", "FEISHU_WEBHOOK", send_feishu),
    ("企业微信", "WECOM_WEBHOOK", send_wecom),
    ("企业微信应用", "QYWX_AM", send_qywx_app),
    ("邮件", "SMTP_HOST", send_email),
]


def send_all(title, md, verbose=True):
    """向所有已配置通道推送，返回 [(通道, 成功?, 说明)]"""
    results = []
    for name, envkey, fn in CHANNELS:
        try:
            r = fn(title, md)
        except Exception as e:
            r = (False, "异常: %s" % e)
        if r is None:
            if verbose:
                print("  ⏭  %s：未配置（%s 为空），跳过" % (name, envkey))
            continue
        ok, note = r
        results.append((name, ok, note))
        if verbose:
            print("  %s %s：%s" % ("✅" if ok else "❌", name, note))
    return results


def _cli():
    if "--test" in sys.argv:
        title = "✅ 推送通道配置成功"
        lines = ["## ✅ 配置成功", "",
                 "你的通知通道已成功接入「运营商资费监控」。", "",
                 "**已启用通道**", ""]
        any_ok = False
        for name, envkey, fn in CHANNELS:
            on = bool(_env(envkey))
            lines.append("- %s %s：%s" % ("✅" if on else "⚪", name,
                                          "已配置" if on else "未配置"))
            if on:
                any_ok = True
        lines += ["", "下次资费变化将自动推送到这里。"]
        if not any_ok:
            print("❌ 一个通道都没配置。请在仓库 Secrets 或 .env 里至少填一个。")
            return 1
        res = send_all(title, "\n".join(lines))
        okc = [n for n, ok, _ in res if ok]
        print("\n测试完成：成功 %d / 已配置 %d  %s"
              % (len(okc), len(res), ("（%s）" % "、".join(okc)) if okc else ""))
        return 0 if okc else 1

    # 手动推送：--title / --text / --file
    title, text = "资费变化通知", ""
    if "--title" in sys.argv:
        title = sys.argv[sys.argv.index("--title") + 1]
    if "--text" in sys.argv:
        text = sys.argv[sys.argv.index("--text") + 1]
    if "--file" in sys.argv:
        text = open(sys.argv[sys.argv.index("--file") + 1], encoding="utf-8").read()
    if not text:
        print("用法: notify.py --test | --title 标题 --text 内容 | --file md文件")
        return 1
    send_all(title, text)
    return 0


if __name__ == "__main__":
    sys.exit(_cli())
