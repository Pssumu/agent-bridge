# 附件

派发前会先检查附件能不能打开；读不到就报错，不派发。原文件不动，副本放在 `<数据目录>/runs/<run>/inputs/<序号>-<文件名>/`。

| 类型 | 处理 |
|---|---|
| `.docx` | pandoc 转成 GitHub Markdown；图片提取到同目录 `media/`；副本开头注明来源、转换时间和可能丢失的内容 |
| `.md` `.txt` `.csv` `.json` `.yaml` `.tex` 等 | 直接复制 |
| `.pdf` | 第一版不转换，把原路径交给执行方；读不出文字（如扫描版）时它会在回复里说明，再请用户提供文本 |
| 其他 | 不转换，传原路径 |

## docx 修订

默认 `--track-changes all`：保留修订和批注（带作者、时间），删除的内容作为修订证据。只审最终正文时用 `--track-changes accept`。

## 读不到文件

- `attachment_unreadable`：常见原因是 macOS 隐私保护（Desktop、Documents、Downloads）。告诉用户给宿主程序授权，或者把文件放到可读的位置。
- `pandoc_missing`：docx 需要 pandoc，请用户安装后重新 setup。
