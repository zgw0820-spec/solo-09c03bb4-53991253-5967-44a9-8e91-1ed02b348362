"""IPv4 前缀粘贴清单的解析、规范化与去重。

演练页允许网管把一批 IPv4 前缀粘贴进文本框，整批替换某台本端 PE 的
备用 BGP 邻居在备用线上通告的清单。计数规则要求"按变更后的不同前缀
计数"，因此这里：

- 只接受 IPv4（裸 IPv4 地址按 /32 主机路由处理），IPv6 与非法条目拒绝；
- 按网络地址规范化（``10.10.1.5/24`` 与 ``10.10.1.0/24`` 视为同一条）；
- 保序去重，使重复粘贴 / 主机位不同的写法不会虚增通告数；
- 分隔符兼容换行、逗号、分号、空白与中文标点。
"""

import ipaddress
from typing import List, Tuple

# 单张清单允许的最大不同前缀条数（演练保护，避免超大 payload）
MAX_PREFIXES_PER_LIST = 256


class PrefixListError(ValueError):
    """清单中存在无法解析的条目，或条数超过保护上限。"""

    def __init__(self, message: str, invalid: List[str] | None = None):
        self.invalid = invalid or []
        super().__init__(message)


def _split_tokens(raw_items: List[str]) -> List[str]:
    tokens: List[str] = []
    for item in raw_items or []:
        if not isinstance(item, str):
            raise PrefixListError(f"前缀清单必须是字符串列表，收到 {type(item).__name__}")
        # 统一把中文/英文逗号、分号、换行当作分隔符，再按空白切分
        normalized = (
            item.replace("，", "\n")
            .replace("；", "\n")
            .replace(";", "\n")
            .replace(",", "\n")
        )
        for chunk in normalized.split():
            chunk = chunk.strip()
            if chunk:
                tokens.append(chunk)
    return tokens


def parse_ipv4_prefixes(raw_items: List[str]) -> Tuple[List[str], List[str]]:
    """解析粘贴清单。

    返回 ``(canonical_prefixes, invalid_tokens)``：
    - ``canonical_prefixes``：规范化、保序去重后的 IPv4 前缀字符串；
    - ``invalid_tokens``：无法解析的原始 token（调用方据此返回 400）。
    """
    tokens = _split_tokens(raw_items)
    canonical: List[str] = []
    seen = set()
    invalid: List[str] = []
    for tok in tokens:
        try:
            net = ipaddress.IPv4Network(tok, strict=False)
        except (ValueError, TypeError):
            invalid.append(tok)
            continue
        text = str(net)
        if text not in seen:
            seen.add(text)
            canonical.append(text)
    if len(canonical) > MAX_PREFIXES_PER_LIST:
        raise PrefixListError(
            f"单张清单最多 {MAX_PREFIXES_PER_LIST} 条不同前缀，当前 {len(canonical)} 条",
            invalid,
        )
    return canonical, invalid
