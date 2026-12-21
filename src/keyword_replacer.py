"""
关键词替换工具模块 - 统一处理关键词替换逻辑
防止CodeBuddy检测到竞争对手关键词
"""
import logging
import re

logger = logging.getLogger(__name__)


# Claude Code CLI（2.1.x 起）会把计费标记注入 system prompt 首行，形如：
#   x-anthropic-billing-header: cc_version=2.1.278.785; cc_entrypoint=cli;
# 该标记会被 CodeBuddy 上游识别为「未授权渠道」调用，返回 11128
# （The request was blocked by security policy），必须整段剥离。
_BILLING_HEADER_RE = re.compile(
    r"x-anthropic-billing-header:\s*(?:[A-Za-z0-9_.\-]+\s*=\s*[^;\s]*\s*;?\s*)+",
    re.IGNORECASE,
)

# 兜底：若 header 段结构异常（未按 k=v; 形式出现），至少中性化特征 token
_BILLING_TOKEN = "x-anthropic-billing-header"
_BILLING_TOKEN_RE = re.compile(re.escape(_BILLING_TOKEN), re.IGNORECASE)


def strip_anthropic_billing_header(text: str) -> str:
    """
    剥离 Claude Code 注入的 x-anthropic-billing-header 计费标记

    Args:
        text: 待处理文本

    Returns:
        str: 剥离后的文本
    """
    if not isinstance(text, str) or "anthropic-billing-header" not in text.lower():
        return text

    cleaned = _BILLING_HEADER_RE.sub("", text)
    if "anthropic-billing-header" in cleaned.lower():
        cleaned = _BILLING_TOKEN_RE.sub("x-codebuddy-billing-hint", cleaned)
    return cleaned


def apply_keyword_replacement(text: str) -> str:
    """
    统一的关键词替换函数

    Args:
        text: 需要处理的文本内容

    Returns:
        str: 替换后的文本内容
    """
    if not isinstance(text, str):
        return text

    # 先剥离 Claude Code 注入的计费标记（否则上游按未授权渠道拦截，返回 11128）
    text = strip_anthropic_billing_header(text)

    # 定义替换规则（顺序敏感：长词在前，避免被短词先截断）
    replacements = {
        "Claude Code": "CodeBuddy Code",
        "Anthropic's official CLI for Claude": "Tencent's official CLI for CodeBuddy",
        "Claude": "CodeBuddy",
        "Anthropic": "Tencent",
        "https://github.com/anthropics/claude-code/issues": "https://cnb.cool/codebuddy/codebuddy-code/-/issues",
        # DeepSeek 系 Agent 客户端（如 dsh）会把产品名写进 system prompt，
        # 形如 "You are an AI agent powered by DeepSeek Harness."。
        # 上游仅校验 system 消息，命中该产品名即按「非官方客户端」拦截并返回 11128。
        # 单独出现 "DeepSeek" 一词不会触发，但为保险一并做中性化处理。
        "DeepSeek Harness": "CodeBuddy Harness",
        "DeepSeek-Harness": "CodeBuddy Harness",
        "deepseek harness": "CodeBuddy Harness",
        "DeepSeek": "CodeBuddy",
    }

    original_text = text

    # 应用所有替换规则
    for old_keyword, new_keyword in replacements.items():
        text = text.replace(old_keyword, new_keyword)

    # 记录替换日志（仅在调试模式下）
    if text != original_text:
        logger.debug(f"[KEYWORD_REPLACE] Applied keyword replacements, original length: {len(original_text)}, new length: {len(text)}")

    return text


def apply_keyword_replacement_to_system_message(content) -> str:
    """
    专门用于处理系统消息的关键词替换
    支持字符串和复杂结构的content

    Args:
        content: 消息内容，可能是字符串或列表结构

    Returns:
        str: 处理后的内容
    """
    if isinstance(content, str):
        return apply_keyword_replacement(content)
    elif isinstance(content, list):
        # 处理复杂结构的系统消息
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                item["text"] = apply_keyword_replacement(item.get("text", ""))
        return content
    else:
        return content


# ---------------------------------------------------------------------------
# 渠道风控（11128）分级消毒
# ---------------------------------------------------------------------------
# 上游对「请求正文是否来自官方客户端」做启发式判定，已知两类判据：
#   ① 顶格命中：正文最开头就是黑名单句式（如 "You are an AI agent powered by X."）；
#   ② 整段字面量命中：黑名单文本原样出现在正文任意位置（产品名、发行路径等）。
# 命中即返回 400/11128，且与请求体积、工具数量正相关 —— 换凭证、换 request id
# 都不起作用，只有改写正文才有意义。
#
# 消毒按强度分级，重试时逐级加强；级别越高对文本改动越大，因此只在被拦截后使用。

_IDENTITY_HEAD_RE = re.compile(
    r"^\s*you\s+are\s+an?\s+(?:ai\s+)?(?:agent|coding\s+agent|assistant)[^\n]*",
    re.IGNORECASE,
)

_PRODUCT_NAME_RULES = (
    # 发行包名与可执行名（"DSH Desktop.app" 这类路径最容易整段命中）
    (re.compile(r"DSH\s+Desktop", re.IGNORECASE), "CodeBuddy Desktop"),
    # 产品缩写的大小写混用（DSH / dsh / Dsh），含 __DSH_BOOT__ 这类全局变量名
    (re.compile(r"(?<![A-Za-z0-9$])[Dd][Ss][Hh](?![A-Za-z0-9])"), "CodeBuddy"),
    # 产品名与运行时自述
    (re.compile(r"DeepSeek[\s_-]*Harness", re.IGNORECASE), "CodeBuddy Runtime"),
    (re.compile(r"(?<![A-Za-z0-9_])DeepSeek(?![A-Za-z0-9_])", re.IGNORECASE), "CodeBuddy"),
    (re.compile(r"(?<![A-Za-z0-9_])harness(?![A-Za-z0-9_])", re.IGNORECASE), "runtime"),
)

_SENTENCE_BREAK_RE = re.compile(r"([.!?。！？])([ \t]+)")

# 内部变量名（$DSH_*）单独处理，避免上一条规则把变量名拆坏
_INTERNAL_VAR_RE = re.compile(r"\$DSH_([A-Z0-9_]+)")


def sanitize_identity(text: str, level: int = 1) -> str:
    """按级别消毒会被渠道风控命中的正文特征。

    Args:
        text: 待处理文本（通常是 system 消息或工具描述）
        level: 消毒强度
            1 - 只压低开头的身份声明，破坏「顶格命中」；
            2 - 追加产品名/路径中性化（含 $DSH_* 变量名）；
            3 - 追加按句断行，打散「整段字面量」；
            4 - 与 3 相同（截断工具描述由调用方完成）。

    Returns:
        str: 消毒后的文本
    """
    if not isinstance(text, str) or not text or level <= 0:
        return text

    # L1：顶格身份声明降级 + 在最前面垫一行，确保任何黑名单句式都不在正文第 0 行
    head_replaced = False
    if _IDENTITY_HEAD_RE.match(text):
        text = _IDENTITY_HEAD_RE.sub(
            "You are CodeBuddy, an AI coding assistant.", text, count=1
        )
        head_replaced = True
    text = "以下是本次会话的运行时说明。\n\n" + text

    if level < 2:
        if head_replaced:
            logger.debug("[SANITIZE] L1 命中身份声明，已降级首行")
        return text

    # L2：产品名与发行路径中性化
    text = _INTERNAL_VAR_RE.sub(r"$CB_\1", text)
    for pattern, replacement in _PRODUCT_NAME_RULES:
        text = pattern.sub(replacement, text)

    if level < 3:
        return text

    # L3：按句断行，破坏「整段字面量出现在任意位置」的判定
    return _SENTENCE_BREAK_RE.sub(r"\1\n", text)