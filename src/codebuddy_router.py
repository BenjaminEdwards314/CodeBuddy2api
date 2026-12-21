"""
CodeBuddy API Router - 兼容CodeBuddy官方API格式
重构版本 - 优化了代码结构、错误处理和资源管理
"""
import json
import time
import uuid
import secrets
import logging
import asyncio
from typing import Optional, Dict, Any, List, Tuple, AsyncGenerator

import httpx
from fastapi import APIRouter, HTTPException, Depends, Request, Header
from fastapi.responses import StreamingResponse

from .auth import authenticate
from .codebuddy_api_client import codebuddy_api_client
from .codebuddy_token_manager import codebuddy_token_manager
from .usage_stats_manager import usage_stats_manager
from .keyword_replacer import apply_keyword_replacement_to_system_message, sanitize_identity
from .proxy_state import is_enabled as is_proxy_enabled
logger = logging.getLogger(__name__)

router = APIRouter()

# --- 延迟加载配置常量 - 避免循环导入 ---
_codebuddy_api_url: Optional[str] = None
_available_models: Optional[List[str]] = None

# 常见模型别名兼容：兼容部分客户端/用户习惯写法
MODEL_ALIASES = {
    "glm5.4": "glm-5.4",
    "glm5.3": "glm-5.3",
    "glm5.3-flash": "glm-5.3-flash",
    "glm5.2": "glm-5.2",
    "hy4-flash-free": "hy4flash-free",
    "hy4-flash": "hy4flash",
    "deepseek-v4.1": "deepseek-v4.1-flash",
}

def get_codebuddy_api_url(base_url: Optional[str] = None) -> str:
    """延迟加载 CodeBuddy API URL

    base_url 传入时按其拼接（凭证所属区域可能不是配置里的默认区域），
    否则沿用配置端点并缓存。
    """
    if base_url:
        return f"{base_url}/v2/chat/completions"
    global _codebuddy_api_url
    if _codebuddy_api_url is None:
        from config import get_codebuddy_api_endpoint
        _codebuddy_api_url = f"{get_codebuddy_api_endpoint()}/v2/chat/completions"
    return _codebuddy_api_url

def get_available_models_list() -> List[str]:
    """延迟加载可用模型列表"""
    global _available_models
    if _available_models is None:
        from config import get_available_models
        _available_models = get_available_models()
    return _available_models

# --- 配置管理 ---
class SecurityConfig:
    """安全配置管理器"""
    
    @staticmethod
    def get_ssl_verify() -> bool:
        """获取SSL验证设置 - 默认关闭，可通过环境变量启用"""
        import os
        # 默认关闭SSL验证，只有明确设置为true时才启用
        ssl_verify_env = os.getenv("CODEBUDDY_SSL_VERIFY", "false").lower()
        ssl_verify = ssl_verify_env == "true"
        
        if not ssl_verify:
            logger.warning("⚠️  SSL验证已禁用 - 仅在开发环境使用！生产环境请设置 CODEBUDDY_SSL_VERIFY=true")
        
        return ssl_verify

# --- HTTP 客户端配置 ---
HTTP_CLIENT_CONFIG = {
    "verify": SecurityConfig.get_ssl_verify(),
    "timeout": httpx.Timeout(300.0, connect=30.0, read=300.0),
    "limits": httpx.Limits(max_keepalive_connections=4000, max_connections=4000),
    # 不读取系统/环境代理设置：macOS 上残留的系统代理（指向无监听的
    # 127.0.0.1:8080 之类）会被 httpx 默认读取，导致所有上游请求被拒。
    "trust_env": False,
}

# --- 异步安全的 HTTP 客户端池 ---
_http_client_pool: Optional[httpx.AsyncClient] = None
_client_lock = asyncio.Lock()

async def get_http_client() -> httpx.AsyncClient:
    """获取全局 HTTP 客户端池 - 异步安全"""
    global _http_client_pool
    if _http_client_pool is None:
        async with _client_lock:
            # 双重检查锁定模式 - 异步版本
            if _http_client_pool is None:
                _http_client_pool = httpx.AsyncClient(**HTTP_CLIENT_CONFIG)
    return _http_client_pool

async def close_http_client():
    """关闭全局 HTTP 客户端池 - 异步安全"""
    global _http_client_pool
    async with _client_lock:
        if _http_client_pool is not None:
            await _http_client_pool.aclose()
            _http_client_pool = None

# --- 应用生命周期管理 ---
class AppLifecycleManager:
    """应用生命周期管理器 - 处理资源清理"""
    
    @staticmethod
    async def startup():
        """应用启动时的初始化"""
        logger.info("CodeBuddy Router 启动中...")
        # 预热连接池
        await get_http_client()
        logger.info("HTTP 连接池已初始化")
    
    @staticmethod
    async def shutdown():
        """应用关闭时的清理"""
        logger.info("CodeBuddy Router 关闭中...")
        await close_http_client()
        logger.info("资源清理完成")

# 导出生命周期管理器供主应用使用
lifecycle_manager = AppLifecycleManager()

# --- 标准响应头 ---
SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
    "Access-Control-Allow-Headers": "*"
}

# --- 辅助函数 ---

def format_sse_error(message: str, error_type: str = "stream_error") -> str:
    """格式化SSE错误响应"""
    error_data = {
        "error": {
            "message": message,
            "type": error_type
        }
    }
    return f'data: {json.dumps(error_data, ensure_ascii=False)}\n\n'

class OpenAICompatibilityConverter:
    """将CodeBuddy格式转换为OpenAI兼容格式"""

    @staticmethod
    def _compact_delta(delta: Dict[str, Any]) -> Dict[str, Any]:
        """压缩delta字段，移除空值，提升兼容性"""
        if not isinstance(delta, dict):
            return {}

        compacted: Dict[str, Any] = {}
        for key in ("role", "content", "reasoning", "reasoning_content", "refusal", "function_call", "tool_calls"):
            value = delta.get(key)
            if value is None:
                continue
            if isinstance(value, str) and value == "":
                continue
            if isinstance(value, list) and len(value) == 0:
                continue
            compacted[key] = value

        return compacted

    @staticmethod
    def normalize_openai_chunk(chunk_data: Dict[str, Any]) -> Dict[str, Any]:
        """规范化OpenAI chunk，避免空字段导致下游解析异常"""
        if not isinstance(chunk_data, dict):
            return chunk_data

        choices = chunk_data.get("choices")
        if not isinstance(choices, list):
            return chunk_data

        normalized = chunk_data.copy()
        normalized_choices = []
        for choice in choices:
            if not isinstance(choice, dict):
                normalized_choices.append(choice)
                continue

            c = choice.copy()
            delta = c.get("delta")
            if isinstance(delta, dict):
                c["delta"] = OpenAICompatibilityConverter._compact_delta(delta)

            # 非终止块的 finish_reason 规范为 null（而不是空字符串）
            if c.get("finish_reason", None) == "":
                c["finish_reason"] = None

            normalized_choices.append(c)

        normalized["choices"] = normalized_choices
        return normalized
    
    @staticmethod
    def convert_tool_call_id(codebuddy_id: str) -> str:
        """转换工具调用ID格式: tooluse_xxx -> call_xxx"""
        if codebuddy_id.startswith('tooluse_'):
            return f"call_{codebuddy_id[8:]}"
        return codebuddy_id
    
    @staticmethod
    def convert_sse_chunk_to_openai_format(chunk_data: Dict[str, Any], tool_call_index_map: Dict[str, int]) -> Dict[str, Any]:
        """将CodeBuddy SSE块转换为OpenAI格式"""
        if not chunk_data.get('choices'):
            return OpenAICompatibilityConverter.normalize_openai_chunk(chunk_data)
        
        choice = chunk_data['choices'][0]
        delta = choice.get('delta', {})
        tool_calls = delta.get('tool_calls', [])
        
        if not tool_calls:
            return OpenAICompatibilityConverter.normalize_openai_chunk(chunk_data)
        
        # 转换工具调用格式
        converted_tool_calls = []
        for tc in tool_calls:
            converted_tc = tc.copy()
            
            # 转换ID格式
            if tc.get('id'):
                original_id = tc['id']
                converted_id = OpenAICompatibilityConverter.convert_tool_call_id(original_id)
                converted_tc['id'] = converted_id
                
                # 分配新的index
                if original_id not in tool_call_index_map:
                    tool_call_index_map[original_id] = len(tool_call_index_map)
                
                converted_tc['index'] = tool_call_index_map[original_id]
            
            # 如果没有ID，使用当前最新的index
            elif tool_call_index_map:
                # 使用最后一个工具调用的index
                converted_tc['index'] = max(tool_call_index_map.values())
            
            converted_tool_calls.append(converted_tc)
        
        # 更新chunk数据
        converted_chunk = chunk_data.copy()
        converted_chunk['choices'][0]['delta']['tool_calls'] = converted_tool_calls
        
        return OpenAICompatibilityConverter.normalize_openai_chunk(converted_chunk)

def parse_sse_line(line: str) -> Optional[Dict[str, Any]]:
    """解析单行SSE数据"""
    if not line.startswith('data: '):
        return None
    
    data = line[6:].strip()
    if not data or data == '[DONE]':
        return None
    
    try:
        return json.loads(data)
    except json.JSONDecodeError:
        return None

def validate_and_fix_tool_call_args(args: str) -> str:
    """增强版的工具调用参数验证和修复 - 专门处理多工具调用问题"""
    if not args:
        return '{}'
    
    args = args.strip()
    
    # 检查是否是多个JSON对象连接的情况 - 这是多工具调用的主要问题
    if args.count('}{') > 0:
        # 尝试分离多个JSON对象
        json_objects = []
        current_obj = ""
        brace_count = 0
        
        for i, char in enumerate(args):
            current_obj += char
            if char == '{':
                brace_count += 1
            elif char == '}':
                brace_count -= 1
                if brace_count == 0 and current_obj.strip():
                    # 完成了一个JSON对象
                    try:
                        parsed = json.loads(current_obj.strip())
                        json_objects.append(parsed)
                        current_obj = ""
                    except json.JSONDecodeError:
                        current_obj = ""
        
        if json_objects:
            return json.dumps(json_objects[0], ensure_ascii=False)
    
    # 原有的修复逻辑
    try:
        json.loads(args)
        return args
    except json.JSONDecodeError as e:
        
        
        # 尝试修复常见的JSON问题
        original_args = args
        if not args.endswith('}') and args.count('{') > args.count('}'):
            args += '}'
            
        elif not args.endswith(']') and args.count('[') > args.count(']'):
            args += ']'
            
        
        try:
            json.loads(args)
            
            return args
        except json.JSONDecodeError:
            return '{}'

class SSEConnectionManager:
    """SSE 连接管理器，包含重连逻辑"""
    
    def __init__(self, max_retries: int = 3, retry_delay: float = 1.0):
        self.max_retries = max_retries
        self.retry_delay = retry_delay
    
    async def stream_with_retry(self, stream_func, *args, **kwargs):
        """带重连的流式处理"""
        for attempt in range(self.max_retries + 1):
            try:
                async for chunk in stream_func(*args, **kwargs):
                    yield chunk
                break  # 成功完成，退出重试循环
            except (httpx.TimeoutException, httpx.NetworkError) as e:
                if attempt < self.max_retries:
                    wait_time = self.retry_delay * (2 ** attempt)  # 指数退避: 1s, 2s, 4s
                    logger.warning(f"连接失败，{wait_time}秒后重试 (第{attempt + 1}次): {e}")
                    yield format_sse_error(f"Connection lost, retrying in {wait_time}s... (attempt {attempt + 1})", "connection_retry")
                    await asyncio.sleep(wait_time)
                    continue
                else:
                    logger.error(f"重连失败，已达到最大重试次数: {e}")
                    yield format_sse_error(f"Connection failed after {self.max_retries} retries: {str(e)}", "connection_failed")
                    raise
            except Exception as e:
                # 其他异常不重试，直接抛出
                logger.error(f"流式处理异常: {e}")
                yield format_sse_error(f"Stream error: {str(e)}", "stream_error")
                raise

class StreamResponseAggregator:
    """流式响应聚合器 - 修复多工具调用问题：使用工具调用ID作为键"""
    
    def __init__(self):
        self.data = {
            "id": None,
            "model": None,
            "content": "",
            "tool_calls": [],
            "finish_reason": None,
            "usage": None,
            "system_fingerprint": None
        }
        # 🔑 关键：使用工具调用ID作为键，因为index都是0会覆盖
        self.tool_call_map = {}  # key: tool_call_id, value: tool_call_data
        self.tool_call_order = []  # 保持工具调用的接收顺序
        self.current_tool_id = None  # 当前正在处理的工具调用ID
    
    def process_chunk(self, obj: Dict[str, Any]):
        """处理单个响应块"""
        # 聚合基本信息
        self.data["id"] = self.data["id"] or obj.get('id')
        self.data["model"] = self.data["model"] or obj.get('model')
        self.data["system_fingerprint"] = obj.get('system_fingerprint') or self.data["system_fingerprint"]
        
        if obj.get('usage'):
            self.data["usage"] = obj.get('usage')
        
        choices = obj.get('choices', [])
        if not choices:
            return
        
        choice = choices[0]
        if choice.get('finish_reason'):
            self.data["finish_reason"] = choice.get('finish_reason')
        
        delta = choice.get('delta', {})
        
        # 聚合内容
        if delta.get('content'):
            self.data["content"] += delta.get('content')

        # 聚合思考过程（reasoning_content）：非流式模式下默认会被丢弃，这里补上
        if delta.get('reasoning_content'):
            self.data["reasoning_content"] = (self.data.get("reasoning_content") or "") + delta.get('reasoning_content')
        
        # 处理工具调用
        if delta.get('tool_calls'):
            self._process_tool_calls(delta.get('tool_calls'))
    
    def _process_tool_calls(self, tool_calls: List[Dict[str, Any]]):
        """处理工具调用 - 修复版：使用工具调用ID，正确处理分块传输"""
        for tc in tool_calls:
            tool_id = tc.get('id')
            
            # 如果有ID，这是一个新的工具调用
            if tool_id:
                # 新工具调用
                if tool_id not in self.tool_call_map:
                    self.tool_call_map[tool_id] = {
                        'id': tool_id,
                        'type': tc.get('type', 'function'),
                        'function': {
                            'name': '',
                            'arguments': ''
                        }
                    }
                    self.tool_call_order.append(tool_id)
                    self.current_tool_id = tool_id
                    logger.info(f"🔧 新工具调用: {tool_id}")
                else:
                    # 更新当前工具调用ID
                    self.current_tool_id = tool_id
                
                # 更新工具调用信息
                if tc.get('type'):
                    self.tool_call_map[tool_id]['type'] = tc.get('type')
                
                func = tc.get('function', {})
                if func.get('name'):
                    self.tool_call_map[tool_id]['function']['name'] = func.get('name')
                if func.get('arguments'):
                    self.tool_call_map[tool_id]['function']['arguments'] += func.get('arguments')
            
            # 如果没有ID，但有当前工具调用ID，这是增量数据
            elif self.current_tool_id and self.current_tool_id in self.tool_call_map:
                func = tc.get('function', {})
                if func.get('name'):
                    self.tool_call_map[self.current_tool_id]['function']['name'] = func.get('name')
                if func.get('arguments'):
                    self.tool_call_map[self.current_tool_id]['function']['arguments'] += func.get('arguments')
            
            else:
                # 没有ID且没有当前工具调用，跳过
                logger.warning("⚠️ 工具调用缺少ID且无当前工具调用上下文，跳过处理")
    
    def finalize(self) -> Dict[str, Any]:
        """完成聚合并返回最终响应"""
        # 按接收顺序构建工具调用列表
        if self.tool_call_map:
            self.data["tool_calls"] = []
            for tool_id in self.tool_call_order:
                if tool_id in self.tool_call_map:
                    tc = self.tool_call_map[tool_id]
                    # 验证和修复工具调用参数
                    tc['function']['arguments'] = validate_and_fix_tool_call_args(
                        tc['function']['arguments']
                    )
                    self.data["tool_calls"].append(tc)
                    logger.info(f"📋 工具调用: {tool_id} - {tc['function']['name']}")
            
            logger.info(f"✅ 成功聚合 {len(self.data['tool_calls'])} 个工具调用")
        
        # 构建最终响应
        final_message = {"role": "assistant", "content": self.data["content"]}
        if self.data.get("reasoning_content"):
            final_message["reasoning_content"] = self.data["reasoning_content"]
        if self.data["tool_calls"]:
            final_message["tool_calls"] = self.data["tool_calls"]
        
        finish_reason = "tool_calls" if self.data["tool_calls"] else (self.data["finish_reason"] or "stop")
        
        final_response = {
            "id": self.data["id"] or str(uuid.uuid4()),
            "object": "chat.completion",
            "created": int(time.time()),
            "model": self.data["model"] or "unknown",
            "choices": [
                {
                    "index": 0,
                    "message": final_message,
                    "finish_reason": finish_reason,
                    "logprobs": None
                }
            ]
        }
        
        if self.data["usage"]:
            final_response["usage"] = self.data["usage"]
        if self.data["system_fingerprint"]:
            final_response["system_fingerprint"] = self.data["system_fingerprint"]
        
        return final_response

# --- 上游渠道风控（11128）自动重发 ---
# CodeBuddy 上游对第三方客户端做启发式风控，命中即返回 400/11128
# （Illegal API invocation from an unapproved channel）。实测同一份 payload
# 连续重放会时过时不过 —— 官方文案本身就是「请求被拦截，请重新发送」，
# 且 tools 越多、上下文越大命中率越高，属于概率拦截而非确定性校验。
# 因此在代理层对「尚未产生任何输出」的 11128 做有限次重发，
# 可明显改善 dsh 这类一次带 60+ 工具定义客户端的中断率。
_CHANNEL_GUARD_CODE = "11128"
_CHANNEL_GUARD_MAX_RETRIES = 6
_CHANNEL_GUARD_BASE_DELAY = 0.5
_CHANNEL_GUARD_MAX_DELAY = 2.0


def _is_channel_guard_block(status_code: int, error_msg: str) -> bool:
    """判断是否为上游渠道风控拦截（可安全重发）"""
    return status_code == 400 and _CHANNEL_GUARD_CODE in (error_msg or "")


# 渠道风控重试时的正文消毒：换凭证、换 request id 对「正文指纹」无效，必须改写
# 正文才有意义。消毒按级别逐次加强，一旦某级别通过就记住它，避免每一轮都从
# 原始正文重新踩一次拦截（实测这是 11128 反复出现的主因）。
_CHANNEL_GUARD_MAX_LEVEL = 4
_CHANNEL_GUARD_TOOL_DESC_LIMIT = 800
_guard_level_hint = 0


def _degrade_payload(payload: Dict[str, Any], level: int) -> Dict[str, Any]:
    """按级别重写请求正文，用于规避渠道风控的正文指纹判定。

    始终从原始 payload 派生，而不是在上一次结果上叠加，避免多轮重试把正文
    越改越乱。level<=0 时原样返回。

    Args:
        payload: 原始请求体
        level: 消毒级别（见 keyword_replacer.sanitize_identity）

    Returns:
        Dict[str, Any]: 新的请求体，不修改入参
    """
    if level <= 0:
        return payload

    cleaned = dict(payload)

    messages = []
    for message in payload.get("messages", []):
        content = message.get("content")
        if message.get("role") == "system":
            message = dict(message)
            if isinstance(content, str):
                message["content"] = sanitize_identity(content, level)
            elif isinstance(content, list):
                message["content"] = [
                    dict(item, text=sanitize_identity(item.get("text", ""), level))
                    if isinstance(item, dict) and item.get("type") == "text"
                    else item
                    for item in content
                ]
        messages.append(message)
    if messages:
        cleaned["messages"] = messages

    tools = payload.get("tools")
    if level >= 2 and tools:
        cleaned_tools = []
        for tool in tools:
            function = dict(tool.get("function") or {})
            description = function.get("description")
            if isinstance(description, str) and description:
                description = sanitize_identity(description, level)
                # L4 起截断：工具描述本身也是一段长字面量
                if level >= _CHANNEL_GUARD_MAX_LEVEL:
                    description = description[:_CHANNEL_GUARD_TOOL_DESC_LIMIT]
                function["description"] = description
                tool = dict(tool, function=function)
            cleaned_tools.append(tool)
        cleaned["tools"] = cleaned_tools

    return cleaned


# 额度/积分耗尽。CodeBuddy 上游在某个凭证的额度用尽时返回 429，报文形如
# {"code":14018,"msg":"Credits exhausted"}；部分渠道把它包成 400 或 403。
# 这类错误是终态的：同一凭证重发、退避重试都不会恢复，但换一条仍有额度的
# 凭证可以继续。不处理的话，报文会原样透传给客户端（如 dsh），被判定为
# QUOTA 后整轮直接失败 —— 明明还有别的凭证可用。
_QUOTA_EXHAUSTED_CODE = "14018"
_QUOTA_EXHAUSTED_MAX_RETRIES = 2
_QUOTA_EXHAUSTED_RETRY_DELAY = 0.3
_QUOTA_MARKERS = (
    "credits exhausted",
    "credit exhausted",
    "insufficient_quota",
    "insufficient quota",
    "quota exceeded",
    "quota exhausted",
    "out of credits",
    "额度已用尽",
    "额度不足",
)


def _is_quota_exhausted(status_code: int, error_msg: str) -> bool:
    """判断是否为上游额度耗尽（换凭证可继续，同凭证重发无效）"""
    text = (error_msg or "").lower()
    if _QUOTA_EXHAUSTED_CODE in text:
        return True
    if status_code not in (400, 403, 429):
        return False
    if any(marker in text for marker in _QUOTA_MARKERS):
        return True
    # 语序与上表不一致时（如 "You have exhausted your credits"）按词共现兜底
    return ("credit" in text or "quota" in text) and "exhaust" in text


def _has_alternate_credential() -> bool:
    """是否还有别的未过期凭证可换（只剩一条时换等于原地踩雷）"""
    try:
        return codebuddy_token_manager.count_valid_credentials() >= 2
    except Exception as exc:  # 凭证目录异常时按「没有备选」处理，避免无谓重试
        logger.warning(f"统计可用凭证失败: {exc}")
        return False


def _channel_guard_delay(attempt: int) -> float:
    """指数退避，上限 2s：0.5 / 1 / 2 / 2 / 2 / 2"""
    return min(_CHANNEL_GUARD_BASE_DELAY * (2 ** attempt), _CHANNEL_GUARD_MAX_DELAY)


def _refresh_channel_guard_headers(headers: Dict[str, str]) -> Dict[str, str]:
    """重发时换一组请求标识。

    同一 conversation 下重发属于官方客户端的正常行为（它自己也会重发），
    但沿用完全相同的 request/message id 容易被上游按重放处理，命中率更高。
    """
    refreshed = dict(headers)
    refreshed['X-Conversation-Request-ID'] = secrets.token_hex(16)
    refreshed['X-Conversation-Message-ID'] = uuid.uuid4().hex
    refreshed['X-Request-ID'] = uuid.uuid4().hex
    return refreshed


def _rotated_auth_context(mark_unhealthy: bool = False, reason: str = "") -> Optional[Dict[str, Any]]:
    """切到下一个凭证，返回它的认证上下文（含该凭证所属区域的域名）

    Args:
        mark_unhealthy: 是否把刚被弃用的凭证标记为临时不可用（额度耗尽时用）
        reason: 标记原因，写入日志
    """
    previous_filename = None
    if mark_unhealthy:
        try:
            previous_filename = codebuddy_token_manager.get_current_credential_info().get("filename")
        except Exception as exc:
            logger.warning(f"读取当前凭证信息失败: {exc}")
    credential = codebuddy_token_manager.force_next_credential()
    if mark_unhealthy and previous_filename:
        codebuddy_token_manager.mark_unhealthy(previous_filename, 600, reason or "额度耗尽")
    if not credential:
        return None
    bearer_token = credential.get('bearer_token')
    if not bearer_token:
        return None
    from config import get_api_endpoint_for_credential
    return {
        "type": "bearer",
        "bearer_token": bearer_token,
        "user_id": credential.get('user_id'),
        "base_url": get_api_endpoint_for_credential(credential),
    }


def _rebuild_headers_for_retry(headers: Dict[str, str], mark_unhealthy: bool = False,
                               reason: str = "") -> Tuple[Dict[str, str], Optional[str]]:
    """重发前重建请求：换下一个凭证（可用时）并换一组请求标识。

    实测同一份 payload 在不同凭证上的结果极不稳定（有的渠道 100% 被拦、
    有的 100% 放行），所以换凭证比原样重发更有效；凭证所属区域不同还会
    决定上游域名，故一并返回新的 base_url 供调用方替换。

    Args:
        headers: 原请求头
        mark_unhealthy: 是否把刚被弃用的凭证标记为临时不可用
        reason: 标记原因

    Returns:
        (新 headers, 新 base_url 或 None 表示沿用原域名)
    """
    auth = _rotated_auth_context(mark_unhealthy=mark_unhealthy, reason=reason)
    if not auth:
        return _refresh_channel_guard_headers(headers), None

    try:
        rebuilt = codebuddy_api_client.generate_codebuddy_headers(
            auth=auth,
            user_id=auth.get('user_id'),
            conversation_id=headers.get('X-Conversation-ID'),
            base_url=auth.get('base_url'),
        )
    except ValueError as exc:
        logger.error(f"重建重试请求头失败: {exc}")
        return _refresh_channel_guard_headers(headers), None

    # 保持同一对话 ID，避免上游把重发当成新会话
    conversation_id = headers.get('X-Conversation-ID')
    if conversation_id:
        rebuilt['X-Conversation-ID'] = conversation_id
    return rebuilt, auth.get('base_url')


class ChannelGuardBlocked(Exception):
    """上游渠道风控拦截（11128）——在向客户端输出任何数据前抛出，可安全重发"""

    def __init__(self, status_code: int, error_msg: str):
        super().__init__(error_msg)
        self.status_code = status_code
        self.error_msg = error_msg


class QuotaExhausted(Exception):
    """上游额度耗尽——在向客户端输出任何数据前抛出，换凭证后可重发"""

    def __init__(self, status_code: int, error_msg: str):
        super().__init__(error_msg)
        self.status_code = status_code
        self.error_msg = error_msg


def _dump_failed_payload(payload: Dict[str, Any], status_code: int, error_msg: str) -> None:
    """把触发上游渠道风控（11128）的请求完整落盘，便于本地复现排查。

    仅当错误信息包含 11128 时写文件，避免正常请求产生无用文件。
    """
    if "11128" not in error_msg:
        return
    try:
        import os as _os
        import tempfile as _tempfile
        path = _os.path.join(_tempfile.gettempdir(), "codebuddy_fail_11128.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(
                {"status": status_code, "error": error_msg[:2000], "payload": payload},
                f, ensure_ascii=False, indent=2, default=str,
            )
        logger.warning(f"11128 失败请求已保存到 {path}")
    except Exception as e:
        logger.error(f"保存 11128 失败请求时出错: {e}")


class CodeBuddyStreamService:
    """CodeBuddy 流式服务类 - 职责分离，使用连接池优化"""
    
    def __init__(self):
        self.connection_manager = SSEConnectionManager(max_retries=3, retry_delay=1.0)
    
    def _handle_api_error(self, status_code: int, error_msg: str) -> None:
        """统一的API错误处理 - 直接抛出异常"""
        logger.error(f"CodeBuddy API错误: {status_code} - {error_msg}")
        
        if status_code == 401:
            raise HTTPException(status_code=401, detail="CodeBuddy API authentication failed")
        elif status_code == 429:
            if _is_quota_exhausted(status_code, error_msg):
                raise HTTPException(
                    status_code=429,
                    detail=f"CodeBuddy 额度已用尽（429）: {error_msg[:300]}",
                )
            raise HTTPException(status_code=429, detail="CodeBuddy API rate limit exceeded")
        elif status_code >= 500:
            raise HTTPException(status_code=502, detail="CodeBuddy API server error")
        else:
            raise HTTPException(status_code=status_code, detail=f"CodeBuddy API error: {error_msg}")
    
    async def handle_stream_response(self, payload: Dict[str, Any], headers: Dict[str, str], base_url: Optional[str] = None) -> StreamingResponse:
        """处理流式响应 - 使用OpenAI兼容性转换器修复格式问题"""
        async def stream_once(req_headers: Dict[str, str], req_base_url: Optional[str] = None,
                              req_payload: Optional[Dict[str, Any]] = None):
            client = await get_http_client()
            body = req_payload if req_payload is not None else payload
            async with client.stream("POST", get_codebuddy_api_url(req_base_url), json=body, headers=req_headers) as response:
                if response.status_code != 200:
                    error_text = await response.aread()
                    error_msg = error_text.decode('utf-8', errors='ignore')
                    # 渠道风控：此时尚未向客户端输出任何数据，交给外层重发
                    if _is_channel_guard_block(response.status_code, error_msg):
                        raise ChannelGuardBlocked(response.status_code, error_msg)
                    # 额度耗尽：本轮凭证已无额度，换凭证才有意义
                    if _is_quota_exhausted(response.status_code, error_msg):
                        raise QuotaExhausted(response.status_code, error_msg)
                    _dump_failed_payload(body, response.status_code, error_msg)
                    yield format_sse_error(f"CodeBuddy API error: {response.status_code} - {error_msg}", "api_error")
                    return
                
                buffer = ""
                tool_call_index_map = {}  # 用于跟踪工具调用ID到index的映射
                
                
                async for chunk in response.aiter_text(chunk_size=8192):
                    if not chunk:
                        continue
                    
                    buffer += chunk
                    
                    # 处理完整的SSE行
                    while '\n' in buffer:
                        line, buffer = buffer.split('\n', 1)
                        
                        # 跳过空行和注释行
                        if not line.strip() or line.startswith(':'):
                            continue
                        
                        # 检查是否结束
                        if '[DONE]' in line:
                            # 标准SSE事件分隔：每个事件以空行结束
                            yield line + '\n\n'
                            return
                        
                        # 解析SSE数据
                        chunk_data = parse_sse_line(line)
                        if chunk_data:
                            # 🔑 关键修改：使用OpenAI兼容性转换器
                            converted_chunk = OpenAICompatibilityConverter.convert_sse_chunk_to_openai_format(
                                chunk_data, tool_call_index_map
                            )
                            
                            # 重新格式化为SSE格式并发送
                            converted_line = f"data: {json.dumps(converted_chunk, ensure_ascii=False)}"
                            yield converted_line + '\n\n'
                        else:
                            # 非数据行直接转发
                            yield line + '\n\n'
                
                # 处理缓冲区中剩余的数据
                if buffer.strip():
                    chunk_data = parse_sse_line(buffer.strip())
                    if chunk_data:
                        converted_chunk = OpenAICompatibilityConverter.convert_sse_chunk_to_openai_format(
                            chunk_data, tool_call_index_map
                        )
                        converted_line = f"data: {json.dumps(converted_chunk, ensure_ascii=False)}"
                        yield converted_line + '\n\n'
                    else:
                        yield buffer + '\n\n'

        async def stream_core():
            global _guard_level_hint
            current_headers = headers
            current_base_url = base_url
            current_level = _guard_level_hint
            current_payload = _degrade_payload(payload, current_level)
            guard_attempt = 0
            quota_attempt = 0
            while True:
                try:
                    async for chunk in stream_once(current_headers, current_base_url, current_payload):
                        yield chunk
                    # 本轮通过：记住这个消毒级别，下轮直接沿用，避免再踩一次拦截
                    if current_level > _guard_level_hint:
                        _guard_level_hint = current_level
                        logger.warning("渠道风控消毒级别提升到 L%d，后续请求沿用该级别", current_level)
                    return
                except QuotaExhausted as exhausted:
                    # 额度耗尽：同一凭证原样重发不会恢复，换凭证才有意义；
                    # 没有备选凭证时立即失败，别让客户端白等。
                    if (quota_attempt >= _QUOTA_EXHAUSTED_MAX_RETRIES
                            or not _has_alternate_credential()):
                        logger.error(
                            "上游额度已耗尽且无可用备选凭证(已换 %d 次): %s",
                            quota_attempt, exhausted.error_msg[:300],
                        )
                        yield format_sse_error(
                            f"CodeBuddy 额度已用尽（{exhausted.status_code}）: {exhausted.error_msg[:300]}",
                            "quota_exhausted",
                        )
                        return
                    quota_attempt += 1
                    logger.warning(
                        "上游额度耗尽，换凭证后 %.1fs 重发（第 %d/%d 次）: %s",
                        _QUOTA_EXHAUSTED_RETRY_DELAY, quota_attempt,
                        _QUOTA_EXHAUSTED_MAX_RETRIES, exhausted.error_msg[:200],
                    )
                    # 把这条凭证记进不可用窗口，避免后续请求反复踩它
                    current_headers, rotated_base = _rebuild_headers_for_retry(
                        current_headers, mark_unhealthy=True, reason="上游 14018 额度耗尽"
                    )
                    if rotated_base:
                        current_base_url = rotated_base
                    await asyncio.sleep(_QUOTA_EXHAUSTED_RETRY_DELAY)
                except ChannelGuardBlocked as blocked:
                    if guard_attempt >= _CHANNEL_GUARD_MAX_RETRIES:
                        _dump_failed_payload(current_payload, blocked.status_code, blocked.error_msg)
                        error_msg = (
                            f"{blocked.error_msg}"
                            f"（已把正文消毒提到 L{current_level} 并换凭证重发 {guard_attempt} 次仍被拦截）"
                        )
                        yield format_sse_error(
                            f"CodeBuddy API error: {blocked.status_code} - {error_msg}", "api_error"
                        )
                        return
                    delay = _channel_guard_delay(guard_attempt)
                    guard_attempt += 1
                    # 关键：每轮都加强正文改写。只换凭证、正文不动的话，正文指纹
                    # 依旧命中，重试多少次都必然被拦。
                    next_level = min(guard_attempt, _CHANNEL_GUARD_MAX_LEVEL)
                    current_payload = _degrade_payload(payload, next_level)
                    current_level = next_level
                    logger.warning(
                        "上游渠道风控拦截(11128)，正文消毒提到 L%d 并换凭证，%.1fs 后重发（第 %d/%d 次）",
                        next_level, delay, guard_attempt, _CHANNEL_GUARD_MAX_RETRIES,
                    )
                    current_headers, rotated_base = _rebuild_headers_for_retry(current_headers)
                    if rotated_base:
                        current_base_url = rotated_base
                    await asyncio.sleep(delay)

        async def stream_with_retry():
            async for chunk in self.connection_manager.stream_with_retry(stream_core):
                yield chunk
        
        return StreamingResponse(stream_with_retry(), media_type="text/event-stream", headers=SSE_HEADERS)
    
    async def handle_non_stream_response(self, payload: Dict[str, Any], headers: Dict[str, str], base_url: Optional[str] = None) -> Dict[str, Any]:
        """处理非流式响应 - 使用修复后的聚合器，支持多工具调用"""
        global _guard_level_hint
        try:
            client = await get_http_client()
            current_base_url = base_url
            current_level = _guard_level_hint
            current_payload = _degrade_payload(payload, current_level)
            guard_attempt = 0
            quota_attempt = 0
            while True:
                response = await client.post(get_codebuddy_api_url(current_base_url), json=current_payload, headers=headers)
                if response.status_code == 200:
                    if current_level > _guard_level_hint:
                        _guard_level_hint = current_level
                        logger.warning("渠道风控消毒级别提升到 L%d，后续请求沿用该级别", current_level)
                    break
                error_msg = response.text
                if (_is_channel_guard_block(response.status_code, error_msg)
                        and guard_attempt < _CHANNEL_GUARD_MAX_RETRIES):
                    delay = _channel_guard_delay(guard_attempt)
                    guard_attempt += 1
                    next_level = min(guard_attempt, _CHANNEL_GUARD_MAX_LEVEL)
                    current_payload = _degrade_payload(payload, next_level)
                    current_level = next_level
                    logger.warning(
                        "上游渠道风控拦截(11128)，正文消毒提到 L%d 并换凭证，%.1fs 后重发（第 %d/%d 次）",
                        next_level, delay, guard_attempt, _CHANNEL_GUARD_MAX_RETRIES,
                    )
                    headers, rotated_base = _rebuild_headers_for_retry(headers)
                    if rotated_base:
                        current_base_url = rotated_base
                    await asyncio.sleep(delay)
                    continue
                if (_is_quota_exhausted(response.status_code, error_msg)
                        and quota_attempt < _QUOTA_EXHAUSTED_MAX_RETRIES
                        and _has_alternate_credential()):
                    quota_attempt += 1
                    logger.warning(
                        "上游额度耗尽，换凭证后 %.1fs 重发（第 %d/%d 次）: %s",
                        _QUOTA_EXHAUSTED_RETRY_DELAY, quota_attempt,
                        _QUOTA_EXHAUSTED_MAX_RETRIES, error_msg[:200],
                    )
                    headers, rotated_base = _rebuild_headers_for_retry(
                        headers, mark_unhealthy=True, reason="上游 14018 额度耗尽"
                    )
                    if rotated_base:
                        current_base_url = rotated_base
                    await asyncio.sleep(_QUOTA_EXHAUSTED_RETRY_DELAY)
                    continue
                _dump_failed_payload(current_payload, response.status_code, error_msg)
                if guard_attempt:
                    error_msg = f"{error_msg}（已把正文消毒提到 L{current_level} 并换凭证重发 {guard_attempt} 次仍被拦截）"
                self._handle_api_error(response.status_code, error_msg)
            
            aggregator = StreamResponseAggregator()
            buffer = ""
            
            async for chunk in response.aiter_text():
                if not chunk:
                    continue
                buffer += chunk
                while '\n' in buffer:
                    line, buffer = buffer.split('\n', 1)
                    obj = parse_sse_line(line)
                    if obj:
                        aggregator.process_chunk(obj)
            
            if buffer.strip():
                obj = parse_sse_line(buffer.strip())
                if obj:
                    aggregator.process_chunk(obj)
            
            return aggregator.finalize()
            
        except httpx.TimeoutException:
            logger.error("CodeBuddy API 超时")
            raise HTTPException(status_code=504, detail="CodeBuddy API timeout")
        except httpx.NetworkError as e:
            logger.error(f"网络错误: {e}")
            raise HTTPException(status_code=502, detail=f"Network error: {str(e)}")
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"请求异常: {e}")
            raise HTTPException(status_code=500, detail=f"Request error: {str(e)}")

class RequestProcessor:
    """请求预处理器 - 线程安全的请求处理"""
    
    @staticmethod
    def prepare_payload(request_body: Dict[str, Any]) -> Dict[str, Any]:
        """准备请求载荷"""
        payload = request_body.copy()
        payload["stream"] = True  # CodeBuddy 只支持流式请求

        # 模型名标准化：将常见别名映射为上游真实模型ID
        model = payload.get("model")
        if isinstance(model, str):
            mapped_model = MODEL_ALIASES.get(model.strip().lower())
            if mapped_model:
                payload["model"] = mapped_model
        
        # 处理消息长度要求：CodeBuddy要求至少2条消息
        messages = payload.get("messages", [])
        if len(messages) == 1 and messages[0].get("role") == "user":
            system_msg = {"role": "system", "content": "You are a helpful assistant."}
            payload["messages"] = [system_msg] + messages

        # developer role 归一化：OpenAI 新规范用 developer 替代 system，
        # 部分客户端（如 dsh）会直接发送 developer role。CodeBuddy 上游不认该 role，
        # 会按「非官方客户端」拦截并返回 11128（Illegal API invocation from an unapproved channel）。
        for msg in payload.get("messages", []):
            if msg.get("role") == "developer":
                msg["role"] = "system"

        # 应用关键词替换
        for msg in payload.get("messages", []):
            if msg.get("role") == "system":
                msg["content"] = apply_keyword_replacement_to_system_message(msg.get("content"))
        
        return payload
    
    @staticmethod
    def validate_request(request_body: Dict[str, Any]) -> None:
        """验证请求参数"""
        if not isinstance(request_body, dict):
            raise HTTPException(status_code=400, detail="Request body must be a JSON object")
        
        messages = request_body.get("messages")
        if not messages or not isinstance(messages, list):
            raise HTTPException(status_code=400, detail="Messages field is required and must be an array")
        
        if not messages:
            raise HTTPException(status_code=400, detail="At least one message is required")
        
        # 验证消息格式
        for i, msg in enumerate(messages):
            if not isinstance(msg, dict):
                raise HTTPException(status_code=400, detail=f"Message {i} must be an object")
            if "role" not in msg or "content" not in msg:
                raise HTTPException(status_code=400, detail=f"Message {i} must have 'role' and 'content' fields")

class CredentialManager:
    """认证信息管理器 - 支持 API Key 和 Token 两种模式"""
    
    @staticmethod
    def get_auth_context() -> Dict[str, Any]:
        """获取可用认证上下文，优先级遵循 CODEBUDDY_AUTH_MODE"""
        try:
            from config import get_codebuddy_auth_mode, get_codebuddy_api_key

            auth_mode = (get_codebuddy_auth_mode() or "auto").strip().lower()
            if auth_mode not in ("auto", "api_key", "token"):
                logger.warning(f"Unknown CODEBUDDY_AUTH_MODE={auth_mode}, fallback to auto")
                auth_mode = "auto"

            api_key = get_codebuddy_api_key()

            # API Key 模式：显式指定，或 auto 模式下检测到 API Key
            if auth_mode == "api_key" or (auth_mode == "auto" and api_key):
                if not api_key:
                    raise HTTPException(status_code=401, detail="API Key mode enabled but CODEBUDDY_API_KEY is empty")
                return {
                    "type": "api_key",
                    "api_key": api_key,
                    "user_id": "anonymous"
                }

            # Token 模式：沿用原有 .codebuddy_creds 轮换逻辑
            credential = codebuddy_token_manager.get_next_credential()
            if not credential:
                raise HTTPException(status_code=401, detail="没有可用的CodeBuddy凭证")
            
            bearer_token = credential.get('bearer_token')
            if not bearer_token:
                raise HTTPException(status_code=401, detail="无效的CodeBuddy凭证")
            
            # 凭证与区域绑定：按其 domain 选择上游域名，避免国际令牌打到国内入口。
            from config import get_api_endpoint_for_credential
            return {
                "type": "bearer",
                "bearer_token": bearer_token,
                "user_id": credential.get('user_id'),
                "base_url": get_api_endpoint_for_credential(credential)
            }
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"获取凭证失败: {e}")
            raise HTTPException(status_code=401, detail="凭证获取失败")

# --- API Endpoints ---

@router.post("/v1/chat/completions")
async def chat_completions(
    request: Request,
    x_conversation_id: Optional[str] = Header(None, alias="X-Conversation-ID"),
    x_conversation_request_id: Optional[str] = Header(None, alias="X-Conversation-Request-ID"),
    x_conversation_message_id: Optional[str] = Header(None, alias="X-Conversation-Message-ID"),
    x_request_id: Optional[str] = Header(None, alias="X-Request-ID"),
    _token: str = Depends(authenticate)
):
    """CodeBuddy V1 聊天完成API - 重构后的简洁版本"""
    try:
        # 代理开关：关闭时不转发上游
        if not is_proxy_enabled():
            raise HTTPException(
                status_code=503,
                detail="代理未启动，请在桌面端「工作台」点击「开启代理」",
            )

        # 解析和验证请求体
        try:
            request_body = await request.json()
        except Exception as e:
            logger.error(f"解析请求体失败: {e}")
            raise HTTPException(status_code=400, detail=f"Invalid JSON request body: {str(e)}")
        
        # 验证请求参数
        RequestProcessor.validate_request(request_body)
        
        # 获取认证信息（API Key 或 Token）
        auth_context = CredentialManager.get_auth_context()
        
        # 生成请求头
        upstream_base_url = auth_context.get('base_url')
        headers = codebuddy_api_client.generate_codebuddy_headers(
            auth=auth_context,
            user_id=auth_context.get('user_id'),
            conversation_id=x_conversation_id,
            conversation_request_id=x_conversation_request_id,
            conversation_message_id=x_conversation_message_id,
            request_id=x_request_id,
            base_url=upstream_base_url
        )
        
        # 预处理请求
        payload = RequestProcessor.prepare_payload(request_body)
        usage_stats_manager.record_model_usage(payload.get("model", "unknown"))
        
        # 使用服务类处理请求
        service = CodeBuddyStreamService()
        client_wants_stream = request_body.get("stream", False)
        
        if client_wants_stream:
            return await service.handle_stream_response(payload, headers, upstream_base_url)
        else:
            return await service.handle_non_stream_response(payload, headers, upstream_base_url)
                
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"CodeBuddy V1 API错误: {e}")
        raise HTTPException(status_code=500, detail=f"内部服务器错误: {str(e)}")

@router.get("/v1/models")
async def list_v1_models(_token: str = Depends(authenticate)):
    """获取CodeBuddy V1模型列表"""
    try:
        return {
            "object": "list",
            "data": [{
                "id": model,
                "object": "model",
                "created": int(time.time()),
                "owned_by": "codebuddy"
            } for model in get_available_models_list()]
        }
        
    except Exception as e:
        logger.error(f"获取V1模型列表错误: {e}")
        raise HTTPException(status_code=500, detail="获取模型列表失败")

@router.get("/v1/credentials", summary="List all available credentials")
async def list_credentials(_token: str = Depends(authenticate)):
    """列出所有可用凭证的详细信息，包括过期状态"""
    try:
        credentials_info = codebuddy_token_manager.get_credentials_info()
        safe_credentials = []
        
        credentials = codebuddy_token_manager.get_all_credentials()
        
        for info in credentials_info:
            bearer_token = credentials[info['index']].get("bearer_token", "") if info['index'] < len(credentials) else ""
            
            # 格式化时间显示
            if info['time_remaining'] is not None and info['time_remaining'] > 0:
                days, remainder = divmod(info['time_remaining'], 86400)
                hours, remainder = divmod(remainder, 3600)
                minutes = remainder // 60
                time_remaining_str = f"{days}d {hours}h" if days > 0 else f"{hours}h {minutes}m" if hours > 0 else f"{minutes}m"
            else:
                time_remaining_str = "Expired" if info['time_remaining'] is not None else "Unknown"
            
            safe_credentials.append({
                **info,  # 展开所有原始信息
                "time_remaining_str": time_remaining_str,
                "has_token": bool(bearer_token),
                "token_preview": f"{bearer_token[:10]}...{bearer_token[-4:]}" if len(bearer_token) > 14 else "Invalid Token"
            })
        
        return {"credentials": safe_credentials}
        
    except Exception as e:
        logger.error(f"获取凭证列表失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/v1/credentials", summary="Add a new credential")
async def add_credential(
    request: Request,
    _token: str = Depends(authenticate)
):
    """添加一个新的认证凭证"""
    try:
        data = await request.json()
        if not data.get("bearer_token"):
            raise HTTPException(status_code=422, detail="bearer_token is required")

        success = codebuddy_token_manager.add_credential(
            data.get("bearer_token"),
            data.get("user_id"),
            data.get("filename")
        )
        if not success:
            raise HTTPException(status_code=500, detail="Failed to save credential file")
        
        return {"message": "Credential added successfully"}

    except Exception as e:
        logger.error(f"添加凭证失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/v1/credentials/select", summary="Manually select a credential")
async def select_credential(
    request: Request,
    _token: str = Depends(authenticate)
):
    """手动选择指定的凭证"""
    try:
        data = await request.json()
        index = data.get("index")
        if index is None:
            raise HTTPException(status_code=422, detail="index is required")

        if not codebuddy_token_manager.set_manual_credential(index):
            raise HTTPException(status_code=400, detail="Invalid credential index")
        
        return {"message": f"Credential #{index + 1} selected successfully"}

    except Exception as e:
        logger.error(f"选择凭证失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/v1/credentials/auto", summary="Resume automatic credential rotation")
async def resume_auto_rotation(_token: str = Depends(authenticate)):
    """恢复自动凭证轮换"""
    try:
        codebuddy_token_manager.clear_manual_selection()
        return {"message": "Resumed automatic credential rotation"}

    except Exception as e:
        logger.error(f"恢复自动轮换失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/v1/credentials/toggle-rotation", summary="Toggle automatic credential rotation")
async def toggle_auto_rotation(_token: str = Depends(authenticate)):
    """切换自动轮换开关"""
    try:
        is_enabled = codebuddy_token_manager.toggle_auto_rotation()
        status = "enabled" if is_enabled else "disabled"
        message = f"Auto rotation {status}"
        return {
            "message": message,
            "auto_rotation_enabled": is_enabled
        }

    except Exception as e:
        logger.error(f"切换自动轮换失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/v1/credentials/current", summary="Get current credential info")
async def get_current_credential(_token: str = Depends(authenticate)):
    """获取当前使用的凭证信息"""
    try:
        info = codebuddy_token_manager.get_current_credential_info()
        return info

    except Exception as e:
        logger.error(f"获取当前凭证信息失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/v1/credentials/delete", summary="Delete a credential by index")
async def delete_credential(request: Request, _token: str = Depends(authenticate)):
    """删除一个凭证文件（通过索引）并从列表中移除"""
    try:
        data = await request.json()
        index = data.get("index")
        if index is None or not isinstance(index, int):
            raise HTTPException(status_code=422, detail="Valid integer index is required")

        if not codebuddy_token_manager.delete_credential_by_index(index):
            raise HTTPException(status_code=400, detail="Invalid index or failed to delete credential")

        return {"message": f"Credential #{index + 1} deleted successfully"}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"删除凭证失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# --------------------------------------------------------------------------
# 凭证可用性校验
#
# 界面上的「剩余 27d 23h」是 created_at + expires_in 的本地算术，完全不联网。
# token 被吊销、封号、限额用尽时，那个数字依然好看。唯一可信的判断是拿 token
# 真打一次上游 API —— 这段逻辑与仓库根目录的 verify_tokens.py 保持一致。
# --------------------------------------------------------------------------

# 单条凭证的校验超时：比整条对话的 300s 短得多，避免界面长时间等待。
_VERIFY_TIMEOUT = 20.0

# 用于校验的模型候选：不同账号/区域可用的模型并不一致，同一个凭证可能
# 「hy4flash-free 能用、其它模型报模型不存在」。只用单个模型探测会把好凭证
# 误判成红灯，所以按顺序回退试探，拿到一个确定结论就停。
# 探测优先用默认测试模型 hy4flash-free，再以同系列模型兜底；配置里的模型列表
# 只是用户允许客户端调用的范围，不代表每个账号都开通了。所以兜底模型优先，
# 配置里的排在后面补位。
_VERIFY_MODEL_FALLBACKS = ("hy4flash-free", "hy4flash", "hy4std")
_VERIFY_MAX_MODEL_TRIES = 3


def _verify_host_for(cred: Dict[str, Any]) -> str:
    """按凭证自身 domain 选校验域名。

    令牌与区域绑定：国内账号的 token 打到 www.codebuddy.cn 会得到无意义的
    401/403，从而把有效凭证误判为无效。所以必须用凭证自己的 domain。
    """
    from config import get_codebuddy_api_endpoint

    domain = str(cred.get("domain") or "").strip()
    if domain:
        if not domain.startswith("http"):
            domain = f"https://{domain}"
        return domain.rstrip("/")
    return str(get_codebuddy_api_endpoint()).rstrip("/")


def _verify_model_candidates() -> List[str]:
    """按优先级给出用于探测的模型列表：先用配置里的，再补已知可用的兜底。"""
    try:
        configured = list(get_available_models_list())
    except Exception:
        configured = []

    ordered: List[str] = []
    # 兜底模型排在最前：它们已在多个账号/区域验证可跑通，用它探测最能
    # 反映「凭证本人是否可用」；配置里的模型只作为补位。
    for name in list(_VERIFY_MODEL_FALLBACKS) + configured:
        if name and name not in ordered:
            ordered.append(name)
    return ordered[:_VERIFY_MAX_MODEL_TRIES]


def _extract_error_message(parsed: Any) -> str:
    """从上游的多种错误结构里取出人话信息。

    不同区域的返回结构不一致，见过这几种：
      {"msg": "..."}                        / {"error_msg": "..."}
      {"error": {"message": "..."}}         / {"error": {"data": {"msg": "..."}}}
    直接 str(parsed) 会把整段 JSON 塞进界面的提示里，所以逐层取。
    """
    if not isinstance(parsed, dict):
        return ""
    for key in ("msg", "message", "error_msg", "detail"):
        value = parsed.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    err = parsed.get("error")
    if isinstance(err, dict):
        for key in ("msg", "message", "error_msg"):
            value = err.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        data = err.get("data")
        if isinstance(data, dict):
            for key in ("msg", "message"):
                value = data.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
    elif isinstance(err, str) and err.strip():
        return err.strip()
    return ""


async def _probe_credential(cred: Dict[str, Any], model: str) -> Dict[str, Any]:
    """用指定模型真打一次流式 chat 请求。

    返回 {valid, reason, latency_ms, retry}：
      retry=True 表示这次结论只说明「这个模型不行」，换模型可能可用，
      调用方应继续试探，而不是直接判红。
    判定口径：
      200                             -> 可用
      401 / 403                       -> 不可用（过期/吊销/封号）
      429 「Credits exhausted」       -> 该模型额度用尽，换模型再试
      429 其他（普通限流）            -> 可用，只是临时降速
      400 涉及模型不可用              -> 换模型再试
      400 其他                        -> 无法确认，按不可用处理（不报假绿灯）
      5xx / 超时 / 网络异常            -> 不可用，附原因
    """
    token = cred.get("bearer_token") or ""
    if not token:
        return {"valid": False, "reason": "没有 bearer_token", "latency_ms": 0}

    host = _verify_host_for(cred)
    url = f"{host}/v2/chat/completions"

    # 请求必须和真实代理一致，否则会把「请求被网关拒」误判成「凭证坏了」：
    #   - 上游要求至少 2 条消息，单条 user 会被拒（400 request illegal）
    #   - header 走同一套生成逻辑，避免缺 X-Domain / X-Product 被判非官方客户端
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": "You are a helpful assistant."},
            {"role": "user", "content": "回复：ok"},
        ],
        "max_tokens": 8,
        "stream": True,
    }
    try:
        headers = codebuddy_api_client.generate_codebuddy_headers(
            auth={"type": "bearer", "bearer_token": token},
            user_id=cred.get("user_id"),
            base_url=host,
        )
    except Exception:
        # 生成头失败时退回最小集合，至少还能给出结论而不是直接崩。
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }
    headers["Accept"] = "text/event-stream"

    started = time.time()
    client = await get_http_client()
    try:
        async with client.stream(
            "POST", url, json=payload, headers=headers, timeout=_VERIFY_TIMEOUT
        ) as resp:
            status = resp.status_code
            body = await resp.aread()
            latency_ms = int((time.time() - started) * 1000)

            if status == 200:
                # 把流式响应里的正文拼出来：界面上「有正常输出」需要一个真实的
                # 模型回复作为证据，而不是只看 HTTP 200。
                text = body.decode("utf-8", "replace")
                sample = ""
                reasoning_only = ""
                for line in text.splitlines():
                    if not line.startswith("data: "):
                        continue
                    chunk = line[6:].strip()
                    if chunk in ("", "[DONE]"):
                        continue
                    try:
                        obj = json.loads(chunk)
                        delta = (obj.get("choices") or [{}])[0].get("delta") or {}
                        piece = delta.get("content") or ""
                        if piece:
                            sample += piece
                        elif delta.get("reasoning_content"):
                            # 推理模型先流 reasoning_content，content 可能一直为空；
                            # 有推理输出同样说明"模型真的答了"。
                            reasoning_only += delta["reasoning_content"]
                        if len(sample) >= 40:
                            break
                    except Exception:
                        continue
                if not sample and reasoning_only:
                    sample = reasoning_only
                sample = sample.strip()[:40]
                return {
                    "valid": True,
                    "reason": "OK（已收到正常输出）" if sample else "OK（200，但本次无文本输出）",
                    "sample": sample,
                    "latency_ms": latency_ms,
                }

            detail = ""
            try:
                parsed = json.loads(body.decode("utf-8", "replace"))
                detail = _extract_error_message(parsed) or str(parsed)[:120]
            except Exception:
                detail = body.decode("utf-8", "replace")[:120]

            if status == 401:
                return {"valid": False, "reason": "无效：401 未授权（token 过期或被吊销）", "latency_ms": latency_ms}
            if status == 403:
                return {"valid": False, "reason": "无效：403 被拒绝（可能封号或无权访问）", "latency_ms": latency_ms}
            if status == 429:
                # 同为 429，语义可能完全不同：
                #   「Credits exhausted」(code 14018) 是额度用尽，实际不可用 -> 红灯
                #   普通限流只是临时降速，token 本身有效                   -> 绿灯
                low = detail.lower()
                if "14018" in detail or "credits" in low or "exhausted" in low or "额度" in detail:
                    return {"valid": False, "reason": f"该模型额度已耗尽（429）{detail[:60]}",
                            "latency_ms": latency_ms, "retry": True}
                return {"valid": True, "reason": "可用，但当前被限流（429）", "latency_ms": latency_ms}
            if status == 400:
                # 无效 token 上游返回 401/403；能走到 400 说明鉴权这一层已经过了。
                # 但要区分两种 400：
                #   「model ... service info not found」= 只是探测模型不可用 -> 换模型再试
                #   其余（如 request illegal）无法确认凭证可用 -> 不报绿，避免假绿灯
                low = detail.lower()
                if "model" in low or "service info" in low or "11102" in detail:
                    return {"valid": False, "reason": f"该模型不可用（{detail[:60]}）",
                            "latency_ms": latency_ms, "retry": True}
                return {"valid": False, "reason": f"无法确认可用性（400：{detail[:80]}）", "latency_ms": latency_ms}
            return {"valid": False, "reason": f"HTTP {status}：{detail[:100]}",
                    "latency_ms": latency_ms, "retry": status >= 500}

    except httpx.TimeoutException:
        return {"valid": False, "reason": f"校验超时（>{_VERIFY_TIMEOUT:.0f}s）", "latency_ms": int((time.time() - started) * 1000)}
    except Exception as exc:
        return {"valid": False, "reason": f"{type(exc).__name__}: {exc}", "latency_ms": int((time.time() - started) * 1000)}


async def _verify_one_credential(cred: Dict[str, Any], models: List[str]) -> Dict[str, Any]:
    """按模型候选依次试探，直到拿到确定结论。

    为什么要多个模型：不同账号/区域开放的模型不同。曾遇到同一凭证
    「hy4flash-free 返回 200、其它模型报 model service info not found」，
    单模型探测会把它误判成红灯。这里只在 retry=True（模型层面的问题）
    时才换下一个模型；401/403 这类确定结论立即返回。
    """
    if not models:
        models = [_VERIFY_MODEL_FALLBACKS[0]]

    attempts: List[str] = []
    last: Dict[str, Any] = {}
    for model in models:
        outcome = await _probe_credential(cred, model)
        last = outcome
        if not outcome.get("retry"):
            outcome["model"] = model
            if attempts:
                # 前面的模型不可用，但换模型成功了，说明凭证本身可用。
                outcome["reason"] = f"{outcome['reason']}（{len(attempts)} 个模型不可用，改用 {model}）"
            return outcome
        attempts.append(f"{model}: {outcome.get('reason', '')}")

    # 所有候选模型都不可用：凭证本身可能是好的，只是当前没有可用模型。
    return {
        "valid": False,
        "reason": "所有探测模型均不可用 — " + "；".join(attempts)[:160],
        "latency_ms": last.get("latency_ms", 0),
        "model": models[-1] if models else "",
    }


@router.post("/v1/credentials/verify", summary="Verify credential usability against upstream")
async def verify_credentials(request: Request, _token: str = Depends(authenticate)):
    """校验凭证是否真的可用。

    body: {"index": 3} 只校验某一条；不传 index 则校验全部。
    只读 get_all_credentials()，不触碰轮换指针，因此不会影响「当前使用」。
    """
    try:
        try:
            data = await request.json()
        except Exception:
            data = {}
        index = data.get("index")
        if index is not None and not isinstance(index, int):
            raise HTTPException(status_code=422, detail="index 必须是整数")

        all_creds = codebuddy_token_manager.get_all_credentials()
        infos = codebuddy_token_manager.get_credentials_info()
        if not all_creds:
            return {"results": [], "models": [], "message": "凭证池为空"}

        if index is not None:
            if index < 0 or index >= len(all_creds):
                raise HTTPException(status_code=400, detail=f"无效的凭证序号: {index}")
            targets = [(index, all_creds[index], infos[index])]
        else:
            targets = list(zip(range(len(all_creds)), all_creds, infos))

        models = _verify_model_candidates()
        results = []
        # 串行执行：并行打 N 条上游容易被限流，也会让 429 结果互相污染。
        for i, cred, info in targets:
            outcome = await _verify_one_credential(cred, models)
            results.append({
                "index": i,
                "filename": info.get("filename"),
                "domain": info.get("domain"),
                "checked_at": int(time.time()),
                **outcome,
            })

        logger.info(f"凭证校验完成: {sum(1 for r in results if r['valid'])}/{len(results)} 可用")
        return {"results": results, "models": models}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"凭证校验失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))
