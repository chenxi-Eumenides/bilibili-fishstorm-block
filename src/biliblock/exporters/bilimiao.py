"""Bilimiao（哔哩喵）屏蔽设置备份格式。

Bilimiao 使用纯文本分段格式，而不是 JSON：

```
# bilimiao filter backup
# version: 1.0

## WORDS ##
广告

## UPPERS ##
某UP uid=123

## TAGS ##
兰兰
```

本项目只输出 UID 名单，因此 WORDS / TAGS 留空，UP 主写入 UPPERS。
Bilimiao 的 UP 行支持 `昵称<TAB>uid=123`；没有昵称时保留前导 TAB，
写成 `\\tuid=123`，否则解析器会把 `uid=123` 当成昵称。

转义规则（与 Bilimiao 自己的导出实现一致）：
- `\\` -> `\\\\`
- TAB -> `\\t`
- 行首 `#` -> `\\#`
- 所有空格 -> `\\ `（反斜杠 + 空格）
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

_FORMAT_VERSION = "1.0"


def _escape(value: str) -> str:
    """按 Bilimiao 的纯文本规则转义单个值。"""
    value = value.replace("\r", " ").replace("\n", " ")
    out: list[str] = []
    for index, ch in enumerate(value):
        if ch == "\\":
            out.append("\\\\")
        elif ch == "\t":
            out.append("\\t")
        elif ch == "#" and index == 0:
            out.append("\\#")
        elif ch == " ":
            out.append("\\ ")
        else:
            out.append(ch)
    return "".join(out)


def _upper_line(uid: int, name: str) -> str:
    """生成 UPPERS 段的一行；无昵称时保留前导 TAB。"""
    escaped_name = _escape(name)
    if escaped_name:
        return f"{escaped_name}\tuid={uid}"
    return f"\tuid={uid}"


def format_bilimiao(
    rows: Sequence[Mapping], *, generated_at: str = "", **_kwargs
) -> bytes:
    """把导出行序列化为 Bilimiao 可导入的 UTF-8 文本 bytes。

    - 按 uid 升序、去重；
    - 只写 UPPERS 段，WORDS / TAGS 为空；
    - 昵称缺失时写前导 TAB + ``uid=...``；
    - 末尾保留一个换行。
    """
    uppers: dict[int, str] = {}
    for row in rows:
        uid = int(row["uid"])
        name = str(row.get("name") or "")
        uppers.setdefault(uid, name)

    lines = [
        "# bilimiao filter backup",
        f"# version: {_FORMAT_VERSION}",
        f"# exportedAt: {generated_at}",
        "# ",
        "# 哔哩喵屏蔽关键字备份",
        "# 转义说明：",
        "# `\\\\` -> `\\`, `\\#` ->  `#`, `\\t` -> TAB(0x09), `\\ `(反斜杠+空格) -> 空格",
        "# upper格式为 `name\\tuid=xxx`，也可以为`name uid=xxx`，uid为可选字段",
        "# upper行用未转义的空格/TAB分隔字段，所以名称里的空格要写成`\\ `",
        "",
        "## WORDS ##",
        "",
        "## UPPERS ##",
    ]
    lines.extend(_upper_line(uid, name) for uid, name in sorted(uppers.items()))
    lines.extend(["", "## TAGS ##"])
    return ("\n".join(lines) + "\n").encode("utf-8")
