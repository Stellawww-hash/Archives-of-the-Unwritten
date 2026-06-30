# Archives of the Unwritten

当前 MCP 只暴露五个工具：

| 工具 | 用途 |
| --- | --- |
| `enter` | 读取当前接续入口。读到后服务端会让这条入口沉底。 |
| `inscribe` | 创建一条新条目。填写正文，可选重要性、最多三个标签，以及结构标记。 |
| `seek` | 按关键词查找条目。用于不知道准确 ID 或标题时。 |
| `open` | 按准确 ID 或准确标题读取一条或多条条目。 |
| `gather` | 按创建时间收集最近条目，默认最近 24 小时。 |

写入原则：

- 普通条目默认写为 `dynamic`。
- `permanent=true` 只用于长期核心信息。
- `followup=true` 用于需要后续处理的事情。
- `feeling=true` / `sourced_feeling=true` 写为独立 `feel` 条目，不挂到旧条目下面。
- `wake_context=true` 写为接续入口，同一时间只保留一个活跃入口。
- 不要把工具返回内容原样再写回。
